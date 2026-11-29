"""The no-ticket-text helper catches each leak path and passes clean runs."""

from __future__ import annotations

import pytest

from tests.untrusted import CANARY, assert_no_ticket_text, record_gateway
from ticket_queue import gateway


def test_stdin_only_is_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = record_gateway(monkeypatch)
    gateway.run(["ticketctl", "get", "A-1"], stdin=f"description {CANARY}")
    assert len(rec.calls) == 1
    assert_no_ticket_text(CANARY, rec, labels=["k=v"], payloads=[{"key": "A-1"}])


def test_argv_leak_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = record_gateway(monkeypatch)
    gateway.run(["tool", "--title", f"x {CANARY} y"])
    with pytest.raises(AssertionError, match="argv"):
        assert_no_ticket_text(CANARY, rec)


def test_env_leak_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = record_gateway(monkeypatch)
    monkeypatch.setenv("TICKET_TITLE", CANARY)
    gateway.run(["tool"])
    with pytest.raises(AssertionError, match="env"):
        assert_no_ticket_text(CANARY, rec)


def test_label_and_payload_leaks_are_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = record_gateway(monkeypatch)
    with pytest.raises(AssertionError, match="label"):
        assert_no_ticket_text(CANARY, rec, labels=[f"title={CANARY}"], require_calls=False)
    with pytest.raises(AssertionError, match="payload"):
        assert_no_ticket_text(
            CANARY, rec, payloads=[{"nested": [{"t": CANARY}]}], require_calls=False
        )


def test_recorder_does_not_run_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = record_gateway(monkeypatch)
    rec.returncode, rec.stdout = 3, "out"
    result = gateway.run(["definitely-not-a-real-binary"])
    assert (result.returncode, result.stdout) == (3, "out")


def test_zero_recorded_calls_fail_unless_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = record_gateway(monkeypatch)
    with pytest.raises(AssertionError, match="no gateway call"):
        assert_no_ticket_text(CANARY, rec)
    assert_no_ticket_text(CANARY, rec, require_calls=False)
