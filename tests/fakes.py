"""Per-test copies of the fake sibling binaries and the scenarios they play.

``FakeBins`` copies ``tests/fakebin/*`` into a private directory (state files live next to the
scripts, so one test never sees another's), rewrites the shebang to the running interpreter and
puts the directory first on ``PATH`` through the ``fakebin`` fixture. Scenarios are validated
against the pinned sibling schemas when they are written, so a fake that drifts from the real
program fails the suite instead of passing tests the real thing would fail.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import shlex
import sys
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from . import pinned

SOURCE = Path(__file__).parent / "fakebin"
TOOLS = ("ticketctl", "claude-session")


def floor_absent_flags() -> tuple[str, ...]:
    """The flags newer than the claude-session 0.37.0 floor, as the fake declares them.

    The fakes model claude-session 0.45.4; the 0.37.0 floor of ``docs/design.md`` is verified only
    by the live checks. ``--implicit-done`` is absent in 0.37.0, ``--tools`` came with 0.45 and
    ``forget --purge`` (with retention) with 0.42 (``num_turns`` in the outcome, 0.39, is a field,
    not a flag). Handler tests call ``assert_no_floor_absent_flags`` on the invocation log.
    """
    path = str(SOURCE / "claude-session")
    loader = importlib.machinery.SourceFileLoader("fake_claude_session_flags", path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return tuple(module.FLOOR_ABSENT_FLAGS)


def assert_no_floor_absent_flags(log: Iterable[Mapping[str, Any] | list[str]]) -> None:
    """Fail when a claude-session call in ``log`` passed a flag the 0.37.0 floor lacks.

    ``log`` is ``FakeBins.invocations()`` (rows with ``tool`` and ``argv``) or a list of argvs.
    Rows of another tool are ignored; a bare argv list is taken as a claude-session call.
    """
    absent = floor_absent_flags()
    for row in log:
        if isinstance(row, Mapping):
            if row.get("tool") != "claude-session":
                continue
            argv = list(row["argv"])
        else:
            argv = list(row)
        for token in argv:
            flag = token.split("=", 1)[0]
            assert flag not in absent, (
                f"{flag} is newer than the claude-session 0.37.0 floor: {argv}"
            )


class FakeBins:
    def __init__(self, directory: Path) -> None:
        self.path = directory
        directory.mkdir(parents=True, exist_ok=True)
        for tool in TOOLS:
            lines = (SOURCE / tool).read_text(encoding="utf-8").split("\n")
            assert lines[0].startswith("#!")
            shebang = f"#!{sys.executable}"
            target = directory / tool
            if len(shebang) <= 120:  # the kernel cuts a shebang line at 127 bytes
                target.write_text("\n".join([shebang, *lines[1:]]), encoding="utf-8")
            else:  # a long interpreter path: a tiny sh wrapper runs the script from a sibling file
                script = directory / f"{tool}.py"
                script.write_text("\n".join(lines), encoding="utf-8")
                target.write_text(
                    "#!/bin/sh\n# TICKET_QUEUE_FAKE_BINARY wrapper\n"
                    f'exec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n',
                    encoding="utf-8",
                )
            target.chmod(0o755)

    # --- scenarios ---

    def scenario(self, tool: str, **scenario: Any) -> None:
        """Write ``fake-<tool>.json``; every canned object is checked against the pins."""
        for ticket in scenario.get("tickets", []):
            pinned.validate(ticket, "ticketctl/defs.json#/$defs/ticket")
        for rule in scenario.get("responses", []):
            self._check_rule(tool, rule)
        (self.path / f"fake-{tool}.json").write_text(json.dumps(scenario), encoding="utf-8")

    def _check_rule(self, tool: str, rule: dict[str, Any]) -> None:
        out = rule.get("stdout")
        if not isinstance(out, dict) or rule.get("unchecked"):
            return
        schema = rule.get("schema")
        if schema is None:
            if "error" not in out:
                raise AssertionError(f"canned stdout of {tool} needs a pinned schema: {rule}")
            schema = f"{tool}/cli/error.json"
        pinned.validate(out, schema)
        if "error" in out and rule.get("exit", 0) == 0:
            raise AssertionError("an error envelope with exit 0")

    # --- readiness ---

    def wait_ready(self, tool: str, count: int = 1, timeout: float = 60.0) -> list[int]:
        """Pids of the fake's runs that have installed their signal handlers (deterministic).

        A fake appends its pid to ``ready-<tool>`` once its handlers are in place, so a test
        signals only after this returns, never after a guessed sleep.
        """
        marker = self.path / f"ready-{tool}"
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if marker.exists():
                pids = [int(x) for x in marker.read_text().split()]
                if len(pids) >= count:
                    return pids
            time.sleep(0.01)
        raise AssertionError(f"the fake {tool} never signalled readiness")

    def wait_gated(self, tool: str, count: int = 1, timeout: float = 30.0) -> list[int]:
        """Pids of the fake's calls now blocked on a ``"gate": true`` response (deterministic).

        The race tests start N processes, wait until all N sit inside the gated call, then
        ``open_gate``: the overlap is guaranteed by the gate, not by a sleep that load can outlast.
        """
        marker = self.path / f"gated-{tool}"
        end = time.monotonic() + timeout
        seen = 0
        while time.monotonic() < end:
            if marker.exists():
                pids = [int(x) for x in marker.read_text().split()]
                seen = len(pids)
                if seen >= count:
                    return pids
            time.sleep(0.01)
        raise AssertionError(f"only {seen} of {count} calls of the fake {tool} reached the gate")

    def open_gate(self, tool: str) -> None:
        """Release every call blocked (now or later) on the gate of ``tool``."""
        (self.path / f"gate-open-{tool}").write_text("open\n", encoding="utf-8")

    # --- the invocation log ---

    def invocations(self, tool: str | None = None) -> list[dict[str, Any]]:
        log = self.path / "invocations.jsonl"
        if not log.exists():
            return []
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        return [r for r in rows if tool is None or r["tool"] == tool]

    def argvs(self, tool: str | None = None) -> list[list[str]]:
        return [r["argv"] for r in self.invocations(tool)]


def ticket(key: str, **over: Any) -> dict[str, Any]:
    """A valid ticket object (pinned ``ticket`` schema) with the fields ticket-queue reads."""
    base: dict[str, Any] = {
        "key": key,
        "site": "main",
        "title": f"Ticket {key}",
        "type": {"name": "Task", "subtask": False},
        "status": {"name": "To Do", "category": "new"},
        "assignee": None,
        "reporter": {"account_id": "acct-rep", "display_name": "Rita"},
        "priority": {"name": "Medium", "rank": 3},
        "estimate": 3,
        "labels": ["backend"],
        "sprints": [],
        "parent": None,
        "epic": None,
        "blocked": {"value": False, "by": []},
        "due_date": None,
        "created": "2026-11-01T10:00:00Z",
        "updated": "2026-11-02T10:00:00Z",
        "url": f"https://example.invalid/browse/{key}",
        "incomplete": [],
    }
    base.update(over)
    return base
