"""``validate --probe``: one real re-rank of a built-in sample, with no durable effect (#38).

The probe runs the configured slot on the sample document (three fake tickets of the board
``probe``):

- a custom ``rerank.command`` goes through ``rerank.runner.run_command`` (``sandbox_active`` and
  ``cost_usd`` are null);
- the bundled slot goes through ``rerank.bundled.run``, which creates and removes its own lock,
  run directory and claude-session session.

It never takes the re-rank lease, counts no start (``rerank_runs``), stores no result, writes no log
record and no outbox event, and reads nothing from the store (so hidden tickets cannot reach it).
The bundled run gets a private temporary state directory instead of the real one, so even its
transient ``tmp/<run_id>`` files never appear next to the store; the directory is removed in a
``finally`` (a SIGINT, SIGTERM or SIGHUP raises through it; a SIGKILL leaves it in the temporary
directory, which ``scratch.sweep`` removes later (D-32), and the session stays until it expires
and is stopped by the next re-rank's sweep (only when ``rerank.enabled`` is true) or by
``claude-session reconcile``).

The input is prepared as ``rerank.execute._prepare`` does (launch directory check, plugin hash,
effective marker for the bundled slot; no marker for a command), so a probe and a real run use the
same checks. Only fixed text and a sanitized, cut line of a failed command's stderr are reported.
"""

from __future__ import annotations

import secrets
import shutil
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import plugin_check, render, scratch
from .config import Config
from .rerank import bundled, runner
from .rerank.errors import DocumentError
from .rerank.runner import CommandFailure
from .scoring import SIGNALS

SAMPLE_BOARD = "probe"
STDERR_SHOWN = 200  # characters of a failed command's stderr shown (first line, sanitized)


@dataclass(frozen=True)
class Probe:
    ok: bool
    sandbox_active: bool | None
    duration_ms: int
    cost_usd: float | None
    reason: str | None
    message: str

    def data(self) -> dict[str, Any]:
        """The ``probe`` object of ``schemas/cli/validate.json``."""
        return {
            "probe_ok": self.ok,
            "sandbox_active": self.sandbox_active,
            "duration_ms": self.duration_ms,
            "cost_usd": self.cost_usd,
            "reason": self.reason,
        }


_SAMPLE = (
    ("PROBE-1", "Fix the login page redirect", "High", 3, "active", 12),
    ("PROBE-2", "Add a CSV export to the report", "Medium", 5, "future", 30),
    ("PROBE-3", "Update the contributor guide", "Low", 1, "none", 90),
)


def sample_input(run_id: str) -> dict[str, Any]:
    """The built-in sample: three fake tickets in deterministic order (no site, no real data)."""
    candidates = []
    for position, (key, title, priority, estimate, sprint, age) in enumerate(_SAMPLE, start=1):
        candidates.append(
            {
                "key": key,
                "position": position,
                "deterministic_score": float(4 - position),
                "signals": dict.fromkeys(SIGNALS, 0.5),
                "title": title,
                "description": f"Sample ticket {position} of the validate --probe self-test.",
                "type": "Task",
                "status": "To Do",
                "priority": priority,
                "estimate": estimate,
                "sprint": sprint,
                "epic": None,
                "parent": None,
                "labels": [],
                "due_date": None,
                "age_days": age,
            }
        )
    return {
        "schema_version": 1,
        "run_id": run_id,
        "board": SAMPLE_BOARD,
        "goals": "Rank the sample tickets; this is a self-test.",
        "prioritized_epics": [],
        "candidates": candidates,
    }


def _line(text: str, limit: int = 1024) -> str:
    return render.sanitize_line(text, max_chars=limit)


def _failed(reason: str, message: str, duration_ms: int = 0, stderr: str = "") -> Probe:
    first = next((ln for ln in stderr.splitlines() if ln.strip()), "")
    detail = f": {_line(first, STDERR_SHOWN)}" if first else ""
    return Probe(
        False,
        None,
        duration_ms,
        None,
        reason,
        _line(f"re-rank probe failed ({reason}): {message}{detail}"),
    )


def run_probe(cfg: Config, *, now: datetime | None = None) -> Probe:
    """Run the sample through the configured slot; never raises for a slot failure."""
    rr = cfg.rerank
    run_id = secrets.token_hex(16)
    doc = sample_input(run_id)
    when = now or datetime.now(UTC)
    scratch.sweep(when)  # stale scratch directories of killed probes and commands (never raises)
    began = time.monotonic()
    try:
        if rr.command is not None:
            result: runner.CommandResult = runner.run_command(rr, doc)
        else:
            result = _bundled(cfg, doc, when)
    except CommandFailure as err:
        return _failed(err.reason, str(err), err.duration_ms, err.stderr)
    except DocumentError as err:
        return _failed(err.reason, f"the re-rank output was rejected: {err}", _elapsed_ms(began))
    except plugin_check.LaunchFailed as err:
        return _failed("launch_failed", str(err), _elapsed_ms(began))
    sandbox = getattr(result, "sandbox_active", None)
    cost = getattr(result, "cost_usd", None)
    cost_text = "n/a" if cost is None else f"{cost:g}"
    state = "n/a" if sandbox is None else ("active" if sandbox else "inactive")
    message = (
        f"the sample was re-ranked in {result.duration_ms} ms (cost {cost_text}, sandbox {state})"
    )
    return Probe(True, sandbox, result.duration_ms, cost, None, message)


def _elapsed_ms(began: float) -> int:
    return int((time.monotonic() - began) * 1000)


def _bundled(cfg: Config, doc: dict[str, Any], now: datetime) -> runner.CommandResult:
    rr = cfg.rerank
    plugin_dir = plugin_check.check_launch_dir(rr)
    plugin_hash = plugin_check.plugin_dir_hash(plugin_dir)
    marker = plugin_check.effective_marker(rr)
    try:
        state = tempfile.mkdtemp(prefix="tq-probe-")  # mode 0700, private
    except OSError as err:
        raise CommandFailure("launch_failed", "the probe directory could not be made") from err
    try:
        with scratch.hold(state):
            return bundled.run(
                cfg, doc, state=Path(state), plugin_dir=plugin_dir, marker=marker, now=now,
                plugin_hash=plugin_hash,
            )  # fmt: skip
    finally:
        shutil.rmtree(state, ignore_errors=True)
