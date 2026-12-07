"""MCP client side: connect to the rc-mcp server and expose its tools to Claude.

The agents never import the search code directly. They go through the same MCP interface as Claude Code
and MCP Inspector, so the server's schemas, descriptions and structured errors are exactly what Claude sees.

- Production (`rc ask`): starts the server as a subprocess over stdio (`python -m resilience_copilot.mcp_server`).
- Tests: connect in-process to the `mcp` server object (no subprocess).

Input:  tool names and arguments chosen by Claude.
Output: tool definitions in Claude's format, and tool results as (text, is_error).
Used by: roles.py (retriever), pipeline.py (lookup path, fetching documents for the analyst).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

from mcp import Client, StdioServerParameters


class Toolbox:
    """An open MCP session plus helpers to hand its tools to Claude. Use as `async with Toolbox() as tb:`."""

    def __init__(self, server: Any = None):
        """Prepare the connection (opened in `__aenter__`).

        Args:
            server: An in-process MCPServer (tests). None launches `rc-mcp` over stdio with the current
                Python and environment (so RC_* settings carry over).
        """
        if server is None:
            server = StdioServerParameters(command=sys.executable, args=["-m", "resilience_copilot.mcp_server"],
                                           env=dict(os.environ))
        # A hung or slow server must not freeze the agents: each MCP request times out (RC_TOOL_TIMEOUT_S, default 30 s).
        self._client = Client(server, read_timeout_seconds=float(os.environ.get("RC_TOOL_TIMEOUT_S", "30")))
        self.unavailable: str | None = None  # set when the MCP server itself failed (down, timeout, broken pipe)
        self._tools: dict[str, Any] = {}
        self.calls: list[tuple[str, dict, bool]] = []
        self.share_docs = True  # set from Features.doc_cache by the pipeline
        self._doc_cache: dict[str, str] = {}
        self._inflight: dict[str, asyncio.Future] = {}  # doc_id -> pending fetch, so parallel agents share it
        self.doc_cache_hits = 0

    async def __aenter__(self) -> "Toolbox":
        """Connect, run the MCP handshake and load the tool list.

        Returns:
            self, ready to use.
        """
        await self._client.__aenter__()
        self._tools = {t.name: t for t in (await self._client.list_tools()).tools}
        return self

    async def __aexit__(self, *exc: Any) -> None:
        """Close the session (and stop the server subprocess, if any).

        The MCP client runs on an internal task group, which wraps any error raised inside the `async with`
        block in an ExceptionGroup. We unwrap it so callers see the original error (e.g. one AgentError line)
        instead of a nested traceback.

        Args:
            *exc: Exception info from the `async with` block, passed through.

        Raises:
            BaseException: The first underlying error, if closing surfaced an ExceptionGroup.
        """
        try:
            await self._client.__aexit__(*exc)
        except BaseExceptionGroup as group:
            raise _first_leaf(group) from None


    def for_claude(self, names: list[str]) -> list[dict]:
        """Convert MCP tool definitions into Claude tool definitions.

        Args:
            names: Which MCP tools to expose to this agent (least privilege: the retriever gets read-only tools).

        Returns:
            [{"name", "description", "input_schema"}, ...] in the order given.
        """
        return [{"name": n, "description": self._tools[n].description or "", "input_schema": self._tools[n].input_schema}
                for n in names]

    async def call(self, name: str, args: dict) -> tuple[str, bool]:
        """Call one MCP tool and return its result as text for Claude.

        Structured results are returned as compact JSON; tool errors keep the server's JSON error text, so
        Claude sees `error_code` and `hint` and can recover. With `share_docs`, each document is fetched over
        MCP once per question and served from memory afterwards (counted in `doc_cache_hits`).

        Args:
            name: Tool name.
            args: Tool arguments chosen by Claude.

        Returns:
            (text, is_error).
        """
        if name == "get_document" and self.share_docs:
            return await self._shared_get_document(args)
        return await self._call_mcp(name, args)

    async def _shared_get_document(self, args: dict) -> tuple[str, bool]:
        """get_document with sharing: one MCP call per document per question, even under concurrency.

        A cached document is returned from memory. If another agent is fetching the same document right now,
        we wait for that fetch instead of starting a second one (parallel retrievers raced here without this).

        Args:
            args: get_document arguments ({"doc_id": ...}).

        Returns:
            (text, is_error) exactly as `_call_mcp` would return them.
        """
        doc_id = args.get("doc_id", "")
        if doc_id in self._doc_cache:
            self.doc_cache_hits += 1
            return self._doc_cache[doc_id], False
        if doc_id in self._inflight:
            self.doc_cache_hits += 1
            return await asyncio.shield(self._inflight[doc_id])
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._inflight[doc_id] = future
        try:
            outcome = await self._call_mcp("get_document", args)
            future.set_result(outcome)
            if not outcome[1]:
                self._doc_cache[doc_id] = outcome[0]
            return outcome
        except BaseException as e:
            future.set_exception(e)
            future.exception()  # mark retrieved, avoid "exception never retrieved" warnings
            raise
        finally:
            self._inflight.pop(doc_id, None)

    async def _call_mcp(self, name: str, args: dict) -> tuple[str, bool]:
        """Call one MCP tool (no caching) and convert the result to (text, is_error).

        Args:
            name: Tool name.
            args: Tool arguments.

        Any failure of the server itself (crash, closed pipe, timeout) is turned into a BACKEND_UNAVAILABLE tool
        error the agent can read, and recorded in `self.unavailable`; it never crashes the agent.

        Returns:
            (text, is_error).
        """
        try:
            result = await self._client.call_tool(name, args)
        except Exception as e:  # server crashed, pipe closed, request timed out, protocol error
            self.unavailable = f"{type(e).__name__}: {str(e)[:150]}"
            self.calls.append((name, args, True))
            return json.dumps({"error_code": "BACKEND_UNAVAILABLE",
                               "message": f"The knowledge-base server did not answer ({self.unavailable}).",
                               "hint": "Do not guess. Submit what you have; the answer will say the knowledge base was unavailable."}), True
        if result.is_error:
            text = result.content[0].text if result.content else "Tool failed with no message."
        elif result.structured_content is not None:
            text = json.dumps(result.structured_content, ensure_ascii=False)
        else:
            text = "\n".join(getattr(c, "text", "") for c in result.content)
        self.calls.append((name, args, bool(result.is_error)))
        return text, bool(result.is_error)

    async def get_json(self, name: str, args: dict) -> dict | None:
        """Call a tool from code (not from Claude) and return its structured result.

        Args:
            name: Tool name.
            args: Arguments.

        Returns:
            The structured result dict, or None if the tool returned an error.
        """
        text, is_error = await self.call(name, args)
        return None if is_error else json.loads(text)


def _first_leaf(group: BaseExceptionGroup) -> BaseException:
    """Return the first non-group exception inside a (possibly nested) ExceptionGroup.

    Args:
        group: The exception group.

    Returns:
        The innermost first exception.
    """
    first = group.exceptions[0]
    return _first_leaf(first) if isinstance(first, BaseExceptionGroup) else first
