"""Wire the agents together: `answer(question)` runs the right workflow for the question type.

    out_of_scope  -> fixed reply, no tools, no further model calls          (routing saves cost)
    lookup        -> get_document -> writer                                 (short path)
    triage/history-> orchestrator -> N retrievers in parallel -> fetch docs -> analyst
                     -> writer <-> reviewer (max 2 revisions)                (full path)

Input:  a question string.
Output: Result with the answer, cited ids, route, review rounds and the trace.
Used by: cli.py (`rc ask`), tests.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field

from .llm import LLM, Tracer
from .mcp_tools import Toolbox
from .roles import Evidence, Review, analyse, plan, retrieve, review, route, write

MAX_DOCS = 5
MAX_REVISIONS = 2
OUT_OF_SCOPE_REPLY = ("I can only help with Acme Pay reliability questions: incidents, runbooks and on-call triage. "
                      "Try describing a symptom, an error message, or ask about an INC-/RB- document.")


@dataclass
class Result:
    """Everything `rc ask` prints.

    Attributes:
        question: The question asked.
        route: Router label.
        answer: Final markdown answer.
        cited_ids: Documents cited.
        approved: Whether the reviewer approved the final draft (False = best effort after max revisions).
        rounds: Writer drafts produced (1 = approved first time).
        documents: Ids of documents given to the analyst/writer.
        tracer: Calls and events.
    """

    question: str
    route: str
    answer: str
    cited_ids: list[str] = field(default_factory=list)
    approved: bool = True
    rounds: int = 0
    documents: list[str] = field(default_factory=list)
    tracer: Tracer = field(default_factory=Tracer)


def _rank_doc_ids(evidence: list[Evidence]) -> list[str]:
    """Order documents by how many retrievers/passages pointed at them; keep at most MAX_DOCS.

    Args:
        evidence: Results from all retrievers.

    Returns:
        Document ids, most supported first.
    """
    counts = Counter(p.doc_id for ev in evidence for p in ev.passages)
    return [doc_id for doc_id, _ in counts.most_common(MAX_DOCS)]


async def _fetch(toolbox: Toolbox, doc_ids: list[str]) -> list[dict]:
    """Fetch full documents by id via MCP, skipping ids that don't exist.

    Args:
        toolbox: Open MCP session.
        doc_ids: Ids to fetch.

    Returns:
        get_document results, in the same order (missing ones dropped).
    """
    docs = [await toolbox.get_json("get_document", {"doc_id": d}) for d in doc_ids]
    return [d for d in docs if d]


async def _write_and_review(llm: LLM, question: str, label: str, material: str, allowed: set[str],
                            result: Result) -> None:
    """Evaluator-optimizer loop: draft, review, revise with the reviewer's issues, up to MAX_REVISIONS times.

    Args:
        llm: Claude client.
        question: The question.
        label: Route label.
        material: What the writer and reviewer both see.
        allowed: Ids the answer may cite.
        result: Filled in place (answer, cited_ids, approved, rounds).
    """
    feedback: list[str] | None = None
    verdict = Review(approved=False, issues=[])
    for _ in range(MAX_REVISIONS + 1):
        draft = await write(llm, question, label, material, feedback)
        result.rounds += 1
        verdict = await review(llm, question, draft, material, allowed)
        result.answer, result.cited_ids = draft.answer_markdown, draft.cited_ids
        if verdict.approved:
            break
        feedback = verdict.issues
    result.approved = verdict.approved
    if not verdict.approved:
        result.answer += ("\n\n> ⚠️ Not fully verified by the reviewer: " + "; ".join(verdict.issues[:3]))


async def answer(question: str, llm: LLM | None = None, toolbox: Toolbox | None = None) -> Result:
    """Answer one on-call question with the multi-agent workflow.

    Args:
        question: The user's question.
        llm: Claude client; a real one (needs ANTHROPIC_API_KEY) if None.
        toolbox: Open MCP session; a stdio session to rc-mcp is opened (and closed) if None.

    Returns:
        Result with answer, citations, route, rounds and trace.

    Raises:
        AgentError: If a Claude call fails (bad key, network) or an agent can't produce valid output.
    """
    llm = llm or LLM()
    if toolbox is None:
        async with Toolbox() as tb:
            return await answer(question, llm, tb)

    r = await route(llm, question)
    result = Result(question=question, route=r.label, answer="", tracer=llm.tracer)

    if r.label == "out_of_scope":
        result.answer = OUT_OF_SCOPE_REPLY
        return result

    if r.label == "lookup" and r.doc_id:
        docs = await _fetch(toolbox, [r.doc_id])
        if docs:
            from .roles import _doc_text

            result.documents = [r.doc_id]
            await _write_and_review(llm, question, "lookup", _doc_text(docs[0]), {r.doc_id}, result)
            return result
        llm.tracer.event("pipeline", f"{r.doc_id} not found; treating as history question")
        r.label = "history"
        result.route = "history"

    label = "triage" if r.label == "lookup" else r.label
    p = await plan(llm, question, label)
    evidence = await asyncio.gather(*[retrieve(llm, toolbox, question, angle, i + 1)
                                      for i, angle in enumerate(p.angles)])
    doc_ids = _rank_doc_ids(evidence)
    docs = await _fetch(toolbox, doc_ids)
    # follow 'related' links of fetched postmortems once, so the runbook with the fix is present
    extra = [rel for d in docs if d["doc_type"] == "postmortem" for rel in d["related"]
             if rel not in doc_ids][: max(0, MAX_DOCS + 2 - len(docs))]
    docs += await _fetch(toolbox, list(dict.fromkeys(extra)))
    result.documents = [d["doc_id"] for d in docs]
    llm.tracer.event("pipeline", f"documents for analysis: {result.documents}")
    if not docs:
        result.answer = "I couldn't find anything relevant in the runbooks or postmortems for this question."
        return result

    findings = await analyse(llm, question, docs, [pp for ev in evidence for pp in ev.passages])
    material = findings.model_dump_json(indent=1)
    await _write_and_review(llm, question, label, material, set(result.documents), result)
    return result
