"""Wire the agents together: `answer(question)` runs the right workflow, with checkpoints, a deadline and safe failure.

    out_of_scope  -> fixed reply, no tools, no further model calls          (routing saves cost)
    lookup        -> get_document -> writer <-> reviewer                    (short path)
    triage/history-> orchestrator -> N retrievers in parallel -> fetch docs + related -> analyst
                     -> writer <-> reviewer (max 2 revisions)                (full path)

Reliability (milestone 4):
- Every stage's output is checkpointed in the run folder (runs.py); `rc ask --resume <run_id>` skips finished stages.
- The whole question has a deadline (RC_DEADLINE_S, default 180 s). On timeout the error names the run to resume.
- One failed retriever doesn't fail the question: the others' evidence is used and the answer carries a warning.
- If the knowledge base (MCP server) is down, the answer says so and no model is asked to guess.
- Every run writes an audit log (trace.json) whether it succeeds or fails.

Input:  a question string (or a run id to resume).
Output: Result with the answer, cited ids, route, review rounds, warnings, run id and the trace.
Used by: cli.py (`rc ask`), bench.py, tests.
"""

from __future__ import annotations

import asyncio
import os
from collections import Counter
from dataclasses import dataclass, field

from .llm import LLM, AgentError, Tracer
from .mcp_tools import Toolbox
from .roles import (Draft, Evidence, Findings, Plan, Review, Route, _doc_text, analyse, plan, referenced_ids, retrieve,
                    review, route, write)
from .runs import Run

MAX_DOCS = 5
MAX_REVISIONS = 2
OUT_OF_SCOPE_REPLY = ("I can only help with Acme Pay reliability questions: incidents, runbooks and on-call triage. "
                      "Try describing a symptom, an error message, or ask about an INC-/RB- document.")
KB_DOWN_REPLY = ("The knowledge base is unavailable right now ({reason}), so I won't guess. Check that the MCP server "
                 "can start (`uv run rc doctor`), then retry. Run id: {run_id}.")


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
        warnings: Partial failures that didn't stop the answer (e.g. one retriever failed).
        run_id: Run folder id (audit log + checkpoints).
        tracer: Calls and events.
    """

    question: str
    route: str
    answer: str
    cited_ids: list[str] = field(default_factory=list)
    approved: bool = True
    rounds: int = 0
    documents: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    run_id: str = ""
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
    """Fetch full documents by id via MCP, skipping ids that don't exist or fail.

    Args:
        toolbox: Open MCP session.
        doc_ids: Ids to fetch.

    Returns:
        get_document results, in the same order (missing ones dropped).
    """
    docs = [await toolbox.get_json("get_document", {"doc_id": d}) for d in doc_ids]
    return [d for d in docs if d]


async def _retrieve_all(llm: LLM, toolbox: Toolbox, question: str, angles: list[str], result: Result) -> list[Evidence]:
    """Run one retriever per angle in parallel; keep the ones that succeed (partial results beat no results).

    Args:
        llm: Claude client.
        toolbox: Open MCP session.
        question: The question.
        angles: Search angles from the plan.
        result: Receives a warning per failed retriever.

    Returns:
        Evidence from the retrievers that succeeded.

    Raises:
        AgentError: If every retriever failed.
    """
    outcomes = await asyncio.gather(*[retrieve(llm, toolbox, question, a, i + 1) for i, a in enumerate(angles)],
                                    return_exceptions=True)
    evidence = [o for o in outcomes if isinstance(o, Evidence)]
    for angle, o in zip(angles, outcomes):
        if isinstance(o, BaseException):
            msg = f"retriever for '{angle}' failed ({type(o).__name__}: {str(o)[:120]}); answer may be incomplete"
            result.warnings.append(msg)
            llm.tracer.event("pipeline", "PARTIAL: " + msg)
    if not evidence:
        raise AgentError("all retrievers failed: " + "; ".join(result.warnings))
    return evidence


async def _write_and_review(llm: LLM, run: Run, question: str, label: str, material: str, allowed: set[str],
                            result: Result) -> None:
    """Evaluator-optimizer loop: draft, review, revise with the reviewer's issues, up to MAX_REVISIONS times.

    Each draft and review is checkpointed (draft_N.json, review_N.json), so a resumed run replays them.

    Args:
        llm: Claude client.
        run: Run folder (checkpoints).
        question: The question.
        label: Route label.
        material: What the writer and reviewer both see.
        allowed: Ids the answer may cite.
        result: Filled in place (answer, cited_ids, approved, rounds).
    """
    feedback: list[str] | None = None
    verdict = Review(approved=False, issues=[])
    for i in range(1, MAX_REVISIONS + 2):
        fb = feedback
        draft = await run.stage(f"draft_{i}", Draft, lambda: write(llm, question, label, material, fb))
        result.rounds = i
        verdict = await run.stage(f"review_{i}", Review, lambda: review(llm, question, draft, material, allowed))
        result.answer, result.cited_ids = draft.answer_markdown, draft.cited_ids
        if verdict.approved:
            break
        feedback = verdict.issues
    result.approved = verdict.approved
    if not verdict.approved:
        result.answer += "\n\n> ⚠️ Not fully verified by the reviewer: " + "; ".join(verdict.issues[:3])


async def _pipeline(llm: LLM, toolbox: Toolbox, run: Run, result: Result) -> None:
    """The workflow itself, stage by stage, each stage checkpointed.

    Args:
        llm: Claude client.
        toolbox: Open MCP session.
        run: Run folder.
        result: Filled in place.
    """
    question = run.question
    toolbox.share_docs = llm.features.doc_cache
    r = await run.stage("route", Route, lambda: route(llm, question))
    result.route = r.label

    if r.label == "out_of_scope":
        result.answer = OUT_OF_SCOPE_REPLY
        return

    if r.label == "lookup" and r.doc_id:
        docs = await run.stage("documents", list[dict], lambda: _fetch(toolbox, [r.doc_id]))
        if docs:
            result.documents = [r.doc_id]
            await _write_and_review(llm, run, question, "lookup", _doc_text(docs[0]),
                                    {r.doc_id} | referenced_ids(docs), result)
            return
        if toolbox.unavailable:
            result.answer = KB_DOWN_REPLY.format(reason=toolbox.unavailable, run_id=run.id)
            return
        llm.tracer.event("pipeline", f"{r.doc_id} not found; treating as history question")
        result.route = "history"

    label = "triage" if result.route == "lookup" else result.route
    p = await run.stage("plan", Plan, lambda: plan(llm, question, label))
    evidence = await run.stage("evidence", list[Evidence],
                               lambda: _retrieve_all(llm, toolbox, question, p.angles, result))

    async def fetch_docs() -> list[dict]:
        """Fetch the best-supported documents, then follow 'related' links of postmortems once.

        Returns:
            Documents for the analyst.
        """
        doc_ids = _rank_doc_ids(evidence)
        docs = await _fetch(toolbox, doc_ids)
        extra = [rel for d in docs if d["doc_type"] == "postmortem" for rel in d["related"]
                 if rel not in doc_ids][: max(0, MAX_DOCS + 2 - len(docs))]
        return docs + await _fetch(toolbox, list(dict.fromkeys(extra)))

    docs = await run.stage("documents", list[dict], fetch_docs)
    result.documents = [d["doc_id"] for d in docs]
    llm.tracer.event("pipeline", f"documents for analysis: {result.documents} "
                                 f"(MCP get_document calls saved by sharing: {toolbox.doc_cache_hits})")
    if not docs:
        if toolbox.unavailable:
            result.answer = KB_DOWN_REPLY.format(reason=toolbox.unavailable, run_id=run.id)
        else:
            result.answer = "I couldn't find anything relevant in the runbooks or postmortems for this question."
        return

    findings = await run.stage("findings", Findings,
                               lambda: analyse(llm, question, docs, [pp for ev in evidence for pp in ev.passages]))
    llm.tracer.event("analyst" if "findings" not in run.reused else "pipeline",
                     "findings loaded from checkpoint" if "findings" in run.reused else "findings ready")
    allowed = set(result.documents) | referenced_ids(docs)  # retrieved docs + ids they explicitly point to
    await _write_and_review(llm, run, question, label, findings.model_dump_json(indent=1), allowed, result)
    if result.warnings:
        result.answer += "\n\n> ⚠️ Partial answer: " + "; ".join(result.warnings)


async def answer(question: str | None = None, llm: LLM | None = None, toolbox: Toolbox | None = None,
                 resume: str | None = None, deadline_s: float | None = None) -> Result:
    """Answer one on-call question with the multi-agent workflow (or resume a previous run).

    Args:
        question: The user's question (ignored when resuming; read from the run folder).
        llm: Claude client; a real one (needs ANTHROPIC_API_KEY) if None.
        toolbox: Open MCP session; a stdio session to rc-mcp is opened (and closed) if None.
        resume: Run id to resume; finished stages are loaded from its checkpoints.
        deadline_s: Time limit for the whole question; RC_DEADLINE_S or 180 s if None.

    Returns:
        Result with answer, citations, route, rounds, warnings, run id and trace.

    Raises:
        AgentError: On failure or timeout; the message names the run id to resume.
    """
    llm = llm or LLM()
    if toolbox is None:
        async with Toolbox() as tb:
            return await answer(question, llm, tb, resume, deadline_s)
    run = Run(run_id=resume) if resume else Run(question=question)
    if run.resumed:
        llm.tracer.event("pipeline", f"resuming run {run.id}")
    result = Result(question=run.question, route="", answer="", run_id=run.id, tracer=llm.tracer)
    deadline = deadline_s if deadline_s is not None else float(os.environ.get("RC_DEADLINE_S", "180"))
    hint = f"Finished stages are saved; resume with: uv run rc ask --resume {run.id}"
    try:
        await asyncio.wait_for(_pipeline(llm, toolbox, run, result), timeout=deadline)
    except TimeoutError:
        run.finish(llm.tracer, "timeout", error=f"deadline {deadline:g}s exceeded")
        raise AgentError(f"Question timed out after {deadline:g}s. {hint}") from None
    except AgentError as e:
        run.finish(llm.tracer, "failed", error=str(e))
        raise AgentError(f"{e} {hint}") from None
    if run.reused:
        llm.tracer.event("pipeline", f"reused checkpoints: {run.reused}")
    run.finish(llm.tracer, "partial" if result.warnings else "ok", result)
    return result
