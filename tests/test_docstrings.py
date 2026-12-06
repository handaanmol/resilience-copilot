"""Documentation rule, enforced: every module, class, function and method has a docstring.

Fails with the exact list of what is missing (file:line name), so the rule in CLAUDE.md can't drift.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = sorted((ROOT / "src").rglob("*.py")) + sorted((ROOT / "tests").glob("*.py"))


def _missing(path: Path) -> list[str]:
    """List undocumented definitions in one file.

    Args:
        path: Python source file.

    Returns:
        Entries like "src/x.py:12 my_func"; "<module>" if the module docstring is missing.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    rel = path.relative_to(ROOT)
    out = [] if ast.get_docstring(tree) else [f"{rel}:1 <module>"]
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and not ast.get_docstring(node):
            out.append(f"{rel}:{node.lineno} {node.name}")
    return out


def test_every_definition_has_a_docstring():
    """Every module, class, function and method in src/ and tests/ is documented."""
    missing = [m for f in FILES for m in _missing(f)]
    assert not missing, "Missing docstrings:\n" + "\n".join(missing)
