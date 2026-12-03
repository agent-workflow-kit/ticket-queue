"""``browse`` in a real process on a pseudo-terminal (issue #39): start, quit, signals, restore.

The child gets its own session, a private HOME and a pty as stdin, stdout and stderr. Reads from
the pty's master wait for the child's output with ``select`` up to a deadline (never a fixed
sleep). The terminal modes of the pty are compared before and after: an exit by any path must
leave them as they were, and the child must have left the alternate screen.
"""

from __future__ import annotations

import fcntl
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest

from tests.helpers import clean_env
from tests.manualhelpers import CONFIG, config_file
from tests.readhelpers import seed_ok

ENTER_ALT = b"\x1b[?1049h"
LEAVE_ALT = b"\x1b[?1049l"
SHOW_CURSOR = b"\x1b[?25h"
DEADLINE_S = 60.0  # generous: the full suite loads the machine


class Session:
    def __init__(
        self,
        argv: list[str],
        home: Path,
        *,
        code: str | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> None:
        self.master, self.slave = pty.openpty()
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
        self.before = termios.tcgetattr(self.slave)
        env = {
            **clean_env(home),
            "TERM": "xterm-256color",
            "COLUMNS": "100",
            "LINES": "24",
            **(env_extra or {}),
        }
        cmd = (
            [sys.executable, "-m", "ticket_queue", *argv]
            if code is None
            else [sys.executable, "-c", code]
        )
        self.proc = subprocess.Popen(
            cmd,
            stdin=self.slave,
            stdout=self.slave,
            stderr=self.slave,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        self.out = b""

    def read_until(self, marker: bytes) -> None:
        end = time.monotonic() + DEADLINE_S
        while marker not in self.out:
            if time.monotonic() > end:
                raise AssertionError(f"timed out waiting for {marker!r}; got {self.out[-300:]!r}")
            ready, _, _ = select.select([self.master], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(self.master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                self.out += chunk
            elif self.proc.poll() is not None:
                break

    def finish(self) -> int:
        end = time.monotonic() + DEADLINE_S
        while self.proc.poll() is None:
            if time.monotonic() > end:
                self.proc.kill()  # the exact child this session started
                self.proc.wait()
                raise AssertionError(f"the child did not exit; output {self.out[-300:]!r}")
            ready, _, _ = select.select([self.master], [], [], 0.2)
            if ready:
                try:
                    self.out += os.read(self.master, 65536)
                except OSError:
                    pass
        try:  # whatever is left in the pty after the exit
            while select.select([self.master], [], [], 0)[0]:
                chunk = os.read(self.master, 65536)
                if not chunk:
                    break
                self.out += chunk
        except OSError:
            pass
        return self.proc.returncode

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()  # the exact child this session started
            self.proc.wait()
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass

    def assert_terminal_restored(self) -> None:
        assert ENTER_ALT in self.out
        assert self.out.rfind(LEAVE_ALT) > self.out.rfind(ENTER_ALT), "the alternate screen stayed"
        assert self.out.rfind(SHOW_CURSOR) > self.out.rfind(ENTER_ALT), "the cursor stayed hidden"
        now = termios.tcgetattr(self.slave)
        assert now[:4] == self.before[:4], "the terminal modes were not restored"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))  # the child's state directory
    seed_ok("AB-1", title="First on the pty")
    return config_file(tmp_path, CONFIG)


def start(world: Path, tmp_path: Path, *extra: str) -> Session:
    return Session(["--config", str(world), "browse", *extra], tmp_path)


def test_it_starts_draws_the_list_and_q_restores_the_terminal(world: Path, tmp_path: Path) -> None:
    s = start(world, tmp_path)
    try:
        s.read_until(b"First on the pty")
        os.write(s.master, b"q")
        assert s.finish() == 0
        s.assert_terminal_restored()
        assert b"Traceback" not in s.out
    finally:
        s.close()


@pytest.mark.parametrize(
    ("sig", "code"), [(signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 129)]
)
def test_a_signal_exits_130_143_or_129_and_restores_the_terminal(
    world: Path, tmp_path: Path, sig: signal.Signals, code: int
) -> None:
    s = start(world, tmp_path)
    try:
        s.read_until(b"First on the pty")
        # The list being drawn does not prove the app finished starting (a read worker may still
        # be handing its answer over). A key answered by the event loop does: the loop handles
        # its queue in order, so the help screen is drawn only after the start is done.
        os.write(s.master, b"?")
        s.read_until(b"move one page down")
        os.kill(s.proc.pid, sig)  # the pid this test started
        assert s.finish() == code
        s.assert_terminal_restored()
        assert b"Traceback" not in s.out
    finally:
        s.close()


def test_an_exception_in_the_app_exits_1_and_restores_the_terminal(
    world: Path, tmp_path: Path
) -> None:
    code = (
        "import sys\n"
        "from ticket_queue.tui import screens\n"
        "def boom(self): raise RuntimeError('boom')\n"
        "screens.ListScreen.action_toggle_ineligible = boom\n"
        "from ticket_queue.cli import main\n"
        f"sys.exit(main(['--config', {str(world)!r}, 'browse']))\n"
    )
    s = Session([], tmp_path, code=code)
    try:
        s.read_until(b"First on the pty")
        os.write(s.master, b"a")
        assert s.finish() == 1
        s.assert_terminal_restored()
    finally:
        s.close()


def test_a_store_that_cannot_be_read_is_a_message_not_a_crash(world: Path, tmp_path: Path) -> None:
    from ticket_queue import statedir

    (statedir.state_directory() / "state.db").write_bytes(b"not a database" * 100)
    s = start(world, tmp_path)
    try:
        s.read_until(b"the store ")  # drawn, with the failure in the status line
        os.write(s.master, b"q")
        assert s.finish() == 0
        s.assert_terminal_restored()
    finally:
        s.close()


def test_no_color_is_honoured_by_the_real_process(world: Path, tmp_path: Path) -> None:
    s = Session(["--config", str(world), "browse"], tmp_path, env_extra={"NO_COLOR": "1"})
    try:
        s.read_until(b"First on the pty")
        os.write(s.master, b"q")
        assert s.finish() == 0
        assert b"\x1b[38;" not in s.out and b"\x1b[48;" not in s.out  # no 256 or true colour
        assert not re.search(rb"\x1b\[(3[0-7]|4[0-7]|9[0-7]|10[0-7])[;m]", s.out)  # no 16 colours
    finally:
        s.close()
