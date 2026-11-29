"""Per-test copies of the fake sibling binaries and the scenarios they play.

``FakeBins`` copies ``tests/fakebin/*`` into a private directory (state files live next to the
scripts, so one test never sees another's), rewrites the shebang to the running interpreter and
puts the directory first on ``PATH`` through the ``fakebin`` fixture. Scenarios are validated
against the pinned sibling schemas when they are written, so a fake that drifts from the real
program fails the suite instead of passing tests the real thing would fail.
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Any

from . import pinned

SOURCE = Path(__file__).parent / "fakebin"
TOOLS = ("ticketctl", "claude-session")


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
