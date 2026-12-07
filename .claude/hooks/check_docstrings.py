"""Claude Code PostToolUse hook: enforce the documentation rule on every Python file Claude edits.

Reads the hook event JSON from stdin. For an edited .py file, parses it and lists any module, class or function
without a docstring. If something is missing, exits 2 with the list on stderr, which Claude Code feeds back to
Claude so it fixes the docstrings right away (same rule as tests/test_docstrings.py, but instant and per file).
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path


def missing_docstrings(path: Path) -> list[str]:
    """List undocumented definitions in one Python file.

    Args:
        path: The edited file.

    Returns:
        Entries like "line 12: my_func"; "module" if the module docstring is missing.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = [] if ast.get_docstring(tree) else ["module"]
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and not ast.get_docstring(node):
            out.append(f"line {node.lineno}: {node.name}")
    return out


def main() -> int:
    """Check the edited file, if it is Python.

    Returns:
        0 if fine or not Python, 2 with feedback on stderr if docstrings are missing.
    """
    event = json.load(sys.stdin)
    path = Path(str(event.get("tool_input", {}).get("file_path", "")))
    if path.suffix != ".py" or not path.exists():
        return 0
    try:
        missing = missing_docstrings(path)
    except SyntaxError as e:
        print(f"{path.name} does not parse: {e}", file=sys.stderr)
        return 2
    if missing:
        print(f"Documentation rule (CLAUDE.md): add docstrings in {path.name}: " + "; ".join(missing), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
