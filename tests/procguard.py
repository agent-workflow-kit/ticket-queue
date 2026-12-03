"""Test safety net for child processes (used by the autouse fixtures in ``conftest.py``).

What is covered, exactly:

1. ``install`` wraps ``subprocess.Popen.__init__`` and, for the same refusal check, ``os.system``,
   ``os.posix_spawn``, ``os.posix_spawnp``, ``os.spawnv*`` and ``os.execv*`` (the ``spawn*l*`` and
   ``exec*l*`` forms delegate to those). A launch of a real sibling binary (``ticketctl``,
   ``claude-session``) or of a program with a side effect on the user's machine (``crontab``, the
   browser openers) raises ``RealBinaryBlocked`` unless the file carries the fake sentinel. The
   check follows ``argv[0]`` (a relative path is resolved against ``cwd``, a blocked name that does
   not exist is refused), ``executable=``, symlinks, wrappers (``env``, ``timeout``, ``sudo``,
   ``xargs``, ``stdbuf``, ``nice``, ``nohup``, ``time``, ``uv``, ...), ``env -S "<command>"``,
   ``python -m NAME`` in the ``-m NAME``, ``-mNAME`` and ``-m=NAME`` forms, string commands, and
   the text of ``shell=True``, ``sh -c`` and ``bash -c`` commands (whole words, absolute paths too).
   For a shell or a wrapper launched with ``env=``, the stub directory goes first on a *copy* of
   ``PATH`` (the directories holding fakes stay ahead of it), so a command built at run time
   still reaches a stub. Every ``Popen`` launch is recorded.
   NOT covered: ``multiprocessing`` and a child interpreter that calls ``subprocess`` itself
   (only the ``PATH`` stubs and the fakes' own sentinel stand between those and the real programs),
   and a shell script file whose text the check never reads.
2. ``reap`` kills, at teardown, exactly what a test left running and returns the pids it killed:
   the unreaped leader (by pidfd), its process group while the leader lives, and every live
   descendant of the test process that did not exist when the guard was installed (found by
   walking ``/proc`` parent links; the test process is made a child subreaper, so a grandchild
   that left its session or group and lost its parent stays in the tree). Each kill goes through a
   pidfd and re-checks the start time in ``/proc/<pid>/stat``. A launch whose leader was already
   reaped is trusted only while its start time still matches the record, because the pid may have
   been reused. Pid 0, 1 and the test process itself are never signalled, and nothing is found
   by name or pattern. The fixture fails the test when anything had to be killed.
"""

from __future__ import annotations

import ctypes
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

SENTINEL = b"TICKET_QUEUE_FAKE_BINARY"
BLOCKED = frozenset(
    {"ticketctl", "claude-session", "claude_session", "crontab", "xdg-open", "open", "wslview"}
    | {"sensible-browser", "gnome-open", "www-browser"}
)
_MODULES = frozenset({"ticketctl", "claude_session"})
_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
_WRAPPERS = (
    frozenset({"env", "nohup", "timeout", "nice", "ionice", "setsid", "uv", "uvx", "xargs"})
    | frozenset({"stdbuf", "sudo", "time", "command", "exec"})
    | _SHELLS
)
_WORD = re.compile(r"[^\s;&|()<>'\"`$={}!]+")
_PYM = re.compile(r"^-[A-Za-z]*m=?(.*)$")


class RealBinaryBlocked(AssertionError):
    """A test tried to start a real sibling binary (or another blocked program)."""


def is_fake(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            return SENTINEL in fh.read(2048)
    except OSError:
        return False


def _check_name(name: str, path_env: str | None, cwd: str | None = None) -> None:
    base = os.path.basename(name)
    if "/" in name:
        path = name if os.path.isabs(name) else os.path.join(cwd or os.getcwd(), name)
        found: str | None = path if os.path.exists(path) else None
    else:
        found = shutil.which(name, path=path_env)
    candidates = {base}
    if found:
        candidates.add(os.path.basename(os.path.realpath(found)))
    hit = candidates & BLOCKED
    if not hit:
        return
    if found is None:
        if "/" in name:  # a path we cannot resolve must not be trusted
            raise RealBinaryBlocked(f"a test tried to run {sorted(hit)[0]} through {name!r}")
        return
    if not is_fake(os.path.realpath(found)):
        raise RealBinaryBlocked(f"a test tried to run the real {sorted(hit)[0]} ({found})")


def _scan_text(text: str, path_env: str | None, cwd: str | None) -> None:
    """Refuse a shell command text that names a blocked program (whole words)."""
    for word in _WORD.findall(text):
        if os.path.basename(word) in BLOCKED:
            _check_name(word, path_env, cwd)


def _split(text: str) -> list[str]:
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _check_module(argv: list[str]) -> None:
    for i, item in enumerate(argv):
        match = _PYM.match(item) if item.startswith("-") and not item.startswith("--") else None
        if match is None:
            continue
        module = match.group(1) or (argv[i + 1] if i + 1 < len(argv) else "")
        if module.split(".")[0].replace("-", "_") in _MODULES:
            raise RealBinaryBlocked(f"a test tried to run the real module {module}")


def _check_argv(argv: list[str], path_env: str | None, cwd: str | None, first: bool) -> None:
    if first:
        _check_name(argv[0], path_env, cwd)
    base = os.path.basename(argv[0])
    if base in _SHELLS:
        for item in argv[1:]:
            _scan_text(item, path_env, cwd)
    if base in _WRAPPERS:
        for item in argv[1:]:
            parts = [item, *(_split(item) if " " in item else [])]
            for part in parts:
                if part and not part.startswith("-"):
                    _check_name(part, path_env, cwd)
            if " " in item:  # for example ``env -S "ticketctl whoami"``
                _scan_text(item, path_env, cwd)
    _check_module(argv)


def _fs(value: Any) -> str | None:
    try:
        return os.fsdecode(value) if value is not None else None
    except TypeError:
        return None


def check_launch(
    args: Any, executable: Any, env: Any, shell: bool, cwd: Any = None, path: Any = None
) -> None:
    """Raise ``RealBinaryBlocked`` when the launch would run a real blocked program."""
    environ: Mapping[str, str] = env if isinstance(env, Mapping) else os.environ
    path_env = environ.get("PATH") if path is None else _fs(path)
    where = _fs(cwd)
    target = _fs(executable)
    if target:
        _check_name(target, path_env, where)
    if isinstance(args, str | bytes | os.PathLike):
        text = _fs(args) or ""
        if shell:
            _scan_text(text, path_env, where)
            return
        _check_name(text, path_env, where)  # without a shell the whole string is the program
        argv = _split(text)
        if argv:
            _check_argv(argv, path_env, where, True)
        return
    try:
        items = [os.fsdecode(a) for a in args]
    except TypeError:
        return
    if not items:
        return
    if shell:  # ``sh -c items[0] items[1:]``
        for item in items:
            _scan_text(item, path_env, where)
        return
    _check_argv(items, path_env, where, target is None)


def _launches_a_shell_or_wrapper(args: Any, shell: bool) -> bool:
    if shell:
        return True
    try:
        if isinstance(args, str | bytes | os.PathLike):
            words = _split(os.fsdecode(args))
        else:
            words = [os.fsdecode(next(iter(args), ""))]
    except (TypeError, ValueError):
        return False
    return bool(words) and os.path.basename(words[0]) in _WRAPPERS


def _guarded_env(env: Mapping[str, str], poison: str) -> dict[str, str]:
    """A copy of ``env`` whose ``PATH`` has the stub directory ahead of the real programs."""
    entries = [e for e in env.get("PATH", "/usr/local/bin:/usr/bin:/bin").split(os.pathsep) if e]
    lead = [e for e in entries if e != poison and any(is_fake(f"{e}/{n}") for n in BLOCKED)]
    rest = [e for e in entries if e != poison and e not in lead]
    out = dict(env)
    out["PATH"] = os.pathsep.join([*lead, poison, *rest])
    return out


class Stat(NamedTuple):
    state: str
    ppid: int
    pgrp: int
    sid: int
    start: int


def _stat(pid: int) -> Stat | None:
    """The ``/proc/<pid>/stat`` fields we use (Linux), or ``None``."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return None
    return _parse_stat(raw)


def _parse_stat(raw: bytes) -> Stat:
    """Parse one ``/proc/<pid>/stat`` line; comm may hold spaces, parentheses or non-UTF-8 bytes."""
    text = raw.decode("utf-8", errors="replace")
    rest = text[text.rindex(")") + 2 :].split()
    return Stat(rest[0], int(rest[1]), int(rest[2]), int(rest[3]), int(rest[19]))


def _all_stats() -> dict[int, Stat]:
    found: dict[int, Stat] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    for entry in entries:
        if entry.isdigit():
            st = _stat(int(entry))
            if st is not None:
                found[int(entry)] = st
    return found


def _descendants(root: int, stats: dict[int, Stat]) -> dict[int, Stat]:
    """Every process whose parent chain reaches ``root`` (``root`` itself excluded)."""
    children: dict[int, list[int]] = {}
    for pid, st in stats.items():
        children.setdefault(st.ppid, []).append(pid)
    found: dict[int, Stat] = {}
    todo = list(children.get(root, []))
    while todo:
        pid = todo.pop()
        if pid in found or pid not in stats:
            continue
        found[pid] = stats[pid]
        todo.extend(children.get(pid, []))
    return found


def _become_subreaper() -> None:
    """Make orphaned descendants children of this process (Linux), so they stay findable."""
    try:
        ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER
    except (OSError, AttributeError):
        pass


@dataclass
class Launch:
    popen: subprocess.Popen[Any]
    pid: int
    pgid: int
    sid: int
    start: int | None
    pidfd: int = -1


@dataclass
class Launches:
    items: list[Launch] = field(default_factory=list)
    baseline: set[tuple[int, int]] = field(default_factory=set)

    def __post_init__(self) -> None:
        """Processes that already run under the test process are not the test's."""
        stats = _all_stats()
        self.baseline = {(p, s.start) for p, s in _descendants(os.getpid(), stats).items()}

    def record(self, popen: subprocess.Popen[Any]) -> None:
        try:
            pgid = os.getpgid(popen.pid)
        except OSError:
            pgid = -1
        st = _stat(popen.pid)
        try:
            fd = os.pidfd_open(popen.pid)
        except (AttributeError, OSError):
            fd = -1
        self.items.append(
            Launch(popen, popen.pid, pgid, st.sid if st else -1, st.start if st else None, fd)
        )

    @staticmethod
    def _ours(item: Launch, alive: bool) -> bool:
        """Whether the leader pid still names the process we launched (it may be reused)."""
        if alive:
            return True  # unreaped: the pid cannot have been reused
        st = _stat(item.pid)
        return (
            st is not None and st.state != "Z" and item.start is not None and st.start == item.start
        )

    def reap(self) -> list[int]:
        """Kill what is still running; return the pids killed."""
        killed: list[int] = []
        own = os.getpid()
        recorded = {item.pid for item in self.items}
        for item in self.items:
            alive = item.popen.returncode is None and item.popen.poll() is None
            if alive:
                if item.pgid == item.pid:  # the leader leads its own group and is unreaped
                    try:
                        os.killpg(item.pgid, signal.SIGKILL)
                    except OSError:
                        pass
                else:
                    _signal_fd(item.pidfd, item.popen)
                killed.append(item.pid)
            if self._ours(item, alive) and item.pgid == item.pid and item.start is not None:
                killed.extend(self._members(item))
        # Everything else the test left under the test process (setsid grandchildren,
        # backgrounded jobs, reparented orphans).
        stats = _all_stats()
        for pid, st in _descendants(own, stats).items():
            if st.state == "Z" or (pid, st.start) in self.baseline or pid <= 1 or pid == own:
                continue
            if _kill_exact(pid, st.start) and pid not in killed:
                killed.append(pid)
        for item in self.items:
            if item.popen.returncode is None:
                try:
                    item.popen.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            if item.pidfd >= 0:
                os.close(item.pidfd)
                item.pidfd = -1
        self._reap_orphans(recorded, self.baseline)
        return killed

    @staticmethod
    def _reap_orphans(recorded: set[int], baseline: set[tuple[int, int]]) -> None:
        """Collect zombie children that no ``Popen`` object owns (reparented orphans).

        Children that already existed when the guard was installed belong to an older owner (a
        longer-lived fixture) and are left for it to wait on.
        """
        own = os.getpid()
        for pid, st in _all_stats().items():
            if (
                st.ppid == own
                and st.state == "Z"
                and pid not in recorded
                and (pid, st.start) not in baseline
            ):
                try:
                    os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    pass

    @staticmethod
    def _members(item: Launch) -> list[int]:
        found: list[int] = []
        for pid, st in _all_stats().items():
            if pid == item.pid or st.state == "Z" or pid <= 1 or pid == os.getpid():
                continue
            if st.pgrp == item.pgid and st.sid == item.sid and item.start is not None:
                if st.start >= item.start and _kill_exact(pid, st.start):
                    found.append(pid)
        return found


def _signal_fd(fd: int, popen: subprocess.Popen[Any]) -> None:
    if fd >= 0:
        try:
            signal.pidfd_send_signal(fd, signal.SIGKILL)
            return
        except OSError:
            pass
    popen.kill()


def _kill_exact(pid: int, start: int) -> bool:
    """SIGKILL ``pid`` only while it still has start time ``start`` (pidfd when available)."""
    if pid <= 1 or pid == os.getpid():
        return False
    try:
        fd = os.pidfd_open(pid)
    except (AttributeError, OSError):
        fd = -1
    try:
        st = _stat(pid)
        if st is None or st.start != start:
            return False
        if fd >= 0:
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
        return True
    except OSError:
        return False
    finally:
        if fd >= 0:
            os.close(fd)


def wait_gone(pid: int, timeout: float = 30.0) -> bool:
    """Whether ``pid`` is gone (or a zombie) within ``timeout`` seconds."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st = _stat(pid)
        if st is None or st.state == "Z":
            return True
        select.select([], [], [], 0.02)
    return False


class GoneWatch:
    """Watch, from a thread, that a child dies well before its own long sleep would have ended.

    For the tests of a SIGKILL that follows an ignored SIGTERM. The blocking call under test only
    returns once the child is dead, which a child that sleeps out its 60 s also satisfies, so the
    call's return proves nothing. The watcher takes the child's pid from ``get_pid`` (it may
    block until the child reports), then waits at most ``within`` seconds, far below the sleep,
    for it to be gone. Call ``check()`` after the blocking call returned.
    """

    def __init__(self, get_pid: Callable[[], int], within: float = 30.0) -> None:
        self.within = within
        self.pid: int | None = None
        self.gone: bool | None = None
        self.error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, args=(get_pid,), daemon=True)
        self._thread.start()

    def _run(self, get_pid: Callable[[], int]) -> None:
        try:
            self.pid = get_pid()
            self.gone = wait_gone(self.pid, self.within)
        except BaseException as exc:  # reported by check(), on the test's own thread
            self.error = exc

    def check(self) -> None:
        self._thread.join(self.within + 90)
        assert not self._thread.is_alive(), "the watcher never got a pid / never finished"
        if self.error is not None:
            raise self.error
        assert self.gone, (
            f"pid {self.pid} was still alive {self.within}s after the deadline: no SIGKILL"
        )


def install(launches: Launches, poison: str | None = None) -> Callable[[], None]:
    """Patch ``Popen.__init__`` and the ``os`` launch functions; returns the undo function.

    ``poison`` is the directory of stubs for the blocked names (see ``_guarded_env``).
    """
    _become_subreaper()
    original = subprocess.Popen.__init__
    saved: dict[str, Any] = {}

    def guarded(self: subprocess.Popen[Any], args: Any, *a: Any, **kw: Any) -> None:
        # Popen(args, bufsize, executable, stdin, ...): ``executable`` is the third parameter.
        executable = kw.get("executable") or (a[1] if len(a) > 1 else None)
        env = kw.get("env")
        shell = bool(kw.get("shell"))
        check_launch(args, executable, env, shell, kw.get("cwd"))
        if poison and env is not None and _launches_a_shell_or_wrapper(args, shell):
            kw["env"] = _guarded_env(env, poison)
        original(self, args, *a, **kw)
        launches.record(self)

    subprocess.Popen.__init__ = guarded  # type: ignore[method-assign]

    def wrap(name: str, check: Callable[..., None]) -> None:
        function = getattr(os, name, None)
        if function is None:
            return
        saved[name] = function

        def replacement(*a: Any, **kw: Any) -> Any:
            check(*a, **kw)
            return function(*a, **kw)

        setattr(os, name, replacement)

    def spawn_check(mode: Any, file: Any, args: Any, env: Any = None, *_: Any) -> None:
        check_launch(args, file, env, False)  # spawnv(mode, file, args), spawnve(..., env)

    def exec_check(file: Any, args: Any, env: Any = None, *_: Any) -> None:
        check_launch(args, file, env, False)  # execv(file, args), execve(file, args, env)

    def posix_spawn_check(path: Any, argv: Any, env: Any = None, *_: Any, **__: Any) -> None:
        check_launch(argv, path, env, False)  # posix_spawn(path, argv, env, ...)

    def system_check(command: Any) -> None:
        check_launch(command, None, None, True)

    for name in ("spawnv", "spawnve", "spawnvp", "spawnvpe"):
        wrap(name, spawn_check)
    for name in ("execv", "execve", "execvp", "execvpe"):
        wrap(name, exec_check)
    wrap("posix_spawn", posix_spawn_check)
    wrap("posix_spawnp", posix_spawn_check)
    wrap("system", system_check)

    def undo() -> None:
        subprocess.Popen.__init__ = original  # type: ignore[method-assign]
        for name, function in saved.items():
            setattr(os, name, function)

    return undo
