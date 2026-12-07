"""The agents: one function per role, each with its system prompt and typed output.

Every system prompt starts with "ROLE: <NAME>" (it helps the model, and lets test fakes tell agents apart).

    route()       ROUTER       Haiku   -> Route
    plan()        ORCHESTRATOR Sonnet  -> Plan
    retrieve()    RETRIEVER    Haiku   -> Evidence   (agentic loop over MCP tools)
    analyse()     ANALYST      Sonnet  -> Findings
    write()       WRITER       Sonnet  -> Draft
    review()      REVIEWER     code + Sonnet -> Review

Used by: pipeline.py.
"""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, Field

from .llm import HAIKU, SONNET, LLM, AgentError, assistant_content
from .mcp_tools import Toolbox

DOC_ID_RE = re.compile(r"\b(INC-\d{4}-\d{3}|RB-\d{3})\b")


# ============================================================ schemas (agent hand-offs)
class Route(BaseModel):
    """Router output: what kind of question this is."""

    label: Literal["triage", "lookup", "history", "out_of_scope"] = Field(
        description="triage = live problem, needs what-to-do-now; lookup = asks about one named document; "
                    "history = have we seen X before / past incidents; out_of_scope = not about reliability/ops.")
    doc_id: str | None = Field(default=None, description="For lookup: the INC-/RB- id mentioned, if any.")
    reason: str = Field(description="One short sentence.")


class Plan(BaseModel):
    """Orchestrator output: independent search angles for parallel retrievers."""

    angles: list[str] = Field(min_length=1, max_length=3,
                              description="1-3 distinct things to search for, in system terms (services, error types).")
    rationale: str


class Passage(BaseModel):
    """A section the retriever judged relevant."""

    doc_id: str
    section: str
    why: str = Field(description="One sentence: why it matters for the question.")


class Evidence(BaseModel):
    """Retriever output for one angle."""

    angle: str
    queries_used: list[str]
    passages: list[Passage] = Field(description="Most relevant sections, at most 6, from several documents if possible.")


class IncidentMatch(BaseModel):
    """A past incident that resembles the question."""

    doc_id: str
    why_similar: str


class RunbookStep(BaseModel):
    """One concrete action, traceable to a runbook section."""

    doc_id: str
    section: str
    action: str


class Findings(BaseModel):
    """Analyst output: the facts the writer may use, each tied to a document."""

    similar_incidents: list[IncidentMatch]
    steps: list[RunbookStep]
    first_checks: list[str] = Field(description="What to check first, most likely cause first.")
    gaps: list[str] = Field(description="What the documents do not cover.")
    confidence: Literal["low", "medium", "high"]


class Draft(BaseModel):
    """Writer output."""

    answer_markdown: str
    cited_ids: list[str] = Field(description="Every INC-/RB- id cited in the answer.")


class Review(BaseModel):
    """Reviewer output."""

    approved: bool
    issues: list[str] = Field(description="Concrete problems to fix; empty if approved.")


# ============================================================ router
ROUTER_SYSTEM = """ROLE: ROUTER
You classify questions for an on-call assistant that knows Acme Pay runbooks (RB-NNN) and postmortems (INC-YYYY-NNN).
- triage: something is wrong now and the user needs what to do.
- history: the user asks whether something happened before, or about past incidents in general.
- lookup: the user asks about one specific document id.
- out_of_scope: not about reliability, operations, incidents or these services.
Call submit_route."""


async def route(llm: LLM, question: str) -> Route:
    """Classify the question (routing pattern).

    Args:
        llm: Claude client.
        question: The user's question.

    Returns:
        Route with label, optional doc_id and reason.
    """
    r = await llm.structured(agent="router", model=HAIKU, system=ROUTER_SYSTEM, user=question,
                             schema=Route, tool_name="submit_route", max_tokens=300)
    if r.label == "lookup" and not r.doc_id:
        m = DOC_ID_RE.search(question)
        r.doc_id = m.group(1) if m else None
    llm.tracer.event("router", f"{r.label}{' ' + r.doc_id if r.doc_id else ''}: {r.reason}")
    return r


# ============================================================ orchestrator
ORCHESTRATOR_SYSTEM_V1 = """ROLE: ORCHESTRATOR
You plan research for an on-call question over Acme Pay runbooks and postmortems.
Split the question into 1-3 INDEPENDENT search angles that parallel researchers can run at the same time,
e.g. the symptom itself, the likely failing dependency, the recovery procedure. Use system terms (service names,
error types) rather than the user's casual words. Fewer angles for simple questions. Call submit_plan."""

ORCHESTRATOR_SYSTEM = """ROLE: ORCHESTRATOR
You plan research for an on-call question over Acme Pay runbooks (what to do) and postmortems (what happened before).
Each angle goes to a separate researcher running in parallel, so angles must NOT overlap.
Pick only what the question needs, from:
  - SYMPTOM: past incidents with the same symptom (postmortems)
  - CAUSE: the likely failing component or mechanism, in system terms
  - FIX: the runbook procedure to mitigate it
Use 1 angle for a narrow question, 2-3 only if they would find different documents.
Each angle: at most 12 words, using service names and failure patterns, not the user's casual words.
Return the plan."""


async def plan(llm: LLM, question: str, label: str) -> Plan:
    """Split the question into search angles (orchestrator in orchestrator-workers).

    Args:
        llm: Claude client.
        question: The user's question.
        label: Route label ("triage" or "history"), to bias the plan.

    Returns:
        Plan with 1-3 angles.
    """
    system = ORCHESTRATOR_SYSTEM if llm.features.planner == "v2" else ORCHESTRATOR_SYSTEM_V1
    p = await llm.structured(agent="orchestrator", model=SONNET, system=system,
                             user=f"Question type: {label}\nQuestion: {question}", schema=Plan,
                             tool_name="submit_plan", max_tokens=500)
    llm.tracer.event("orchestrator", f"{len(p.angles)} angles: {p.angles}")
    return p


# ============================================================ retriever (agentic tool loop)
RETRIEVER_SYSTEM = """ROLE: RETRIEVER
You research ONE angle of an on-call question using the knowledge-base tools.
1. Rewrite the angle into search queries using system vocabulary: service names (payments-api, card-processor,
   ledger-db, auth-gateway, notifications-worker, config-service, kafka, dns-resolvers), error strings, failure
   patterns (retry storm, failover, certificate expiry, consumer lag, config rollback, thundering herd).
2. Call search_knowledge_base (1-3 times). Results can be dominated by one document: if so, search again with
   doc_type="runbook" or doc_type="postmortem" to get the other kind.
3. For the most relevant postmortem, call get_document and look at "related": those runbooks usually hold the fix.
4. If a tool returns an error, read its hint and adjust (e.g. use a valid service name).
Then call submit_evidence with the most relevant sections (at most 6), preferring several documents.
Only include sections you actually saw in tool results."""

SUBMIT_EVIDENCE = {"name": "submit_evidence", "description": "Submit the relevant sections you found and stop.",
                   "input_schema": Evidence.model_json_schema()}


async def retrieve(llm: LLM, toolbox: Toolbox, question: str, angle: str, index: int, max_turns: int = 6) -> Evidence:
    """Research one angle with MCP tools in an agentic loop (one worker in orchestrator-workers).

    Claude decides which tools to call; we execute them over MCP and feed results back until it calls
    submit_evidence or `max_turns` is reached.

    Args:
        llm: Claude client.
        toolbox: Open MCP session.
        question: Original question (context).
        angle: The angle this retriever owns.
        index: Worker number, for the trace ("retriever[1]").
        max_turns: Upper bound on model calls, so a confused agent can't loop forever.

    Returns:
        Evidence for this angle (possibly empty passages, never invented ones).

    Raises:
        AgentError: If the loop ends without valid evidence.
    """
    name = f"retriever[{index}]"
    tools = toolbox.for_claude(["search_knowledge_base", "get_document"]) + [SUBMIT_EVIDENCE]
    messages: list[dict] = [{"role": "user", "content": f"Question: {question}\nYour angle: {angle}"}]
    for turn in range(max_turns):
        if turn == max_turns - 1:  # last chance: ask (not force; forced tool_choice isn't supported everywhere)
            messages[-1]["content"] = _with_note(messages[-1]["content"],
                                                 "Final turn: call submit_evidence now with what you have.")
        msg = await llm.create(agent=name, model=HAIKU, system=RETRIEVER_SYSTEM, messages=messages,
                               tools=tools, max_tokens=1500, cache=True)  # multi-turn loop: prefix is re-sent
        messages.append({"role": "assistant", "content": assistant_content(msg)})
        uses = [b for b in msg.content if b.type == "tool_use"]
        if not uses:
            messages.append({"role": "user", "content": "Use the tools, then call submit_evidence."})
            continue
        results = []
        for use in uses:
            if use.name == "submit_evidence":
                try:
                    ev = Evidence.model_validate({**use.input, "angle": use.input.get("angle", angle)})
                except Exception as e:
                    results.append({"type": "tool_result", "tool_use_id": use.id, "is_error": True,
                                    "content": f"Invalid evidence: {str(e)[:300]}"})
                    continue
                llm.tracer.event(name, f"submitted {len(ev.passages)} passages from "
                                       f"{sorted({p.doc_id for p in ev.passages})}")
                return ev
            text, is_error = await toolbox.call(use.name, use.input)
            if use.name == "get_document" and not is_error and llm.features.trim:
                text = compact_document(text)
            llm.tracer.event(name, f"-> {use.name}({json.dumps(use.input)[:80]}){'  [tool error]' if is_error else ''}")
            results.append({"type": "tool_result", "tool_use_id": use.id, "content": text[:6000], "is_error": is_error})
        messages.append({"role": "user", "content": results})
    raise AgentError(f"{name}: no evidence after {max_turns} turns")


def compact_document(text: str, preview_chars: int = 280) -> str:
    """Shrink a get_document result for the retriever: metadata, related ids and a short preview per section.

    The retriever only has to decide *which* sections matter; the analyst later reads the full documents.
    Sending previews instead of full text keeps the retriever's context (re-sent every turn) small.

    Args:
        text: JSON text of a get_document result.
        preview_chars: Characters kept from each section.

    Returns:
        Compact JSON text (falls back to the original text if it isn't JSON).
    """
    try:
        doc = json.loads(text)
    except ValueError:
        return text
    sections = [{"heading": s["heading"], "preview": s["text"][:preview_chars]
                 + ("…" if len(s["text"]) > preview_chars else "")} for s in doc.get("sections", [])]
    keep = {k: doc.get(k) for k in ("doc_id", "doc_type", "title", "services", "severity", "related")}
    return json.dumps({**keep, "sections": sections, "note": "previews only; full text goes to the analyst"},
                      ensure_ascii=False)


def _with_note(content: str | list, note: str) -> str | list:
    """Append a text note to a user message's content (string or list of blocks).

    Args:
        content: Existing user message content.
        note: Text to add.

    Returns:
        New content with the note appended.
    """
    if isinstance(content, str):
        return f"{content}\n\n{note}"
    return [*content, {"type": "text", "text": note}]


# ============================================================ analyst
ANALYST_SYSTEM = """ROLE: ANALYST
You turn retrieved documents into findings for an on-call engineer at Acme Pay.
Use ONLY the documents provided. Every incident and step must name the doc_id (and section for steps) it comes from.
- similar_incidents: past incidents that match the symptoms, and why.
- steps: concrete runbook actions to take now, in order, copied faithfully (keep commands and flag names exact).
- first_checks: what to check first, most likely cause first.
- gaps: what the documents do not cover.
- confidence: high only if an incident and a runbook clearly match.
Call submit_findings."""


async def analyse(llm: LLM, question: str, documents: list[dict], passages: list[Passage]) -> Findings:
    """Connect incidents and runbooks into structured findings.

    Args:
        llm: Claude client.
        question: The user's question.
        documents: Full documents (get_document results) to reason over.
        passages: Sections the retrievers flagged, as hints.

    Returns:
        Findings tied to doc ids.
    """
    user = (f"Question: {question}\n\nSections flagged by retrievers:\n"
            + "\n".join(f"- {p.doc_id} / {p.section}: {p.why}" for p in passages)
            + "\n\nDocuments:\n" + "\n\n".join(_doc_text(d) for d in documents))
    f = await llm.structured(agent="analyst", model=SONNET, system=ANALYST_SYSTEM, user=user,
                             schema=Findings, tool_name="submit_findings", max_tokens=6000)  # 2500 truncated JSON
    llm.tracer.event("analyst", f"{len(f.similar_incidents)} incidents, {len(f.steps)} steps, confidence {f.confidence}")
    return f


def _doc_text(doc: dict) -> str:
    """Render a get_document result as plain text for a prompt.

    Args:
        doc: Structured get_document result.

    Returns:
        "=== ID (type): title" followed by "## heading" + text for each section.
    """
    head = f"=== {doc['doc_id']} ({doc['doc_type']}): {doc['title']} | services: {', '.join(doc['services'])}"
    return head + "\n" + "\n".join(f"## {s['heading']}\n{s['text']}" for s in doc["sections"])


# ============================================================ writer
WRITER_SYSTEM = """ROLE: WRITER
You write the final answer for an on-call engineer at Acme Pay. Be brief and concrete; they are mid-incident.
Use ONLY the findings/documents given; cite ids in brackets like [INC-2026-021] or [RB-005] after each claim.
For triage/history use exactly these sections:
### Have we seen this before?
### What to do now
(numbered steps, each with its runbook citation; keep commands and flags exact)
### Check first
If the material does not answer the question, say so plainly. Never invent ids, steps or numbers.
For a lookup, summarise the requested document in a few bullets, citing it.
Call submit_draft; list every cited id in cited_ids."""


async def write(llm: LLM, question: str, label: str, material: str, feedback: list[str] | None = None) -> Draft:
    """Draft the answer (the "optimizer" side of evaluator-optimizer when feedback is given).

    Args:
        llm: Claude client.
        question: The user's question.
        label: Route label, which sets the answer format.
        material: Findings JSON (triage/history) or document text (lookup).
        feedback: Reviewer issues from the previous round, if revising.

    Returns:
        Draft with markdown and cited ids.
    """
    user = f"Question type: {label}\nQuestion: {question}\n\nMaterial:\n{material}"
    if feedback:
        user += "\n\nYour previous draft was rejected. Fix ALL of these issues:\n" + "\n".join(f"- {i}" for i in feedback)
    d = await llm.structured(agent="writer", model=SONNET, system=WRITER_SYSTEM, user=user,
                             schema=Draft, tool_name="submit_draft", max_tokens=3000)
    found = sorted(set(DOC_ID_RE.findall(d.answer_markdown)))
    d.cited_ids = sorted(set(d.cited_ids) | set(found))
    llm.tracer.event("writer", f"draft cites {d.cited_ids}{' (revision)' if feedback else ''}")
    return d


# ============================================================ reviewer
REVIEWER_SYSTEM = """ROLE: REVIEWER
You check an on-call answer against its source material before it reaches an engineer.
Reject if: a claim or step is not supported by the material; a command/flag/number differs from the material;
a required section is missing; it ignores the question; or a citation points to the wrong document.
Do not reject for style. Each issue must say exactly what to change. Call submit_review."""


def referenced_ids(documents: list[dict]) -> set[str]:
    """Ids that retrieved documents mention by name (e.g. RB-001 says "For config changes use RB-006").

    Citing such an id is grounded: the retrieved text itself points to it. Without this, the code check
    rejected [RB-006] while the reviewer demanded it, and the writer looped (measured in a bench run).

    Args:
        documents: get_document results.

    Returns:
        All INC-/RB- ids appearing in the documents' section text.
    """
    return {m for d in documents for s in d.get("sections", []) for m in DOC_ID_RE.findall(s["text"])}


def check_citations(draft: Draft, allowed_ids: set[str]) -> list[str]:
    """Deterministic grounding check, run before the LLM reviewer (cheap, cannot be talked out of it).

    Args:
        draft: Writer output.
        allowed_ids: Ids of the documents actually retrieved for this question.

    Returns:
        Issues for any cited id that was not retrieved, or for an answer with no citations at all.
    """
    issues = [f"Cites {i}, which was not in the retrieved documents. Remove it or use a retrieved id."
              for i in sorted(set(draft.cited_ids) - allowed_ids)]
    if not draft.cited_ids:
        issues.append("The answer cites no documents. Cite the INC-/RB- ids that support each claim.")
    return issues


async def review(llm: LLM, question: str, draft: Draft, material: str, allowed_ids: set[str]) -> Review:
    """Evaluate a draft: code check for citations first, then a Sonnet review for grounding.

    Args:
        llm: Claude client.
        question: The user's question.
        draft: The writer's draft.
        material: The same material the writer was given.
        allowed_ids: Retrieved document ids.

    Returns:
        Review; `approved` is False if either check fails.
    """
    issues = check_citations(draft, allowed_ids)
    if issues:
        llm.tracer.event("reviewer", f"rejected by citation check: {issues[0][:90]}")
        return Review(approved=False, issues=issues)
    r = await llm.structured(agent="reviewer", model=SONNET, system=REVIEWER_SYSTEM,
                             user=f"Question: {question}\n\nMaterial:\n{material}\n\nDraft:\n{draft.answer_markdown}",
                             schema=Review, tool_name="submit_review", max_tokens=800)
    llm.tracer.event("reviewer", "approved" if r.approved else f"rejected: {r.issues[:2]}")
    return r
