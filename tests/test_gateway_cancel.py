"""A thread can bind a cancel event to the gateway (issue #40): the browse UI's refresh workers.

A bound event makes every call of that thread refuse to start and stops one that is running (its
process group is killed) by raising ``gateway.Cancelled``, a ``BaseException``, so that no
``except Exception`` of the refresh path turns a quit into a recorded board failure.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

from ticket_queue import gateway

PY = sys.executable


def py(code: str) -> list[str]:
    return [PY, "-I", "-c", code]


def test_a_set_event_refuses_to_start_a_child(process_launches: object) -> None:
    event = threading.Event()
    event.set()
    gateway.bind_cancel(event)
    try:
        with pytest.raises(gateway.Cancelled):
            gateway.run(py("pass"))
    finally:
        gateway.bind_cancel(None)
    assert process_launches.items == []  # type: ignore[attr-defined]


def test_an_event_set_while_a_child_runs_kills_it_and_raises() -> None:
    event = threading.Event()
    outcome: list[BaseException | None] = []
    started = threading.Event()

    def work() -> None:
        gateway.bind_cancel(event)
        try:
            started.set()
            gateway.run(py("import time; time.sleep(60)"), timeout=120)
            outcome.append(None)
        except BaseException as exc:  # noqa: BLE001 - the test inspects what ended the call
            outcome.append(exc)
        finally:
            gateway.bind_cancel(None)

    thread = threading.Thread(target=work)
    thread.start()
    assert started.wait(10)
    event.set()
    thread.join(20)
    assert not thread.is_alive()
    assert len(outcome) == 1 and isinstance(outcome[0], gateway.Cancelled)


def test_the_binding_is_per_thread() -> None:
    event = threading.Event()
    event.set()
    gateway.bind_cancel(event)
    seen: list[str] = []

    def other() -> None:
        seen.append(gateway.run(py("print('ran')")).stdout.strip())

    try:
        thread = threading.Thread(target=other)
        thread.start()
        thread.join(20)
    finally:
        gateway.bind_cancel(None)
    assert seen == ["ran"]


def test_unbound_calls_are_unchanged() -> None:
    assert gateway.run(py("print('x')")).stdout == "x\n"


def test_bind_cancel_returns_the_previous_binding() -> None:
    first, second = threading.Event(), threading.Event()
    assert gateway.bind_cancel(first) is None
    try:
        assert gateway.bind_cancel(second) is first
        assert gateway.bind_cancel(first) is second
    finally:
        gateway.bind_cancel(None)


def test_an_event_set_after_the_pipes_closed_still_kills_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    marker = os.path.join(str(tmp_path), "pid")
    code = (
        "import os, time\n"
        "os.close(1); os.close(2)\n"
        f"open({marker!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(300)\n"
    )
    event = threading.Event()
    in_wait = threading.Event()
    real_spawn = gateway._spawn

    def spawn(*args: object, **kwargs: object):  # noqa: ANN202
        proc = real_spawn(*args, **kwargs)  # type: ignore[arg-type]
        real_wait = proc.wait

        def wait(timeout: float | None = None) -> int:
            in_wait.set()  # the pipes are closed: the gateway waits for the leader now
            return real_wait(timeout=timeout)

        proc.wait = wait  # type: ignore[method-assign]
        return proc

    monkeypatch.setattr(gateway, "_spawn", spawn)
    outcome: list[BaseException | None] = []

    def work() -> None:
        gateway.bind_cancel(event)
        try:
            gateway.run(py(code), timeout=250)
            outcome.append(None)
        except BaseException as exc:  # noqa: BLE001 - the test inspects what ended the call
            outcome.append(exc)
        finally:
            gateway.bind_cancel(None)

    thread = threading.Thread(target=work)
    thread.start()
    try:
        assert in_wait.wait(20)
        event.set()
        thread.join(20)
        assert not thread.is_alive()
        assert len(outcome) == 1 and isinstance(outcome[0], gateway.Cancelled)
        pid = int(open(marker).read())
        with pytest.raises(ProcessLookupError):  # the gateway killed it, it is gone
            os.kill(pid, 0)
    finally:
        event.set()
        thread.join(20)
