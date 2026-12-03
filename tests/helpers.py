"""Shared test helpers: schema validation of CLI output and running the CLI in a clean process."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

ROOT = Path(__file__).parent.parent
SCHEMAS = ROOT / "schemas"


@contextmanager
def cpu_ceiling(seconds: float, what: str) -> Iterator[None]:
    """Fail when the block burns more than ``seconds`` of this process's CPU time.

    For the complexity guards (a pathological input must not blow up). Elapsed wall time varies
    with machine load, so it cannot back an assertion; CPU time does not wait for other processes.
    The ceiling is set orders of magnitude above the real cost: it detects a quadratic or
    exponential regression (minutes of CPU), never a slow machine.

    On the main thread the ceiling is enforced inside the block (a ``SIGPROF`` profiling timer
    raises ``AssertionError``), so a real blow-up fails at the ceiling instead of hanging the
    suite. Elsewhere, or without ``setitimer``, it is checked after the block only.
    """
    message = f"{what} used more than {seconds}s of CPU: a complexity blow-up"
    armed = (
        hasattr(signal, "setitimer")
        and hasattr(signal, "SIGPROF")
        and threading.current_thread() is threading.main_thread()
    )
    began = time.process_time()
    old_handler = None
    if armed:

        def blow_up(_signum: int, _frame: object) -> None:
            raise AssertionError(message)

        old_handler = signal.signal(signal.SIGPROF, blow_up)
        signal.setitimer(signal.ITIMER_PROF, seconds)
    try:
        yield
    finally:
        if armed:
            signal.setitimer(signal.ITIMER_PROF, 0)
            signal.signal(signal.SIGPROF, old_handler)
    used = time.process_time() - began
    assert used < seconds, f"{message} (used {used:.1f}s)"


def wait_until(what: str, condition: Callable[[], bool], timeout: float = 60.0) -> None:
    """Poll ``condition`` until it holds, within a generous ceiling.

    The ceiling is only the end of a hang: a miss fails naming ``what`` was awaited. Use this to
    wait for an observable fact (a file, a descriptor, a state), never to wait out a guessed delay.
    """
    end = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= end:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(0.01)


def open_paths(pid: int) -> list[str]:
    """What the process ``pid`` has open right now (its ``/proc/<pid>/fd`` links)."""
    try:
        fds = list(Path(f"/proc/{pid}/fd").iterdir())
    except OSError:  # the process ended: the caller's own poll() assert then says so
        return []
    out = []
    for fd in fds:
        try:
            out.append(os.readlink(fd))
        except OSError:  # the descriptor closed between the listing and the read
            continue
    return out


def file_text(path: Path) -> str:
    """The text of ``path``, or ``""`` while it does not exist yet (for ``wait_until``)."""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


class DeadlineClock:
    """A virtual ``gateway.time`` for the deadline tests: it does not run until the child is ready.

    A real one-second deadline can expire before a loaded machine has even started the child
    (the child then never records what the test checks). This clock stays at 0 while ``ready()``
    is false and then moves ``STEP`` seconds per reading, so the deadline expires only after the
    child has reached the state under test, and always after the same number of readings. Its
    origin is 0, never the wall clock; ``sleep`` is the real one (the polls still wait).

    Two guards bound it in real time. Once the virtual time reaches ``LIMIT`` (above every
    deadline plus grace the tests use) the clock continues at real speed from where it stood
    (monotonic, no jump), so the later cleanup waits (15 s, 25 s) are not shortened five-fold. And
    if ``ready()`` is still false ``HANG_CEILING`` real seconds after the first reading, the
    reading raises instead of letting the test hang forever.
    """

    STEP = 0.5
    LIMIT = 10.0
    HANG_CEILING = 60.0

    def __init__(self, ready: Callable[[], bool]) -> None:
        self.ready = ready
        self.now = 0.0
        self._first_real: float | None = None
        self._real_anchor: tuple[float, float] | None = None  # (real, virtual) at the switch

    def monotonic(self) -> float:
        real = time.monotonic()
        if self._first_real is None:
            self._first_real = real
        if self._real_anchor is not None:
            return self._real_anchor[1] + (real - self._real_anchor[0])
        if self.ready():
            self.now += self.STEP
            if self.now >= self.LIMIT:
                self._real_anchor = (real, self.now)
        elif real - self._first_real > self.HANG_CEILING:
            raise AssertionError(f"child never reported ready within {self.HANG_CEILING:.0f}s")
        return self.now

    sleep = staticmethod(time.sleep)


def _registry() -> Registry:
    registry: Registry = Registry()
    for path in SCHEMAS.rglob("*.json"):
        doc = json.loads(path.read_text(encoding="utf-8"))
        if "$id" in doc:
            registry = registry.with_resource(doc["$id"], Resource.from_contents(doc))
    return registry


def validate_against(schema_file: str, instance: Any) -> None:
    """Validate ``instance`` against ``schemas/<schema_file>`` (shared defs resolved by $id)."""
    schema = json.loads((SCHEMAS / schema_file).read_text(encoding="utf-8"))
    Draft202012Validator(schema, registry=_registry()).validate(instance)


def clean_env(home: Path) -> dict[str, str]:
    """An environment with HOME and the XDG dirs inside ``home``; never the user's config."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),  # the test's private one (see conftest)
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_STATE_HOME": str(home / "state"),
        "LC_ALL": "C.UTF-8",
    }


def run_cli(
    args: list[str], home: Path, *, stdin: int | None = subprocess.DEVNULL
) -> subprocess.CompletedProcess[str]:
    """Run the CLI as a real process with no controlling terminal (own session) and piped stdio."""
    return subprocess.run(
        [sys.executable, "-m", "ticket_queue", *args],
        capture_output=True,
        text=True,
        stdin=stdin,
        env=clean_env(home),
        start_new_session=True,
        timeout=60,
        check=False,
    )
