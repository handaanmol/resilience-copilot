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
        self._client = Client(server)
        self._tools: dict[str, Any] = {}
        self.calls: list[tuple[str, dict, bool]] = []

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
        Claude sees `error_code` and `hint` and can recover.

        Args:
            name: Tool name.
            args: Tool arguments chosen by Claude.

        Returns:
            (text, is_error).
        """
        result = await self._client.call_tool(name, args)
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
