"""Claude Code PreToolUse hook: block edits to postmortems (historical records are append-only).

Reads the hook event JSON from stdin. If the tool would write a file under data/corpus/postmortems/, exits
with code 2 and a message on stderr; Claude Code blocks the call and shows the message to Claude, which can
then use the MCP `add_note` tool instead. Any other file: exit 0 (allow).
"""

from __future__ import annotations

import json
import sys


def main() -> int:
    """Decide whether to allow the tool call.

    Returns:
        0 to allow, 2 to block (message on stderr).
    """
    event = json.load(sys.stdin)
    path = str(event.get("tool_input", {}).get("file_path", ""))
    if "data/corpus/postmortems/" in path.replace("\\", "/"):
        print("Blocked: postmortems are historical records and must not be edited. "
              "Add a correction or follow-up with the resilience-copilot `add_note` tool instead.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
