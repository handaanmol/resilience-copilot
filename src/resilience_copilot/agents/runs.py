"""Run folders: an audit log of every question, plus checkpoints so a failed run can resume.

Each `rc ask` creates `.data/runs/<run_id>/` (RC_RUNS_DIR) containing:

    question.json        the question and when it was asked
    route.json           router output                     \\
    plan.json            orchestrator output                |  checkpoints: typed outputs of each stage,
    evidence.json        all retrievers' evidence           |  written as soon as the stage finishes.
    documents.json       documents given to the analyst     |  On resume, finished stages are loaded
    findings.json        analyst output                     |  instead of re-run (no repeated cost).
    draft_N.json / review_N.json  each writer/reviewer round /
    trace.json           audit log: every Claude call (tokens, cost, ms), every event, status, final answer

Why: a question takes ~30-40 s and several model calls. If a later stage fails (timeout, API error), you
resume from where it stopped instead of paying for the retrievers again; and every answer can be audited later
("which documents did it read, what did it cost, did the reviewer object?").

Used by: pipeline.py, cli.py (`rc ask --resume`, `rc runs`).
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, TypeVar

from pydantic import BaseModel, TypeAdapter

from ..config import REPO_ROOT
from .llm import Tracer

T = TypeVar("T")


def runs_dir() -> Path:
    """Folder that holds run folders: RC_RUNS_DIR or .data/runs in the repo.

    Returns:
        The path (created if missing).
    """
    raw = os.environ.get("RC_RUNS_DIR")
    path = Path(raw) if raw else REPO_ROOT / ".data" / "runs"
    path.mkdir(parents=True, exist_ok=True)
    return path


class Run:
    """One question's run folder: checkpoints in, audit log out."""

    def __init__(self, run_id: str | None = None, question: str | None = None):
        """Open an existing run (resume) or create a new one.

        Args:
            run_id: Existing run id to resume; None creates a new id like "20261206-214512-ab12cd".
            question: The question (required for a new run; read from question.json on resume).

        Raises:
            FileNotFoundError: If resuming a run id that doesn't exist.
            ValueError: If creating a run without a question.
        """
        if run_id:
            self.id = run_id
            self.dir = runs_dir() / run_id
            if not (self.dir / "question.json").exists():
                raise FileNotFoundError(f"No run '{run_id}' in {runs_dir()}. See `rc runs`.")
            self.question = json.loads((self.dir / "question.json").read_text())["question"]
            self.resumed = True
        else:
            if not question:
                raise ValueError("A new run needs a question.")
            self.id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
            self.dir = runs_dir() / self.id
            self.dir.mkdir(parents=True)
            self.question = question
            self._write("question.json", {"question": question,
                                          "asked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            self.resumed = False
        self.reused: list[str] = []

    def _write(self, name: str, data: Any) -> None:
        """Write one JSON file into the run folder.

        Args:
            name: File name.
            data: JSON-serialisable data.
        """
        (self.dir / name).write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str))

    async def stage(self, name: str, type_: Any, compute: Callable[[], Awaitable[T]]) -> T:
        """Return a stage's checkpoint if it exists; otherwise compute it and save the checkpoint.

        Args:
            name: Stage name, e.g. "plan" (file plan.json).
            type_: Type of the result for loading (a Pydantic model, or e.g. list[Evidence], list[dict]).
            compute: Zero-argument coroutine function that runs the stage.

        Returns:
            The loaded or freshly computed result.
        """
        path = self.dir / f"{name}.json"
        adapter = TypeAdapter(type_)
        if path.exists():
            self.reused.append(name)
            return adapter.validate_json(path.read_text())
        value = await compute()
        path.write_bytes(adapter.dump_json(value, indent=2))
        return value

    def finish(self, tracer: Tracer, status: str, result: Any = None, error: str | None = None) -> None:
        """Write the audit log (trace.json): calls, events, totals, status and the final answer.

        Args:
            tracer: Calls and events of this attempt.
            status: "ok", "partial", "failed" or "timeout".
            result: The pipeline Result (or None on failure).
            error: Error message, if any.
        """
        log = {
            "run_id": self.id, "question": self.question, "status": status, "error": error,
            "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "resumed": self.resumed, "stages_reused_from_checkpoints": self.reused,
            "totals": tracer.totals(), "events": tracer.events, "calls": [asdict(c) for c in tracer.calls],
        }
        if result is not None:
            log["result"] = {k: getattr(result, k) for k in
                             ("route", "answer", "cited_ids", "approved", "rounds", "documents", "warnings")}
        self._write("trace.json", log)


def list_runs(limit: int = 20) -> list[dict]:
    """Summaries of the most recent runs, newest first.

    Args:
        limit: Maximum number of runs.

    Returns:
        [{"run_id", "question", "status", "cost_usd"}, ...]; runs without trace.json show status "incomplete".
    """
    out = []
    for d in sorted(runs_dir().iterdir(), reverse=True)[:limit]:
        q = json.loads((d / "question.json").read_text())["question"] if (d / "question.json").exists() else "?"
        t = json.loads((d / "trace.json").read_text()) if (d / "trace.json").exists() else {}
        out.append({"run_id": d.name, "question": q, "status": t.get("status", "incomplete"),
                    "cost_usd": t.get("totals", {}).get("cost_usd")})
    return out
