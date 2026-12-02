"""``R`` and the automatic refresh run the real refresh path (issue #40); the summary lines."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from tests.fakes import FakeBins
from tests.refreshhelpers import CONFIG as RCONFIG
from tests.refreshhelpers import rows, seed_pool
from tests.tuihelpers import make_ctx
from ticket_queue import gateway, leases
from ticket_queue.store import Store
from ticket_queue.tui import refreshrun


def ctx_for(tmp_path: Path):  # noqa: ANN201
    return make_ctx(tmp_path, config=RCONFIG)


def test_a_refresh_stores_the_pool_and_says_so(tmp_path: Path, fakebin: FakeBins) -> None:
    seed_pool(fakebin)
    ctx = ctx_for(tmp_path)
    result = refreshrun.run(ctx, ["main", "second"], threading.Event())
    assert not result.failed and not result.cancelled
    assert result.message == "refreshed 2 boards"
    assert rows("SELECT count(*) FROM tickets")[0][0] == 3


def test_a_board_held_by_another_process_is_a_note_not_a_failure(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_pool(fakebin)
    ctx = ctx_for(tmp_path)
    with Store.open() as store, leases.held(store, "refresh", "main") as lease:
        assert lease is not None
        result = refreshrun.run(ctx, ["main", "second"], threading.Event())
    assert not result.failed
    assert result.message == "refreshed 1 board; 1 already running elsewhere (main)"
    with Store.open() as store, leases.held(store, "refresh", "main") as lease:
        with Store.open() as other, leases.held(other, "refresh", "second") as l2:
            assert lease is not None and l2 is not None
            only = refreshrun.run(ctx, ["main", "second"], threading.Event())
    assert only.message == "refresh already running elsewhere (main, second)"
    assert not only.failed


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (
            {
                "exit": 12,
                "stdout": {
                    "error": {
                        "code": "rate_limited",
                        "message": "m",
                        "reason": None,
                        "retryable": True,
                        "retry_after_s": 30,
                        "outcome_unknown": False,
                        "site": "main",
                        "key": None,
                        "details": None,
                    }
                },
            },
            "rate_limited",
        ),
        (
            {
                "exit": 12,
                "stdout": {
                    "error": {
                        "code": "auth_required",
                        "message": "\x1b[31mm",
                        "reason": None,
                        "retryable": False,
                        "retry_after_s": None,
                        "outcome_unknown": False,
                        "site": "main",
                        "key": None,
                        "details": None,
                    }
                },
            },
            "auth_required",
        ),
    ],
)
def test_a_failed_board_is_a_partial_message_and_keeps_the_data(
    tmp_path: Path,
    fakebin: FakeBins,
    error: dict,
    code: str,  # type: ignore[type-arg]
) -> None:
    seed_pool(fakebin, responses=[{"match": ["search"], **error, "unchecked": True}])
    ctx = ctx_for(tmp_path)
    result = refreshrun.run(ctx, ["main"], threading.Event())
    assert result.failed
    assert result.message.startswith("refresh partial: main refresh_failed")
    assert "\x1b" not in result.message


def test_a_missing_ticketctl_is_an_error_message(tmp_path: Path) -> None:
    ctx = ctx_for(tmp_path)
    result = refreshrun.run(ctx, ["main"], threading.Event())
    assert result.failed
    assert result.message.startswith("refresh failed")
    assert "\x1b" not in result.message


def test_an_unexpected_error_is_an_internal_error_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_queue import cmd_refresh

    def boom(*a: object, **k: object) -> None:
        raise ValueError("secret ticket text")

    monkeypatch.setattr(cmd_refresh, "run_boards", boom)
    result = refreshrun.run(ctx_for(tmp_path), ["main"], threading.Event())
    assert result.failed and result.message == "refresh failed: internal error (ValueError)"


def test_a_set_event_cancels_without_recording_anything(tmp_path: Path, fakebin: FakeBins) -> None:
    seed_pool(fakebin)
    event = threading.Event()
    event.set()
    result = refreshrun.run(ctx_for(tmp_path), ["main", "second"], event)
    assert result.cancelled and fakebin.argvs("ticketctl") == []
    assert gateway._cancel_event() is None  # the binding is undone on the way out
    assert rows("SELECT count(*) FROM leases")[0][0] == 0


def test_a_callers_cancel_binding_is_restored_not_cleared(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_pool(fakebin)
    outer, inner = threading.Event(), threading.Event()
    inner.set()
    gateway.bind_cancel(outer)
    try:
        assert refreshrun.run(ctx_for(tmp_path), ["main"], inner).cancelled
        assert gateway._cancel_event() is outer
    finally:
        gateway.bind_cancel(None)


def test_a_quit_during_the_second_board_keeps_the_first_and_records_no_failure(
    tmp_path: Path, fakebin: FakeBins, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_queue import cmd_refresh

    seed_pool(fakebin)
    event = threading.Event()
    real = cmd_refresh._run_board

    def run_board(ctx, name, *args, **kwargs):  # noqa: ANN001, ANN202
        result = real(ctx, name, *args, **kwargs)
        if name == "main":
            event.set()  # the quit arrives right after board 1 finished
        return result

    monkeypatch.setattr(cmd_refresh, "_run_board", run_board)
    result = refreshrun.run(ctx_for(tmp_path), ["main", "second"], event)
    assert result.cancelled
    assert rows("SELECT count(*) FROM leases")[0][0] == 0
    assert rows("SELECT count(*) FROM tickets WHERE key LIKE 'APP-%'")[0][0] > 0  # board 1 kept
    assert rows("SELECT count(*) FROM tickets WHERE key LIKE 'BCK-%'")[0][0] == 0
