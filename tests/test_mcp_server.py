"""MCP server tests: a real MCP client talks to the server in-process (no subprocess, no network).

Covers tool discovery and schemas, structured results, filters, every structured-error path, notes,
the resource and the prompt, and that tool descriptions stay model-facing (no developer docs leaking in).
"""

from __future__ import annotations

import asyncio
import json
import os

import pytest
from mcp import Client

from resilience_copilot.chunking import chunk_document
from resilience_copilot.config import get_settings
from resilience_copilot.corpus import load_corpus
from resilience_copilot.embeddings import HashEmbedder
from resilience_copilot.store import Store


@pytest.fixture(scope="module", autouse=True)
def env(tmp_path_factory):
    """Module fixture: point the server at a temp Qdrant (hash embedder) and a temp notes file, then ingest."""
    tmp = tmp_path_factory.mktemp("mcp")
    os.environ.update(RC_EMBEDDER="hash", RC_QDRANT_PATH=str(tmp / "qdrant"), RC_NOTES_PATH=str(tmp / "notes.jsonl"))
    os.environ.pop("RC_QDRANT_URL", None)
    s = get_settings()
    st = Store(s, HashEmbedder())
    st.recreate()
    st.upsert([c for d in load_corpus(s.corpus_dir) for c in chunk_document(d)])
    st.close()
    yield
    for k in ("RC_EMBEDDER", "RC_QDRANT_PATH", "RC_NOTES_PATH"):
        os.environ.pop(k, None)


def call(tool: str, args: dict):
    """Call one tool on the server through an in-process MCP Client.

    Args:
        tool: Tool name.
        args: Tool arguments.

    Returns:
        The CallToolResult.
    """
    from resilience_copilot.mcp_server import mcp

    async def go():
        """Open a client session, call the tool, return the result."""
        async with Client(mcp) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(go())


def error_of(result) -> dict:
    """Assert a result is a tool error and parse its JSON payload.

    Args:
        result: CallToolResult expected to have is_error=True.

    Returns:
        The error dict (error_code, message, hint).
    """
    assert result.is_error, result
    text = result.content[0].text  # SDK 2.x prefixes "Error executing tool <name>: " to the ToolError message
    return json.loads(text[text.index("{"):])


def test_lists_three_tools_with_schemas():
    """Exactly three tools are listed, with length limits and read-only/write annotations."""
    from resilience_copilot.mcp_server import mcp

    async def go():
        """List tools over an in-process client."""
        async with Client(mcp) as client:
            return await client.list_tools()

    tools = {t.name: t for t in asyncio.run(go()).tools}
    assert set(tools) == {"search_knowledge_base", "get_document", "add_note"}
    q = tools["search_knowledge_base"].input_schema["properties"]["query"]
    assert q["minLength"] == 3 and q["maxLength"] == 500
    assert tools["search_knowledge_base"].annotations.read_only_hint is True
    assert tools["add_note"].annotations.read_only_hint is False


def test_search_returns_structured_hits():
    """search_knowledge_base returns structured hits with doc_id, section, text and score."""
    r = call("search_knowledge_base", {"query": "x509 certificate has expired", "k": 3})
    assert not r.is_error
    hits = r.structured_content["results"]
    assert len(hits) == 3 and {"doc_id", "section", "text", "score"} <= set(hits[0])


def test_search_filter_by_type_and_service():
    """doc_type and service filters are applied."""
    r = call("search_knowledge_base", {"query": "database failover", "doc_type": "runbook", "service": "ledger-db"})
    assert all(h["doc_type"] == "runbook" and "ledger-db" in h["services"] for h in r.structured_content["results"])


def test_unknown_service_is_invalid_input_with_valid_list():
    """A misspelled service returns INVALID_INPUT and lists the valid services."""
    err = error_of(call("search_knowledge_base", {"query": "slow", "service": "paymnts-api"}))
    assert err["error_code"] == "INVALID_INPUT" and "payments-api" in err["hint"]


def test_schema_rejects_too_short_query():
    """A 1-character query is rejected by the input schema."""
    r = call("search_knowledge_base", {"query": "x"})
    assert r.is_error  # rejected by the input schema before our code runs


def test_get_document_sections_and_related():
    """get_document returns sections in order and reverse-linked runbooks in `related`."""
    r = call("get_document", {"doc_id": "INC-2026-021"})
    doc = r.structured_content
    assert doc["doc_type"] == "postmortem"
    assert [s["heading"] for s in doc["sections"]][:2] == ["Summary", "Impact"]
    assert "RB-005" in doc["related"]  # reverse link: RB-005 lists INC-2026-021


def test_get_document_not_found_suggests_close_ids():
    """An unknown id returns NOT_FOUND with the closest real ids."""
    err = error_of(call("get_document", {"doc_id": "INC-2026-022"}))
    assert err["error_code"] == "NOT_FOUND" and "INC-2026-021" in err["hint"]


def test_get_document_bad_pattern_rejected():
    """An id that doesn't match the pattern is rejected by the schema."""
    assert call("get_document", {"doc_id": "retry storm"}).is_error


def test_add_note_then_visible_in_document():
    """A note added with add_note appears in get_document's notes."""
    r = call("add_note", {"doc_id": "RB-005", "note": "Breaker open_seconds=120 helped in a game day.", "author": "test"})
    assert not r.is_error and r.structured_content["note_id"]
    doc = call("get_document", {"doc_id": "RB-005"}).structured_content
    assert any("game day" in n["note"] for n in doc["notes"])


def test_index_missing_is_index_not_ready(tmp_path):
    """Pointing at an empty Qdrant folder returns INDEX_NOT_READY with an `rc ingest` hint."""
    old = os.environ["RC_QDRANT_PATH"]
    os.environ["RC_QDRANT_PATH"] = str(tmp_path / "empty")
    try:
        err = error_of(call("search_knowledge_base", {"query": "retry storm"}))
        assert err["error_code"] == "INDEX_NOT_READY" and "rc ingest" in err["hint"]
    finally:
        os.environ["RC_QDRANT_PATH"] = old


def test_services_resource_and_prompt():
    """The kb://services resource lists services and the triage prompt mentions the search tool."""
    from resilience_copilot.mcp_server import mcp

    async def go():
        """Read the resource and render the prompt over an in-process client."""
        async with Client(mcp) as client:
            res = await client.read_resource("kb://services")
            pr = await client.get_prompt("triage_incident", {"symptoms": "429s from card processor"})
            return res, pr

    res, pr = asyncio.run(go())
    names = [s["name"] for s in json.loads(res.contents[0].text)["services"]]
    assert "payments-api" in names
    assert "search_knowledge_base" in pr.messages[0].content.text


def test_tool_descriptions_are_model_facing():
    """Tool descriptions come from description=, not docstrings: no developer sections leak to the model."""
    from resilience_copilot.mcp_server import mcp

    async def go():
        """List tools over an in-process client."""
        async with Client(mcp) as client:
            return await client.list_tools()

    for tool in asyncio.run(go()).tools:
        assert tool.description and len(tool.description) < 400, tool.name
        assert "Args:" not in tool.description and "Raises:" not in tool.description, tool.name


def test_parallel_searches_all_succeed():
    """Five concurrent searches (as parallel agents do) all succeed: store access is serialised by a lock."""
    from resilience_copilot.mcp_server import mcp

    async def go():
        """Fire five searches at once over one client session."""
        async with Client(mcp) as client:
            queries = ["retry storm", "certificate expired", "database failover", "consumer lag", "config rollback"]
            return await asyncio.gather(*[client.call_tool("search_knowledge_base", {"query": q, "k": 2})
                                          for q in queries])

    results = asyncio.run(go())
    assert all(not r.is_error for r in results), [r.content[0].text[:120] for r in results if r.is_error]
