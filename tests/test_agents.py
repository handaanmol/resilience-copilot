"""Agent workflow tests, fully offline: a scripted fake replaces Claude; the MCP server and index are real.

The fake answers each agent based on the "ROLE: ..." line of its system prompt, so these tests check the
orchestration logic (routing, parallel retrievers, tool execution over MCP, the review loop, citation
guard, error handling) without an API key or network.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable

import pytest

from resilience_copilot.agents.llm import LLM, AgentError
from resilience_copilot.agents.mcp_tools import Toolbox
from resilience_copilot.agents.pipeline import OUT_OF_SCOPE_REPLY, answer
from resilience_copilot.chunking import chunk_document
from resilience_copilot.config import get_settings
from resilience_copilot.corpus import load_corpus
from resilience_copilot.embeddings import HashEmbedder
from resilience_copilot.store import Store


# ------------------------------------------------------------------ fake Claude
@dataclass
class Block:
    """Minimal stand-in for an SDK content block (text or tool_use)."""

    type: str
    text: str = ""
    id: str = ""
    name: str = ""
    input: dict = field(default_factory=dict)


@dataclass
class Usage:
    """Minimal stand-in for SDK token usage."""

    input_tokens: int = 100
    output_tokens: int = 50
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0


@dataclass
class Msg:
    """Minimal stand-in for an SDK Message."""

    content: list[Block]
    usage: Usage = field(default_factory=Usage)
    stop_reason: str = "tool_use"


def tool(name: str, args: dict, call_id: str = "t1") -> Msg:
    """Build a fake response that calls one tool.

    Args:
        name: Tool name.
        args: Tool input.
        call_id: tool_use id.

    Returns:
        A Msg with one tool_use block.
    """
    return Msg([Block(type="tool_use", id=call_id, name=name, input=args)])


class FakeClient:
    """Fake `AsyncAnthropic`: `responders[ROLE](kwargs) -> Msg`, and a log of every request."""

    def __init__(self, responders: dict[str, Callable[[dict], Msg]]):
        """Args:
            responders: Map from role name (e.g. "ROUTER") to a function of the request kwargs.
        """
        self.responders = responders
        self.requests: list[tuple[str, dict]] = []
        self.messages = self  # so client.messages.create(...) works

    async def create(self, **kwargs: Any) -> Msg:
        """Dispatch to the responder for the role named on the system prompt's first line.

        Args:
            **kwargs: Messages API arguments.

        Returns:
            The scripted Msg.
        """
        role = kwargs["system"].splitlines()[0].replace("ROLE:", "").strip()
        self.requests.append((role, kwargs))
        assert kwargs.get("tool_choice", {}).get("type") not in ("tool", "any"), "forced tool_choice is rejected by Sonnet 5.5"
        for m in kwargs["messages"]:  # API contract: no empty text blocks anywhere in the conversation
            blocks = m["content"] if isinstance(m["content"], list) else [{"type": "text", "text": m["content"]}]
            assert all(b.get("text", "x").strip() for b in blocks if b.get("type") == "text"), "empty text block"
        msg = self.responders[role](kwargs)
        if asyncio.iscoroutine(msg):  # responders may be async (e.g. to simulate a slow model)
            msg = await msg
        if "output_config" in kwargs and msg.content and msg.content[0].type == "tool_use":
            # structured-output agents answer with JSON text, not a tool call
            msg = Msg([Block(type="text", text=json.dumps(msg.content[0].input))])
        return msg

    def count(self, role: str) -> int:
        """Number of requests a role made.

        Args:
            role: Role name.

        Returns:
            Request count.
        """
        return sum(1 for r, _ in self.requests if r == role)


def has_tool_result(kwargs: dict) -> bool:
    """Whether the last user message carries tool results (i.e. the retriever already searched).

    Args:
        kwargs: Request kwargs.

    Returns:
        True if the last message contains a tool_result block.
    """
    last = kwargs["messages"][-1]["content"]
    return isinstance(last, list) and any(b.get("type") == "tool_result" for b in last)


ROUTE_TRIAGE = lambda kw: tool("submit_route", {"label": "triage", "reason": "live problem"})  # noqa: E731
PLAN_2 = lambda kw: tool("submit_plan", {"angles": ["card-processor retry storm", "circuit breaker runbook"],  # noqa: E731
                                          "rationale": "symptom + fix"})


def retriever(kw: dict) -> Msg:
    """Fake retriever: first search via MCP, then submit evidence naming the incident and runbook.

    Args:
        kw: Request kwargs.

    Returns:
        A search tool call on the first turn, submit_evidence after.
    """
    if not has_tool_result(kw):
        msg = tool("search_knowledge_base", {"query": "card-processor retry storm 429", "k": 3})
        msg.content.insert(0, Block(type="text", text=""))  # the real API sometimes sends this
        return msg
    return tool("submit_evidence", {"angle": "x", "queries_used": ["card-processor retry storm 429"],
                                    "passages": [{"doc_id": "INC-2026-021", "section": "Root cause", "why": "same"},
                                                 {"doc_id": "RB-005", "section": "Step 2", "why": "fix"}]}, "t2")


FINDINGS = lambda kw: tool("submit_findings", {  # noqa: E731
    "similar_incidents": [{"doc_id": "INC-2026-021", "why_similar": "processor slowdown + retries"}],
    "steps": [{"doc_id": "RB-005", "section": "Step 2: Stop making it worse",
               "action": "Set payments.retries.enabled=false if retries exceed budget"}],
    "first_checks": ["card-processor p99 and 429 rate"], "gaps": [], "confidence": "high"})
GOOD_DRAFT = {"answer_markdown": "### Have we seen this before?\nYes [INC-2026-021].\n### What to do now\n"
                                 "1. Disable retries [RB-005]\n### Check first\nProcessor 429s.",
              "cited_ids": ["INC-2026-021", "RB-005"]}
APPROVE = lambda kw: tool("submit_review", {"approved": True, "issues": []})  # noqa: E731


# ------------------------------------------------------------------ fixtures
@pytest.fixture(scope="module")
def mcp_server(tmp_path_factory):
    """A real MCP server over a hash-embedded temp index (offline).

    Yields:
        The `mcp` server object, for in-process Toolbox connections.
    """
    tmp = tmp_path_factory.mktemp("agents")
    os.environ.update(RC_EMBEDDER="hash", RC_QDRANT_PATH=str(tmp / "q"), RC_NOTES_PATH=str(tmp / "n.jsonl"),
                      RC_RUNS_DIR=str(tmp / "runs"))
    os.environ.pop("RC_QDRANT_URL", None)
    s = get_settings()
    st = Store(s, HashEmbedder())
    st.recreate()
    st.upsert([c for d in load_corpus(s.corpus_dir) for c in chunk_document(d)])
    st.close()
    from resilience_copilot.mcp_server import mcp

    yield mcp
    for k in ("RC_EMBEDDER", "RC_QDRANT_PATH", "RC_NOTES_PATH", "RC_RUNS_DIR"):
        os.environ.pop(k, None)


def run(fake: FakeClient, server: Any, question: str):
    """Run the pipeline with a fake Claude and an in-process MCP toolbox.

    Args:
        fake: FakeClient with responders.
        server: MCP server object.
        question: Question to answer.

    Returns:
        (Result, Toolbox) so tests can inspect tool calls.
    """
    async def go():
        """Open the toolbox and answer."""
        async with Toolbox(server) as tb:
            return await answer(question, LLM(client=fake), tb), tb

    return asyncio.run(go())


# ------------------------------------------------------------------ tests
def test_out_of_scope_uses_one_cheap_call_and_no_tools(mcp_server):
    """Routing: an off-topic question costs one router call and never touches tools."""
    fake = FakeClient({"ROUTER": lambda kw: tool("submit_route", {"label": "out_of_scope", "reason": "poem"})})
    res, tb = run(fake, mcp_server, "write me a poem")
    assert res.answer == OUT_OF_SCOPE_REPLY and len(fake.requests) == 1 and tb.calls == []
    assert fake.requests[0][1]["model"] == "claude-haiku-5-5"


def test_triage_full_flow(mcp_server):
    """Full path: plan -> 2 parallel retrievers (real MCP searches) -> analyst -> writer -> reviewer approves."""
    fake = FakeClient({"ROUTER": ROUTE_TRIAGE, "ORCHESTRATOR": PLAN_2, "RETRIEVER": retriever,
                       "ANALYST": FINDINGS, "WRITER": lambda kw: tool("submit_draft", GOOD_DRAFT),
                       "REVIEWER": APPROVE})
    res, tb = run(fake, mcp_server, "payments slow, processor returning 429")
    assert res.route == "triage" and res.approved and res.rounds == 1
    assert fake.count("RETRIEVER") == 4  # 2 workers x (search turn + submit turn)
    assert sum(1 for n, _, _ in tb.calls if n == "search_knowledge_base") == 2
    assert {"INC-2026-021", "RB-005"} <= set(res.documents)
    assert res.cited_ids == ["INC-2026-021", "RB-005"]
    assert res.tracer.totals()["calls"] == len(fake.requests)


def test_reviewer_loop_fixes_invented_citation(mcp_server):
    """Evaluator-optimizer: a draft citing a non-retrieved id is rejected by code, then revised and approved."""
    drafts = iter([{"answer_markdown": "See [INC-2026-999].", "cited_ids": ["INC-2026-999"]}, GOOD_DRAFT])
    fake = FakeClient({"ROUTER": ROUTE_TRIAGE, "ORCHESTRATOR": PLAN_2, "RETRIEVER": retriever,
                       "ANALYST": FINDINGS, "WRITER": lambda kw: tool("submit_draft", next(drafts)),
                       "REVIEWER": APPROVE})
    res, _ = run(fake, mcp_server, "payments slow")
    assert res.rounds == 2 and res.approved and "INC-2026-999" not in res.cited_ids
    assert fake.count("REVIEWER") == 1  # first rejection was the free code check, no LLM call
    revision_prompt = [kw for r, kw in fake.requests if r == "WRITER"][1]["messages"][0]["content"]
    assert "INC-2026-999" in revision_prompt  # feedback reached the writer


def test_lookup_short_path(mcp_server):
    """Lookup: router -> get_document -> writer -> reviewer; no orchestrator, retrievers or analyst."""
    fake = FakeClient({
        "ROUTER": lambda kw: tool("submit_route", {"label": "lookup", "doc_id": "RB-005", "reason": "named doc"}),
        "WRITER": lambda kw: tool("submit_draft", {"answer_markdown": "- Breaker opens at 50% failures [RB-005]",
                                                   "cited_ids": ["RB-005"]}),
        "REVIEWER": APPROVE})
    res, tb = run(fake, mcp_server, "what does RB-005 say?")
    assert res.route == "lookup" and res.documents == ["RB-005"]
    assert fake.count("ORCHESTRATOR") == fake.count("RETRIEVER") == fake.count("ANALYST") == 0
    assert [n for n, _, _ in tb.calls] == ["get_document"]


def test_retriever_recovers_from_tool_error(mcp_server):
    """A retriever that uses a bad service name gets INVALID_INPUT with a hint, then searches correctly."""
    def bad_then_good(kw: dict) -> Msg:
        """Fake retriever: invalid service first, valid search second, then submit.

        Args:
            kw: Request kwargs.

        Returns:
            The next scripted step.
        """
        results = [b for m in kw["messages"] if isinstance(m["content"], list) for b in m["content"]
                   if isinstance(b, dict) and b.get("type") == "tool_result"]
        if not results:
            return tool("search_knowledge_base", {"query": "retry storm", "service": "payments"})
        if len(results) == 1:
            assert results[0]["is_error"] and "payments-api" in results[0]["content"]
            return tool("search_knowledge_base", {"query": "retry storm", "service": "payments-api"}, "t2")
        return retriever({"messages": [{"content": [{"type": "tool_result"}]}]})

    fake = FakeClient({"ROUTER": ROUTE_TRIAGE,
                       "ORCHESTRATOR": lambda kw: tool("submit_plan", {"angles": ["retries"], "rationale": "one"}),
                       "RETRIEVER": bad_then_good, "ANALYST": FINDINGS,
                       "WRITER": lambda kw: tool("submit_draft", GOOD_DRAFT), "REVIEWER": APPROVE})
    res, tb = run(fake, mcp_server, "retry storm?")
    assert [e for _, _, e in tb.calls if True][:2] == [True, False] and res.approved


def test_invalid_structured_output_gets_one_correction(mcp_server):
    """A router reply that fails schema validation is sent back once with the error, then accepted."""
    replies = iter([tool("submit_route", {"label": "panic", "reason": "?"}),
                    tool("submit_route", {"label": "out_of_scope", "reason": "fixed"})])
    fake = FakeClient({"ROUTER": lambda kw: next(replies)})
    res, _ = run(fake, mcp_server, "hello")
    assert res.route == "out_of_scope" and fake.count("ROUTER") == 2


def test_api_failure_is_one_clear_error(mcp_server):
    """A failing API call (e.g. bad key) surfaces as AgentError naming the agent, not a raw SDK traceback."""
    def boom(kw: dict) -> Msg:
        """Simulate an authentication failure.

        Args:
            kw: Request kwargs.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError("AuthenticationError: invalid x-api-key")

    with pytest.raises(AgentError, match="router"):
        run(FakeClient({"ROUTER": boom}), mcp_server, "anything")


def test_strict_schema_is_self_contained_and_closed():
    """Structured-output schemas have no $ref/$defs, close every object, and drop unsupported keywords."""
    from resilience_copilot.agents.llm import strict_schema
    from resilience_copilot.agents.roles import Findings

    sch = strict_schema(Findings)
    text = json.dumps(sch)
    assert "$ref" not in text and "$defs" not in text and "minLength" not in text and "maxItems" not in text
    assert sch["additionalProperties"] is False
    assert sch["properties"]["steps"]["items"]["additionalProperties"] is False


def test_caching_flag_controls_cache_control(mcp_server):
    """With caching on, only multi-turn retriever calls carry cache_control; with it off, none do."""
    from resilience_copilot.agents.llm import Features

    for on in (True, False):
        fake = FakeClient({"ROUTER": ROUTE_TRIAGE, "ORCHESTRATOR": PLAN_2, "RETRIEVER": retriever,
                           "ANALYST": FINDINGS, "WRITER": lambda kw: tool("submit_draft", GOOD_DRAFT), "REVIEWER": APPROVE})

        async def go():
            """Answer with explicit features."""
            async with Toolbox(mcp_server) as tb:
                return await answer("payments slow", LLM(client=fake, features=Features(cache=on)), tb)

        asyncio.run(go())
        cached = {r for r, kw in fake.requests if "cache_control" in kw}
        # only the multi-turn retriever loop is cached; one-shot calls would just pay the 1.25x write surcharge
        assert cached == ({"RETRIEVER"} if on else set())


def test_cost_includes_cache_reads_and_writes():
    """Cost = uncached input + 1.25x cache writes + 0.05x (Sonnet) cache reads + output."""
    from resilience_copilot.agents.llm import Features

    fake = FakeClient({"WRITER": lambda kw: Msg([Block(type="text", text="{}")],
                                                Usage(input_tokens=1000, output_tokens=0,
                                                      cache_creation_input_tokens=1000, cache_read_input_tokens=10000))})
    llm = LLM(client=fake, features=Features())
    asyncio.run(llm.create(agent="writer", model="claude-sonnet-5-5", system="ROLE: WRITER",
                           messages=[{"role": "user", "content": "x"}], cache=True))
    c = llm.tracer.calls[0]
    assert (c.cache_write, c.cache_read) == (1000, 10000)
    assert abs(c.cost_usd - (1000 * 2 + 1000 * 2 * 1.25 + 10000 * 2 * 0.05) / 1e6) < 1e-12


def test_shared_documents_and_trimming(mcp_server):
    """Two retrievers opening the same document cost one MCP call; retrievers see previews, not full text."""
    seen: list[str] = []

    def opener(kw: dict) -> Msg:
        """Fake retriever: open INC-2026-021, then submit; record what the tool result looked like.

        Args:
            kw: Request kwargs.

        Returns:
            The next scripted step.
        """
        if not has_tool_result(kw):
            return tool("get_document", {"doc_id": "INC-2026-021"})
        seen.append(kw["messages"][-1]["content"][0]["content"])
        return tool("submit_evidence", {"angle": "x", "queries_used": [],
                                        "passages": [{"doc_id": "INC-2026-021", "section": "Root cause", "why": "y"}]}, "t2")

    fake = FakeClient({"ROUTER": ROUTE_TRIAGE, "ORCHESTRATOR": PLAN_2, "RETRIEVER": opener, "ANALYST": FINDINGS,
                       "WRITER": lambda kw: tool("submit_draft", GOOD_DRAFT), "REVIEWER": APPROVE})
    res, tb = run(fake, mcp_server, "retry storm")
    assert sum(1 for n, a, _ in tb.calls if n == "get_document" and a["doc_id"] == "INC-2026-021") == 1
    assert tb.doc_cache_hits >= 1
    assert all('"preview"' in s and "previews only" in s for s in seen)


def test_citation_of_document_named_by_retrieved_doc_is_allowed(mcp_server):
    """RB-001 says 'For config changes use RB-006': citing RB-006 passes the code check even if RB-006 wasn't fetched."""
    draft = {"answer_markdown": "Roll back config [RB-006] as RB-001 says [RB-001]; seen in [INC-2026-021] [RB-005].",
             "cited_ids": ["RB-006", "RB-001", "INC-2026-021", "RB-005"]}
    fake = FakeClient({"ROUTER": ROUTE_TRIAGE, "ORCHESTRATOR": PLAN_2, "RETRIEVER": retriever, "ANALYST": FINDINGS,
                       "WRITER": lambda kw: tool("submit_draft", draft), "REVIEWER": APPROVE})
    res, _ = run(fake, mcp_server, "payments slow")
    assert res.approved and res.rounds == 1 and "RB-006" in res.cited_ids
