"""The only process boundary of ticket-queue: every child process starts here.

ticketctl, claude-session, hooks, a custom re-rank command, ``crontab`` and the browser opener all
run through ``run`` (design guide §14), so tests substitute fakes in one place (fake binaries live
in ``tests/fakebin/``; tests may also replace ``run`` itself). The rules, in one place:

- argv is a list of strings and never goes through a shell; ticket text never travels in argv or
  the environment (stdin or files only), see ``docs/interface.md`` (Trust boundary).
- The child gets an explicit environment: ``run`` never inherits ``os.environ``. ``base_env``,
  ``ticketctl_env`` and ``claude_session_env`` build the allowlisted ones.
- The child leads its own session and process group. A deadline, an output cap, an exception
  (``KeyboardInterrupt`` included) or a pipe held open by an orphan kills the whole group, never
  a process found by name. The group is killed before the leader is reaped, so a pid cannot have
  been reused.
- Wall-clock deadline (300 s by default) and an output cap (64 MiB across both streams, enforced
  while reading, so a flood never fills memory).
- Output is decoded as UTF-8 with ``surrogateescape``, never by the locale.

``run`` raises ``GatewayError`` subclasses for process-level failures. ``ticketctl`` and
``claude_session`` map them once to the interface's error codes (``to_tq_error``): not found is
``tool_missing`` (exit 12) naming the install command, a kill is ``lower_failed`` with reason
``deadline`` and a flood is ``lower_failed`` with reason ``output_too_large``.
"""

from __future__ import annotations

import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .exitcodes import TqError

DEFAULT_TIMEOUT = 300.0  # seconds of wall-clock time for any child (interface: Refresh, step 1)
MAX_OUTPUT = 64 * 1024 * 1024  # bytes read from both streams together
TERM_GRACE = 2.0  # seconds between SIGTERM and SIGKILL when a deadline expires
DRAIN_GRACE = 1.0  # seconds a pipe may stay open after its leader exited, before the group dies
_POLL = 0.1  # longest select wait, so leader exit and the deadline are noticed

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_XDG_NAMES = (
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
)

INSTALL_HINTS: dict[str, str] = {
    "ticketctl": "uv tool install git+https://github.com/agent-workflow-kit/ticketctl",
    "claude-session": (
        "uv tool install --link-mode=copy git+https://github.com/agent-workflow-kit/claude-session"
    ),
}


# --- failures ------------------------------------------------------------------------------


class GatewayError(Exception):
    """A child could not run to completion. ``stdout`` and ``stderr`` hold what was read."""

    def __init__(
        self, message: str, *, argv0: str, stdout: str = "", stderr: str = "", timeout: float = 0.0
    ) -> None:
        super().__init__(message)
        self.argv0 = argv0
        self.stdout = stdout
        self.stderr = stderr
        self.timeout = timeout


class ToolNotFound(GatewayError):
    """The program is not on the child's ``PATH`` (or the path does not exist)."""


class SpawnFailed(GatewayError):
    """The program exists but could not be started (permissions, a bad interpreter, ...)."""


class DeadlineExceeded(GatewayError):
    """The wall-clock deadline expired and the process group was killed."""


class OutputTooLarge(GatewayError):
    """The child printed more than the output cap and its process group was killed."""


def to_tq_error(exc: GatewayError, tool: str) -> TqError:
    """Map a process-level failure to the interface's error code (the one place it happens).

    Messages carry only the tool name, never child output (it is untrusted).
    """
    if isinstance(exc, ToolNotFound):
        hint = INSTALL_HINTS.get(tool, "")
        text = f"{tool} was not found on PATH"
        if hint:
            text += f"; install it with: {hint}"
        return TqError("tool_missing", text, details={"tool": tool, "install": hint or None})
    if isinstance(exc, DeadlineExceeded):
        return TqError(
            "lower_failed",
            f"{tool} did not finish within {exc.timeout:g} seconds and was killed",
            reason="deadline",
            details={"tool": tool, "timeout_s": exc.timeout},
        )
    if isinstance(exc, OutputTooLarge):
        return TqError(
            "lower_failed",
            f"{tool} printed more than {MAX_OUTPUT} bytes and was killed",
            reason="output_too_large",
            details={"tool": tool, "limit_bytes": MAX_OUTPUT},
        )
    return TqError("lower_failed", f"{tool} could not be started", details={"tool": tool})


# --- environments --------------------------------------------------------------------------


def _check_names(names: Sequence[str]) -> list[str]:
    if isinstance(names, str | bytes):
        raise TypeError("pass_env must be a list of names, not a single string")
    for name in names:
        if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
            raise ValueError(f"invalid environment variable name: {name!r}")
    return list(names)


def base_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """``PATH``, ``HOME``, the XDG variables (when set) and ``LC_ALL=C``, nothing else."""
    source = os.environ if environ is None else environ
    env: dict[str, str] = {}
    for name in ("PATH", "HOME", *_XDG_NAMES):
        if name in source:
            env[name] = source[name]
    env["LC_ALL"] = "C"
    return env


def ticketctl_env(
    pass_env: Sequence[str] = (), environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """The ticketctl child: the base, every ``TICKETCTL_*`` variable and ``ticketctl.pass_env``."""
    source = os.environ if environ is None else environ
    env = base_env(source)
    for name, value in source.items():
        if name.startswith("TICKETCTL_"):
            env[name] = value
    for name in _check_names(pass_env):
        if name in source and name != "LC_ALL":
            env[name] = source[name]
    return env


def claude_session_env(
    pass_env: Sequence[str] = (), environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """A claude-session child: the base and ``claude_session.pass_env``; never ticketctl's names."""
    source = os.environ if environ is None else environ
    env = base_env(source)
    for name in _check_names(pass_env):
        if name in source and name != "LC_ALL":
            env[name] = source[name]
    return env


def _check_env(env: Mapping[str, str]) -> dict[str, str]:
    checked: dict[str, str] = {}
    for name, value in env.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise ValueError("environment names and values must be strings")
        if not name or "=" in name or "\0" in name or "\0" in value:
            raise ValueError(f"invalid environment entry: {name!r}")
        checked[name] = value
    return checked


def _check_argv(argv: Sequence[str]) -> list[str]:
    if isinstance(argv, str | bytes) or not argv:
        raise ValueError("argv must be a non-empty list of strings (no shell)")
    checked = list(argv)
    for arg in checked:
        if not isinstance(arg, str) or "\0" in arg:
            raise ValueError("argv items must be strings without NUL")
    if not checked[0]:
        raise ValueError("argv[0] is empty")
    return checked


# --- cancelling (the browse UI's worker threads) -------------------------------------------


class Cancelled(BaseException):
    """A call was stopped because the event bound to its thread was set.

    A ``BaseException`` on purpose: the refresh path turns every ``Exception`` into a recorded
    board failure, and a quit must record nothing (the lease is released by its ``finally``).
    """


_cancel_local = threading.local()


def bind_cancel(event: threading.Event | None) -> threading.Event | None:
    """From now on every call of the *calling thread* stops when ``event`` is set (None: unbind).

    Returns the binding it replaced, so a caller can restore it.
    """
    previous = getattr(_cancel_local, "event", None)
    _cancel_local.event = event
    return previous


def _cancel_event() -> threading.Event | None:
    return getattr(_cancel_local, "event", None)


# --- the process runner --------------------------------------------------------------------

_live: dict[int, subprocess.Popen[bytes]] = {}
# Reentrant: ``stop_tracked`` runs from a signal handler on the thread that may hold the lock.
_live_lock = threading.RLock()


def _spawn(
    argv: list[str], env: dict[str, str], cwd: str | None, with_stdin: bool
) -> subprocess.Popen[bytes]:
    """Start the child. The one ``Popen`` call of ticket-queue (tests patch ``Popen`` itself)."""
    return subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if with_stdin else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=cwd,
        shell=False,
        close_fds=True,
        start_new_session=True,
        bufsize=0,
    )


def _resolves(name: str, env: Mapping[str, str], cwd: str | None) -> bool:
    """Whether ``name`` names an existing file, the way the child's own ``PATH`` would find it."""
    if "/" in name:
        path = name if os.path.isabs(name) or cwd is None else os.path.join(cwd, name)
        return os.path.isfile(path)
    return shutil.which(name, path=env.get("PATH", "")) is not None


def _leader_exited(proc: subprocess.Popen[bytes]) -> bool:
    """Whether the leader has exited, without reaping it where ``waitid`` allows."""
    if proc.returncode is not None:
        return True
    if hasattr(os, "waitid"):
        try:
            done = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            # Already reaped elsewhere (``SIGCHLD`` ignored): the leader is gone; ``wait`` then
            # reports status 0 and a later group kill is a best effort on a group that may be empty.
            return True
        return done is not None
    return proc.poll() is not None


def _killpg(proc: subprocess.Popen[bytes], sig: int) -> None:
    # Callers decide whether the group is still ours (``stop_tracked`` skips reaped leaders). A
    # leader reaped by ``poll`` (no ``waitid``) may still have group members holding a pipe, and
    # the group id cannot be reused while any member lives.
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _kill_group(proc: subprocess.Popen[bytes], term_grace: float) -> None:
    """SIGTERM (when ``term_grace`` > 0), then SIGKILL, the child's process group; then reap."""
    if term_grace > 0:
        _killpg(proc, signal.SIGTERM)
        end = time.monotonic() + term_grace
        while time.monotonic() < end and not _leader_exited(proc):
            time.sleep(0.02)
    _killpg(proc, signal.SIGKILL)
    proc.wait()


def stop_tracked(term_grace: float = 0.0) -> int:
    """Kill the process group of every child still running (for a SIGINT or SIGTERM handler).

    Only children this module started and has not reaped are touched. The running ``run`` call
    reaps them. Returns how many groups were signalled. Safe to call from a signal handler: the
    lock is reentrant, so a handler interrupting ``run`` while it holds the lock cannot deadlock.
    """
    with _live_lock:
        procs = [p for p in _live.values() if p.returncode is None]
    for proc in procs:
        if term_grace > 0:
            _killpg(proc, signal.SIGTERM)
    if term_grace > 0 and procs:
        time.sleep(term_grace)
    for proc in procs:
        _killpg(proc, signal.SIGKILL)
    return len(procs)


def _decode(data: bytes | bytearray) -> str:
    return bytes(data).decode("utf-8", errors="surrogateescape")


def run(
    argv: Sequence[str],
    *,
    stdin: str | None = None,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    max_output: int | None = None,
    term_grace: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``argv`` (no shell) in its own process group and return its decoded output.

    ``env`` is the child's whole environment; ``None`` means ``base_env()``, never the full
    ``os.environ``. ``stdin`` is encoded as UTF-8 with ``surrogateescape`` (a string that cannot
    be encoded is a ``ValueError`` before anything starts); ``None`` gives the child ``/dev/null``.
    A pipe still open ``DRAIN_GRACE`` seconds after the leader exited belongs to an orphan: the
    group is killed and the output read so far is returned, so a hook must redirect the output of
    anything it leaves running.

    Raises ``ToolNotFound``, ``SpawnFailed``, ``DeadlineExceeded`` or ``OutputTooLarge``.
    """
    args = _check_argv(argv)
    cancel = _cancel_event()
    if cancel is not None and cancel.is_set():
        raise Cancelled
    child_env = _check_env(base_env() if env is None else env)
    timeout = DEFAULT_TIMEOUT if timeout is None else timeout
    max_output = MAX_OUTPUT if max_output is None else max_output
    term_grace = TERM_GRACE if term_grace is None else term_grace
    if timeout <= 0 or max_output <= 0:
        raise ValueError("a positive timeout and output cap are required")
    payload = None if stdin is None else stdin.encode("utf-8", errors="surrogateescape")
    if cwd is not None and not os.path.isdir(cwd):
        raise SpawnFailed(f"{args[0]}: working directory {cwd!r} is not a directory", argv0=args[0])
    try:
        proc = _spawn(args, child_env, cwd, payload is not None)
    except (FileNotFoundError, NotADirectoryError) as exc:
        if _resolves(args[0], child_env, cwd):  # it exists: a bad shebang interpreter, say
            raise SpawnFailed(f"{args[0]}: {exc.strerror}", argv0=args[0]) from exc
        raise ToolNotFound(f"{args[0]}: {exc.strerror}", argv0=args[0]) from exc
    except OSError as exc:
        raise SpawnFailed(f"{args[0]}: {exc.strerror}", argv0=args[0]) from exc
    with _live_lock:
        _live[proc.pid] = proc
    out = bytearray()
    err = bytearray()
    try:
        outcome = _communicate(proc, payload, timeout, max_output, out, err, cancel=cancel)
        if outcome == "cancelled":
            _kill_group(proc, 0.0)
            raise Cancelled
        if outcome is not None:
            _kill_group(proc, term_grace if outcome == "deadline" else 0.0)
            cls = DeadlineExceeded if outcome == "deadline" else OutputTooLarge
            raise cls(
                f"{args[0]}: {outcome}",
                argv0=args[0],
                stdout=_decode(out),
                stderr=_decode(err),
                timeout=timeout,
            )
        proc.wait()
    except BaseException:
        if proc.returncode is None:
            _kill_group(proc, 0.0)
        raise
    finally:
        with _live_lock:
            _live.pop(proc.pid, None)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
    return subprocess.CompletedProcess(args, proc.returncode, _decode(out), _decode(err))


DETACHED_STDIN_MAX = 60 * 1024  # fits an empty pipe (64 KiB on Linux): the write never blocks


def spawn_detached(
    argv: Sequence[str], *, stdin: str, env: Mapping[str, str], cwd: str | None = None
) -> int:
    """Start ``argv`` (no shell, own session) with ``stdin`` on its input and forget it.

    For an ``async`` hook: output goes to /dev/null, nothing is waited for and no group is ever
    signalled afterwards. Returns the pid. Raises like ``run`` for a program that cannot start.
    """
    args = _check_argv(argv)
    child_env = _check_env(env)
    payload = stdin.encode("utf-8", errors="surrogateescape")
    if len(payload) > DETACHED_STDIN_MAX:
        raise ValueError("the input is too large for a detached child")
    if cwd is not None and not os.path.isdir(cwd):
        raise SpawnFailed(f"{args[0]}: working directory {cwd!r} is not a directory", argv0=args[0])
    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=child_env,
            cwd=cwd,
            shell=False,
            close_fds=True,
            start_new_session=True,
        )
    except (FileNotFoundError, NotADirectoryError) as exc:
        if _resolves(args[0], child_env, cwd):
            raise SpawnFailed(f"{args[0]}: {exc.strerror}", argv0=args[0]) from exc
        raise ToolNotFound(f"{args[0]}: {exc.strerror}", argv0=args[0]) from exc
    except OSError as exc:
        raise SpawnFailed(f"{args[0]}: {exc.strerror}", argv0=args[0]) from exc
    assert proc.stdin is not None
    try:
        proc.stdin.write(payload)
        proc.stdin.flush()
    except (BrokenPipeError, OSError):
        pass  # the child closed its input early: its choice
    finally:
        try:
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass
    return proc.pid


OPENER_ENV_NAMES = (
    "PATH",
    "HOME",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_CURRENT_DESKTOP",
    "BROWSER",
)


def opener_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The opener's environment: the names of ``OPENER_ENV_NAMES`` that are set, no more."""
    source = os.environ if environ is None else environ
    return {name: source[name] for name in OPENER_ENV_NAMES if name in source}


@dataclass(frozen=True)
class Detached:
    pid: int
    reaper: threading.Thread  # waits for the child so it never stays a zombie (daemon thread)


def spawn_null(argv: Sequence[str], *, env: Mapping[str, str], cwd: str | None = "/") -> Detached:
    """Start ``argv`` (no shell, own session, all three streams on /dev/null) and let it go.

    For the browser opener of the TUI: it must outlive a quit and never hold the terminal. A
    daemon thread waits for the child, so no zombie is left; nothing is ever signalled. Raises like
    ``spawn_detached`` for a program that cannot start.
    """
    args = _check_argv(argv)
    child_env = _check_env(env)
    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=child_env,
            cwd=cwd,
            shell=False,
            close_fds=True,
            start_new_session=True,
        )
    except (FileNotFoundError, NotADirectoryError) as exc:
        if _resolves(args[0], child_env, cwd):
            raise SpawnFailed(f"{args[0]}: {exc.strerror}", argv0=args[0]) from exc
        raise ToolNotFound(f"{args[0]}: {exc.strerror}", argv0=args[0]) from exc
    except OSError as exc:
        raise SpawnFailed(f"{args[0]}: {exc.strerror}", argv0=args[0]) from exc
    reaper = threading.Thread(target=proc.wait, name="opener-reaper", daemon=True)
    reaper.start()
    return Detached(proc.pid, reaper)


def _communicate(
    proc: subprocess.Popen[bytes],
    payload: bytes | None,
    timeout: float,
    max_output: int,
    out: bytearray,
    err: bytearray,
    *,
    cancel: threading.Event | None = None,
) -> str | None:
    """Pump the pipes: ``"deadline"``, ``"output_too_large"``, ``"cancelled"`` or ``None``."""
    deadline = time.monotonic() + timeout
    sel = selectors.DefaultSelector()
    assert proc.stdout is not None and proc.stderr is not None
    sel.register(proc.stdout, selectors.EVENT_READ, out)
    sel.register(proc.stderr, selectors.EVENT_READ, err)
    sent = 0
    if payload is not None and proc.stdin is not None:
        if payload:
            os.set_blocking(proc.stdin.fileno(), False)
            sel.register(proc.stdin, selectors.EVENT_WRITE)
        else:
            proc.stdin.close()
    for pipe in (proc.stdout, proc.stderr):
        os.set_blocking(pipe.fileno(), False)
    drain_until: float | None = None
    try:
        while sel.get_map():
            now = time.monotonic()
            if cancel is not None and cancel.is_set():
                return "cancelled"
            if now >= deadline:
                return "deadline"
            if drain_until is None and _leader_exited(proc):
                drain_until = now + DRAIN_GRACE
            if drain_until is not None and now >= drain_until:
                _killpg(proc, signal.SIGKILL)  # an orphan holds a pipe open
                break
            wait = min(_POLL, deadline - now)
            for key, _ in sel.select(wait):
                if key.events & selectors.EVENT_WRITE:
                    assert payload is not None
                    try:
                        sent += os.write(key.fd, payload[sent : sent + 65536])
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        sent = len(payload)
                    if sent >= len(payload):
                        sel.unregister(key.fileobj)
                        if proc.stdin is not None:
                            proc.stdin.close()
                    continue
                try:
                    chunk = os.read(key.fd, 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                key.data.extend(chunk)
                if len(out) + len(err) > max_output:
                    return "output_too_large"
        while True:  # the pipes are closed: wait for the leader, still noticing a cancel
            if cancel is not None and cancel.is_set():
                return "cancelled"
            remaining = deadline - time.monotonic()
            try:
                proc.wait(timeout=min(_POLL, max(remaining, 0.0)))
            except subprocess.TimeoutExpired:
                if remaining <= _POLL:
                    return "deadline"
                continue
            return None
    finally:
        sel.close()


# --- the sibling tools ---------------------------------------------------------------------


@dataclass(frozen=True)
class ToolResult:
    """A finished sibling call: its exit code, its text and the JSON object it printed (if any)."""

    tool: str
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str
    data: dict[str, Any] | None

    @property
    def error(self) -> dict[str, Any] | None:
        """The ``error`` object of a failure envelope, or ``None``."""
        if self.data is not None and isinstance(self.data.get("error"), dict):
            return self.data["error"]
        return None

    def lower_error(self) -> dict[str, Any]:
        """``{tool, exit, code, reason}`` as the interface's ``lower_error`` carries it."""
        error = self.error or {}
        code = error.get("code")
        reason = error.get("reason")
        # The schema wants exit >= 0 and code/reason of at most 64 characters.
        exit_code = self.returncode if self.returncode >= 0 else 128 - self.returncode
        return {
            "tool": self.tool,
            "exit": exit_code,
            "code": code[:64] if isinstance(code, str) else None,
            "reason": reason[:64] if isinstance(reason, str) else None,
        }


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _bad_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def parse_json_object(text: str) -> dict[str, Any] | None:
    """The JSON object in ``text``, or ``None`` when it is not exactly one (strictly parsed).

    Duplicate keys, ``NaN``, ``Infinity``, trailing text, a non-object and any parser exception
    (an over-deep or over-long number included) give ``None``.
    """
    try:
        value = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_bad_constant)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _tool_call(
    tool: str,
    argv: list[str],
    *,
    env: dict[str, str],
    stdin: str | None,
    timeout: float | None,
    cwd: str | None,
    max_output: int | None = None,
) -> ToolResult:
    # ``run`` is looked up at call time, so tests can replace ``gateway.run``.
    try:
        done = run(argv, stdin=stdin, timeout=timeout, env=env, cwd=cwd, max_output=max_output)
    except GatewayError as exc:
        raise to_tq_error(exc, tool) from exc
    return ToolResult(
        tool, argv, done.returncode, done.stdout, done.stderr, parse_json_object(done.stdout)
    )


def ticketctl(
    args: Sequence[str],
    *,
    pass_env: Sequence[str] = (),
    config: str | None = None,
    stdin: str | None = None,
    timeout: float | None = None,
    cwd: str | None = None,
) -> ToolResult:
    """Run ``ticketctl --json [--config PATH] ARGS...`` with the ticketctl environment.

    A non-zero exit is a result (read ``.error``), not an exception; a missing binary, a deadline
    and an output flood raise ``TqError`` (``tool_missing``, ``lower_failed``).
    """
    argv = ["ticketctl", "--json"]
    if config is not None:
        argv += ["--config", config]
    argv += list(args)
    return _tool_call(
        "ticketctl",
        argv,
        env=ticketctl_env(pass_env),
        stdin=stdin,
        timeout=timeout,
        cwd=cwd,
    )


def claude_session(
    args: Sequence[str],
    *,
    pass_env: Sequence[str] = (),
    stdin: str | None = None,
    timeout: float | None = None,
    cwd: str | None = None,
    max_output: int | None = None,
) -> ToolResult:
    """Run ``claude-session ARGS...`` with its own environment (callers add ``--json``)."""
    return _tool_call(
        "claude-session",
        ["claude-session", *args],
        env=claude_session_env(pass_env),
        stdin=stdin,
        timeout=timeout,
        cwd=cwd,
        max_output=max_output,
    )


CRONTAB_TIMEOUT = 30.0  # seconds; ``crontab`` reads or writes one small file


def crontab(args: Sequence[str], *, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run ``crontab ARGS...`` (``-l``, ``-`` with the new text on ``stdin``, ``-r``).

    The environment is the base one (``LC_ALL=C``, so the "no crontab for" message is stable). A
    non-zero exit is the caller's to read; a missing binary is ``tool_missing`` and a deadline
    ``lower_failed``. The text is decoded and encoded with ``surrogateescape``, so a crontab that
    is not UTF-8 round-trips byte for byte. Tests substitute a fake binary on ``PATH`` (the process
    guard refuses the real one) or replace this function.
    """
    try:
        return run(["crontab", *args], stdin=stdin, timeout=CRONTAB_TIMEOUT, env=base_env())
    except GatewayError as exc:
        raise to_tq_error(exc, "crontab") from exc
