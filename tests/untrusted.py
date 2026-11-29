"""Test helper: ticket text travels only in stdin or files, never argv, env, labels or payloads.

Tests plant a canary string as ticket text, run a command through the gateway fakes and call
``assert_no_ticket_text``. ``GatewayRecorder`` replaces ``gateway.run`` and keeps every call (its
argv, its stdin and the process environment as it was at the call), so nothing really runs.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest

from ticket_queue import gateway

CANARY = "TQCANARY☃-7f3a9c41"


@dataclass
class Call:
    argv: list[str]
    stdin: str | None
    env: dict[str, str]


@dataclass
class GatewayRecorder:
    calls: list[Call] = field(default_factory=list)
    stdout: str = "{}"
    returncode: int = 0

    def run(
        self,
        argv: Sequence[str],
        *,
        stdin: str | None = None,
        timeout: float | None = None,
        env: Mapping[str, str] | None = None,
        **_options: Any,
    ) -> subprocess.CompletedProcess[str]:
        # The environment recorded is the child's (what ``gateway`` built), else the process's.
        self.calls.append(Call(list(argv), stdin, dict(os.environ if env is None else env)))
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, "")


def record_gateway(monkeypatch: pytest.MonkeyPatch) -> GatewayRecorder:
    """Route ``gateway.run`` to a recorder for the test (no process is started).

    Only the ``gateway.run`` attribute is patched: code under test must call ``gateway.run(...)``,
    not ``from .gateway import run``, or its calls bypass the recorder.
    """
    recorder = GatewayRecorder()
    monkeypatch.setattr(gateway, "run", recorder.run)
    return recorder


def assert_no_ticket_text(
    text: str,
    recorder: GatewayRecorder,
    *,
    labels: Iterable[str] = (),
    payloads: Iterable[Any] = (),
    require_calls: bool = True,
) -> None:
    """Fail when ``text`` appears in a recorded argv or environment, a label or a payload.

    With ``require_calls`` (the default) it also fails when nothing was recorded, so a test whose
    code never reached the gateway cannot pass vacuously.
    """
    if require_calls:
        assert recorder.calls, "no gateway call was recorded; the check would pass vacuously"
    for n, call in enumerate(recorder.calls):
        for arg in call.argv:
            assert text not in arg, f"ticket text in argv of call {n}: {call.argv[:3]}"
        for name, value in call.env.items():
            assert text not in name and text not in value, f"ticket text in env {name!r}, call {n}"
    for label in labels:
        assert text not in label, "ticket text in a claim label"
    for payload in payloads:
        assert text not in json.dumps(payload, ensure_ascii=False), "ticket text in a payload"
