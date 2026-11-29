"""The autouse guard: no real sibling binary in tests, and no leaked children."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import procguard
from tests.fakes import FakeBins

REAL_STUB = "#!/bin/sh\nexit 0\n"


def stub(directory: Path, name: str, text: str = REAL_STUB) -> Path:
    path = directory / name
    path.write_text(text)
    path.chmod(0o755)
    return path


@pytest.mark.parametrize("name", ["ticketctl", "claude-session", "crontab", "xdg-open"])
def test_a_real_binary_found_on_path_is_refused(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub(tmp_path, name)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.run([name])


def test_a_real_binary_by_absolute_path_or_symlink_is_refused(tmp_path: Path) -> None:
    real = stub(tmp_path, "ticketctl")
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.run([str(real)])
    link = tmp_path / "innocent"
    link.symlink_to(real)
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.run([str(link)])


def test_wrapper_and_module_forms_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub(tmp_path, "ticketctl")
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.run(["env", "ticketctl", "whoami"])
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.run([sys.executable, "-m", "ticketctl"])


def test_the_poison_stub_stops_a_shell_that_reaches_for_a_real_program() -> None:
    done = subprocess.run(["sh", "-c", "ticketctl whoami"], capture_output=True, text=True)
    assert done.returncode == 97 and "blocked" in done.stderr


def test_the_fakes_are_allowed(fakebin: FakeBins) -> None:
    done = subprocess.run(["ticketctl", "--version"], capture_output=True, text=True)
    assert done.stdout.startswith("ticketctl ")
    done = subprocess.run(
        [str(fakebin.path / "claude-session"), "--version"], capture_output=True, text=True
    )
    assert done.stdout.startswith("claude-session ")


def test_a_missing_program_still_fails_naturally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(FileNotFoundError):
        subprocess.run(["ticketctl"])


def test_reap_kills_a_leaked_leader_and_its_group(
    process_launches: procguard.Launches, tmp_path: Path
) -> None:
    pids = tmp_path / "pids"
    code = (
        "import os, subprocess, sys, time\n"
        "g = subprocess.Popen(['sleep', '60'])\n"
        "open(sys.argv[1], 'w').write(f'{os.getpid()} {g.pid}')\n"
        "time.sleep(60)\n"
    )
    child = subprocess.Popen([sys.executable, "-I", "-c", code, str(pids)], start_new_session=True)
    for _ in range(200):
        if pids.exists() and pids.read_text().count(" "):
            break
        procguard.wait_gone(child.pid, 0.05)
    leader, grandchild = (int(p) for p in pids.read_text().split())
    killed = process_launches.reap()
    assert leader in killed
    assert procguard.wait_gone(leader) and procguard.wait_gone(grandchild)
    process_launches.items.clear()
