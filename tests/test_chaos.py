"""Chaos tests: inject failures on purpose and assert the system degrades safely (offline, fake Claude, real MCP).

Each test states the failure, then the expected behaviour:

    MCP server down          -> answer says the knowledge base is unavailable; no model is asked to guess
    empty search results     -> "couldn't find anything"; no writer call, no invented citations
    bad tool input           -> schema error reaches the agent as a tool error; the run still completes
    one retriever crashes    -> partial answer from the others, with a visible warning; audit status "partial"
    Claude too slow          -> deadline error naming the run; checkpoints saved; --resume finishes without
                                re-running finished stages
    malformed output twice   -> one clear error naming the agent and the run to resume; audit status "failed"
    every run                -> audit log trace.json with status, calls and answer
"""

from __future__ import annotations

import asyncio
import json

import pytest
from test_agents import (APPROVE, FINDINGS, GOOD_DRAFT, PLAN_2, ROUTE_TRIAGE, FakeClient, Msg, has_tool_result,  # noqa: F401
                         mcp_server, retriever, tool)

from resilience_copilot.agents.llm import LLM, AgentError
from resilience_copilot.agents.mcp_tools import Toolbox
from resilience_copilot.agents.pipeline import answer
from resilience_copilot.agents.runs import Run, runs_dir

WRITE_OK = lambda kw: tool("submit_draft", GOOD_DRAFT)  # noqa: E731


def submit_nothing(kw: dict) -> Msg:
    """Fake retriever that searches once, then submits no passages.

    Args:
        kw: Request kwargs.

    Returns:
        A search call first, then an empty submit_evidence.
    """
    if not has_tool_result(kw):
        return tool("search_knowledge_base", {"query": "zzz unrelated", "k": 2})
    return tool("submit_evidence", {"angle": "x", "queries_used": ["zzz"], "passages": []}, "t2")


def run_pipeline(fake: FakeClient, server, question: str | None = None, patch=None, **kw):
    """Run the pipeline with a fake Claude and an in-process MCP session.

    Args:
        fake: Scripted Claude.
        server: MCP server object.
        question: Question (None when resuming).
        patch: Optional function(toolbox) applied after connecting, to inject failures.
        **kw: Passed to `answer` (e.g. resume, deadline_s).

    Returns:
        (Result, Toolbox).
    """
    async def go():
        """Connect, inject, answer."""
        async with Toolbox(server) as tb:
            if patch:
                patch(tb)
            return await answer(question, LLM(client=fake), tb, **kw), tb

    return asyncio.run(go())


def trace_of(run_id: str) -> dict:
    """Load a run's audit log.

    Args:
        run_id: Run id.

    Returns:
        Parsed trace.json.
    """
    return json.loads((runs_dir() / run_id / "trace.json").read_text())


def test_chaos_mcp_server_down(mcp_server):
    """MCP server dies: retrievers get BACKEND_UNAVAILABLE tool errors; the answer refuses to guess."""
    def kill(tb: Toolbox) -> None:
        """Make every MCP request fail like a crashed server.

        Args:
            tb: The toolbox to sabotage.
        """
        async def dead(*a, **k):
            """Simulate a broken pipe to the server.

            Raises:
                ConnectionError: Always.
            """
            raise ConnectionError("broken pipe")
        tb._client.call_tool = dead

    fake = FakeClient({"ROUTER": ROUTE_TRIAGE, "ORCHESTRATOR": PLAN_2, "RETRIEVER": submit_nothing,
                       "ANALYST": FINDINGS, "WRITER": WRITE_OK, "REVIEWER": APPROVE})
    res, tb = run_pipeline(fake, mcp_server, "payments slow", patch=kill)
    assert "knowledge base is unavailable" in res.answer and "ConnectionError" in res.answer
    assert fake.count("ANALYST") == fake.count("WRITER") == 0 and res.cited_ids == []
    retr_results = [b for r, kw in fake.requests if r == "RETRIEVER" for m in kw["messages"]
                    if isinstance(m["content"], list) for b in m["content"] if b.get("type") == "tool_result"]
    assert retr_results and all("BACKEND_UNAVAILABLE" in b["content"] for b in retr_results)


def test_chaos_empty_results(mcp_server):
    """Nothing relevant found: say so; no analyst/writer call, no invented citations."""
    fake = FakeClient({"ROUTER": ROUTE_TRIAGE, "ORCHESTRATOR": PLAN_2, "RETRIEVER": submit_nothing})
    res, _ = run_pipeline(fake, mcp_server, "how do I bake bread on the payments cluster")
    assert "couldn't find anything relevant" in res.answer and res.cited_ids == []
    assert fake.count("WRITER") == 0 and trace_of(res.run_id)["status"] == "ok"


def test_chaos_bad_tool_input(mcp_server):
    """The agent sends invalid tool input: the schema error comes back as a tool error and the run completes."""
    seen: list[dict] = []

    def clumsy(kw: dict) -> Msg:
        """Fake retriever: invalid get_document id first, then a normal search + submit.

        Args:
            kw: Request kwargs.

        Returns:
            The next scripted step.
        """
        results = [b for m in kw["messages"] if isinstance(m["content"], list) for b in m["content"]
                   if isinstance(b, dict) and b.get("type") == "tool_result"]
        if not results:
            return tool("get_document", {"doc_id": "retry storm"})
        if len(results) == 1:
            seen.append(results[0])
        return retriever({"messages": [{"content": [{"type": "tool_result"}]}]})

    fake = FakeClient({"ROUTER": ROUTE_TRIAGE, "ORCHESTRATOR": lambda kw: tool("submit_plan", {"angles": ["a"], "rationale": "r"}),
                       "RETRIEVER": clumsy, "ANALYST": FINDINGS, "WRITER": WRITE_OK, "REVIEWER": APPROVE})
    res, _ = run_pipeline(fake, mcp_server, "retry storm?")
    assert seen and seen[0]["is_error"] and res.approved


def test_chaos_one_retriever_crashes(mcp_server):
    """One of two retrievers throws: the answer uses the other one's evidence and says it's partial."""
    def flaky(kw: dict) -> Msg:
        """Fake retriever that crashes for the circuit-breaker angle.

        Args:
            kw: Request kwargs.

        Returns:
            Normal retriever behaviour for other angles.

        Raises:
            RuntimeError: For the circuit-breaker angle.
        """
        if "circuit breaker" in kw["messages"][0]["content"]:
            raise RuntimeError("simulated worker crash")
        return retriever(kw)

    fake = FakeClient({"ROUTER": ROUTE_TRIAGE, "ORCHESTRATOR": PLAN_2, "RETRIEVER": flaky, "ANALYST": FINDINGS,
                       "WRITER": WRITE_OK, "REVIEWER": APPROVE})
    res, _ = run_pipeline(fake, mcp_server, "payments slow")
    assert len(res.warnings) == 1 and "circuit breaker" in res.warnings[0]
    assert "Partial answer" in res.answer and res.cited_ids
    assert trace_of(res.run_id)["status"] == "partial"


def test_chaos_slow_claude_hits_deadline_then_resume(mcp_server):
    """The analyst hangs: the deadline stops the run, checkpoints survive, and --resume finishes cheaply."""
    async def hang(kw: dict) -> Msg:
        """Simulate a model call that takes far too long.

        Args:
            kw: Request kwargs.

        Returns:
            Never in time.
        """
        await asyncio.sleep(5)
        return FINDINGS(kw)

    slow = FakeClient({"ROUTER": ROUTE_TRIAGE, "ORCHESTRATOR": PLAN_2, "RETRIEVER": retriever, "ANALYST": hang})
    with pytest.raises(AgentError, match="timed out") as err:
        run_pipeline(slow, mcp_server, "payments slow", deadline_s=0.5)
    run_id = str(err.value).split("--resume ")[1].strip()
    assert trace_of(run_id)["status"] == "timeout"
    assert {"route.json", "plan.json", "evidence.json", "documents.json"} <= {p.name for p in Run(run_id).dir.iterdir()}

    # resume: only the remaining stages run; router/orchestrator/retrievers would KeyError if called
    fast = FakeClient({"ANALYST": FINDINGS, "WRITER": WRITE_OK, "REVIEWER": APPROVE})
    res, _ = run_pipeline(fast, mcp_server, resume=run_id)
    assert res.approved and res.run_id == run_id
    assert {r for r, _ in fast.requests} == {"ANALYST", "WRITER", "REVIEWER"}
    t = trace_of(run_id)
    assert t["status"] == "ok" and t["resumed"] and {"route", "plan", "evidence", "documents"} <= set(t["stages_reused_from_checkpoints"])


def test_chaos_malformed_output_twice(mcp_server):
    """The writer returns broken JSON twice: one clear error naming the agent and the run; audit says failed."""
    fake = FakeClient({"ROUTER": ROUTE_TRIAGE, "ORCHESTRATOR": PLAN_2, "RETRIEVER": retriever, "ANALYST": FINDINGS,
                       "WRITER": lambda kw: Msg([type("B", (), {"type": "text", "text": "not json {"})()])})
    with pytest.raises(AgentError, match=r"writer.*resume") as err:
        run_pipeline(fake, mcp_server, "payments slow")
    run_id = str(err.value).split("--resume ")[1].strip()
    assert trace_of(run_id)["status"] == "failed" and fake.count("WRITER") == 2


def test_every_run_writes_an_audit_log(mcp_server):
    """A normal run writes trace.json with status, every call, and the final answer."""
    fake = FakeClient({"ROUTER": ROUTE_TRIAGE, "ORCHESTRATOR": PLAN_2, "RETRIEVER": retriever, "ANALYST": FINDINGS,
                       "WRITER": WRITE_OK, "REVIEWER": APPROVE})
    res, _ = run_pipeline(fake, mcp_server, "payments slow")
    t = trace_of(res.run_id)
    assert t["status"] == "ok" and len(t["calls"]) == len(fake.requests)
    assert t["result"]["cited_ids"] == ["INC-2026-021", "RB-005"] and t["question"] == "payments slow"
