"""Default actor, actor_source and the human-only (--force) guard (issue #5)."""

from __future__ import annotations

import errno
import json
import os
import pty
import select
import signal
import sys
import time
from pathlib import Path

import pytest

from tests.helpers import clean_env, run_cli, validate_against
from ticket_queue import cli, identity
from ticket_queue.cli import Context, Outcome, main
from ticket_queue.exitcodes import TqError


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("alice", "alice"),
        ("a b/c", "a_b_c"),
        ("x" * 100, "x" * 64),
        ("", "unknown"),
        ("é", "_"),
        ("ok.name@host-1_x", "ok.name@host-1_x"),
    ],
)
def test_me_name_normalization(raw: str, expected: str) -> None:
    assert identity.normalize_me_name(raw) == expected


def test_default_actor_is_human_on_a_tty_else_auto() -> None:
    assert identity.default_actor(stdin_is_tty=True, me_name="alice") == "human:alice"
    assert identity.default_actor(stdin_is_tty=False, me_name="alice") == "auto:unknown"


def test_actor_flag_wins_and_marks_source_flag() -> None:
    assert identity.resolve_actor("auto:bot", stdin_is_tty=True, me_name="a") == (
        "auto:bot",
        "flag",
    )
    assert identity.resolve_actor(None, stdin_is_tty=False, me_name="a") == (
        "auto:unknown",
        "default",
    )


def test_actor_in_context_defaults_to_auto_when_stdin_is_not_a_tty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Context] = []
    monkeypatch.setitem(cli.HANDLERS, "list", lambda ctx: (seen.append(ctx), Outcome())[1])
    monkeypatch.setattr(identity, "stdin_is_tty", lambda: False)
    assert main(["list"]) == 0
    assert (seen[0].actor, seen[0].actor_source) == ("auto:unknown", "default")
    monkeypatch.setattr(identity, "stdin_is_tty", lambda: True)
    assert main(["list"]) == 0
    assert seen[1].actor.startswith("human:") and seen[1].actor_source == "default"


# --- guard, with injected terminal probes --------------------------------------------------------


def test_guard_passes_with_tty_and_human_actor() -> None:
    identity.require_human("human:a", can_open_tty=lambda: True, stderr_is_tty=lambda: True)


@pytest.mark.parametrize(
    ("actor", "tty", "stderr_tty"),
    [
        ("human:a", False, True),
        ("human:a", True, False),
        ("human:a", False, False),
        ("auto:unknown", True, True),
        ("auto:x", True, True),
    ],
)
def test_guard_refuses_without_a_terminal_or_a_human_actor(
    actor: str, tty: bool, stderr_tty: bool
) -> None:
    with pytest.raises(TqError) as exc:
        identity.require_human(actor, can_open_tty=lambda: tty, stderr_is_tty=lambda: stderr_tty)
    assert (exc.value.code, exc.value.reason, exc.value.exit_code) == (
        "invalid_argument",
        "human_only",
        2,
    )


def test_open_tty_failure_means_no_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*a: object, **k: object) -> int:
        raise OSError(errno.ENXIO, "no tty")

    monkeypatch.setattr(os, "open", fail)
    assert identity.can_open_tty() is False


def test_force_guard_runs_before_the_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[int] = []
    monkeypatch.setitem(cli.HANDLERS, "release", lambda ctx: (called.append(1), Outcome())[1])
    monkeypatch.setattr(identity, "can_open_tty", lambda: False)
    monkeypatch.setattr(identity, "stderr_is_tty", lambda: True)
    assert main(["release", "ABC-1", "--force"]) == 2
    assert called == []


def test_release_without_force_does_not_check_the_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(cli.HANDLERS, "release", lambda ctx: Outcome())
    monkeypatch.setattr(identity, "can_open_tty", lambda: pytest.fail("probed"))
    assert main(["release", "ABC-1"]) == 0


# --- real processes ------------------------------------------------------------------------------


def test_force_without_a_terminal_exits_2_human_only(tmp_path: Path) -> None:
    proc = run_cli(["release", "ABC-1", "--force", "--json"], tmp_path)
    assert proc.returncode == 2
    body = json.loads(proc.stdout)
    validate_against("cli/error.json", body)
    assert (body["error"]["code"], body["error"]["reason"]) == ("invalid_argument", "human_only")


def test_force_with_a_pty_and_human_actor_reaches_the_command(tmp_path: Path) -> None:
    """Forks a child on a pty (its own session and controlling terminal)."""
    env = clean_env(tmp_path)
    pid, fd = pty.fork()
    if pid == 0:  # child: replace the process image; never returns
        os.execve(
            sys.executable,
            [sys.executable, "-m", "ticket_queue", "release", "ABC-1", "--force", "--json"],
            env,
        )
    output = b""
    status: int | None = None
    deadline = time.monotonic() + 60
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([fd], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                output += chunk
        while time.monotonic() < deadline:
            done, st = os.waitpid(pid, os.WNOHANG)
            if done:
                status = st
                break
            time.sleep(0.05)
    finally:
        if status is None:  # only the exact pid this test forked
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        os.close(fd)
    assert status is not None, output
    assert os.waitstatus_to_exitcode(status) == 0, output  # past the guard: nothing is claimed
    assert b'"unchanged": true' in output


def test_force_with_a_pty_and_auto_actor_is_refused(tmp_path: Path) -> None:
    env = clean_env(tmp_path)
    pid, fd = pty.fork()
    if pid == 0:
        os.execve(
            sys.executable,
            [
                sys.executable,
                "-m",
                "ticket_queue",
                "release",
                "ABC-1",
                "--force",
                "--actor",
                "auto:bot",
            ],
            env,
        )
    status: int | None = None
    deadline = time.monotonic() + 60
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([fd], [], [], 0.2)
            if ready:
                try:
                    if not os.read(fd, 4096):
                        break
                except OSError:
                    break
        while time.monotonic() < deadline:
            done, st = os.waitpid(pid, os.WNOHANG)
            if done:
                status = st
                break
            time.sleep(0.05)
    finally:
        if status is None:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        os.close(fd)
    assert status is not None
    assert os.waitstatus_to_exitcode(status) == 2
