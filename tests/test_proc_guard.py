"""The autouse guard: no real sibling binary in tests, and no leaked children."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import procguard
from tests.fakes import FakeBins
from tests.helpers import file_text, wait_until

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


def test_the_poison_stub_stops_a_shell_script_that_reaches_for_a_real_program(
    tmp_path: Path,
) -> None:
    script = tmp_path / "go.sh"  # a script file: its text is never scanned, the stub is the net
    script.write_text("ticketctl whoami\n")
    done = subprocess.run(["sh", str(script)], capture_output=True, text=True)
    assert done.returncode == 97 and "blocked" in done.stderr


def test_a_command_built_at_run_time_reaches_the_stub_even_with_a_clean_env(
    tmp_path: Path,
) -> None:
    stub(tmp_path, "ticketctl")  # a "real" one on the PATH the test hands the child
    env = {"PATH": f"{tmp_path}{os.pathsep}/usr/bin{os.pathsep}/bin", "CMD": "ticketctl"}
    before = dict(env)
    done = subprocess.run(["sh", "-c", "$CMD"], env=env, capture_output=True, text=True)
    assert done.returncode == 97 and "blocked" in done.stderr
    assert env == before  # the caller's dict is never mutated


def test_the_fakes_stay_reachable_through_a_shell_with_a_clean_env(fakebin: FakeBins) -> None:
    env = {"PATH": f"{fakebin.path}{os.pathsep}/usr/bin{os.pathsep}/bin", "CMD": "ticketctl"}
    done = subprocess.run(["sh", "-c", "$CMD --version"], env=env, capture_output=True, text=True)
    assert done.stdout.startswith("ticketctl ")


# --- the bypasses the review found ------------------------------------------------------


def test_the_executable_argument_is_checked_positionally_and_by_keyword(tmp_path: Path) -> None:
    real = stub(tmp_path, "ticketctl")
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.Popen(["innocent"], -1, str(real))
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.Popen(["innocent"], executable=str(real))
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.Popen(["innocent"], -1, real)  # a path object


def test_a_relative_path_is_resolved_against_cwd(tmp_path: Path) -> None:
    stub(tmp_path, "ticketctl")
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.run(["./ticketctl"], cwd=tmp_path)
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.run(["sub/ticketctl"], cwd=tmp_path)  # does not exist: still refused


@pytest.mark.parametrize(
    "command",
    ["ticketctl whoami", "echo hi; /usr/local/bin/ticketctl x", "true && claude-session list"],
)
def test_shell_commands_are_scanned_for_blocked_names(command: str) -> None:
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.run(command, shell=True)
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.run(["sh", "-c", command])
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.run(["bash", "-lc", command])


def test_a_string_without_a_shell_is_split_and_checked() -> None:
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.run("ticketctl whoami")
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.run(b"claude-session list")


def test_an_innocent_shell_command_runs() -> None:
    done = subprocess.run("echo fine", shell=True, capture_output=True, text=True)
    assert done.stdout == "fine\n"


@pytest.mark.parametrize(
    "argv",
    [
        ["env", "-S", "ticketctl whoami"],
        ["env", "--split-string=ticketctl whoami"],
        ["stdbuf", "-o0", "ticketctl"],
        ["sudo", "ticketctl"],
        ["time", "ticketctl"],
        ["nice", "-n", "5", "ticketctl"],
        ["nohup", "ticketctl"],
        ["timeout", "5", "ticketctl"],
        ["xargs", "ticketctl"],
        ["sh", "-c", "ticketctl"],
        [sys.executable, "-mticketctl"],
        [sys.executable, "-m=claude_session"],
        [sys.executable, "-m", "claude_session.cli"],
        [sys.executable, "-Im", "ticketctl"],
    ],
)
def test_wrapper_and_module_spellings_are_refused(argv: list[str]) -> None:
    with pytest.raises(procguard.RealBinaryBlocked):
        subprocess.run(argv)


def test_other_launch_paths_are_refused(tmp_path: Path) -> None:
    real = stub(tmp_path, "ticketctl")
    with pytest.raises(procguard.RealBinaryBlocked):
        os.system("ticketctl whoami")
    with pytest.raises(procguard.RealBinaryBlocked):
        os.posix_spawn(str(real), [str(real)], {})
    with pytest.raises(procguard.RealBinaryBlocked):
        os.posix_spawnp(str(real), [str(real)], {})
    with pytest.raises(procguard.RealBinaryBlocked):
        os.spawnv(os.P_NOWAIT, str(real), [str(real)])
    with pytest.raises(procguard.RealBinaryBlocked):
        os.spawnl(os.P_NOWAIT, str(real), str(real))
    with pytest.raises(procguard.RealBinaryBlocked):
        os.spawnve(os.P_NOWAIT, str(real), [str(real)], {})
    # exec* is only ever tested for refusal: a launch that is allowed would replace pytest
    with pytest.raises(procguard.RealBinaryBlocked):
        os.execv(str(real), [str(real)])
    with pytest.raises(procguard.RealBinaryBlocked):
        os.execve(str(real), [str(real)], {})
    with pytest.raises(procguard.RealBinaryBlocked):
        os.execl(str(real), str(real))
    with pytest.raises(procguard.RealBinaryBlocked):
        os.execvp("ticketctl", ["ticketctl"])


def test_the_os_functions_are_restored_after_each_test_and_still_work() -> None:
    assert os.system("true") == 0
    pid = os.spawnv(os.P_NOWAIT, "/bin/true", ["/bin/true"])
    assert os.waitpid(pid, 0)[1] == 0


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
    subprocess.Popen([sys.executable, "-I", "-c", code, str(pids)], start_new_session=True)
    leader, grandchild = (int(p) for p in _wait_for_text(pids, parts=2))
    killed = process_launches.reap()
    assert leader in killed
    assert procguard.wait_gone(leader) and procguard.wait_gone(grandchild)
    process_launches.items.clear()


# --- leaks: descendants outside the process group or session ----------------------------


def _wait_for_text(path: Path, parts: int = 1) -> list[str]:
    wait_until(
        f"{path.name} to hold {parts} value(s)",
        lambda: len(file_text(path).split()) >= parts,
    )
    return file_text(path).split()


def test_reap_kills_a_grandchild_that_left_the_session_and_lost_its_parent(
    process_launches: procguard.Launches, tmp_path: Path
) -> None:
    pids = tmp_path / "pids"
    code = (
        "import subprocess, sys\n"
        "g = subprocess.Popen(['sleep', '60'], start_new_session=True)\n"
        "open(sys.argv[1], 'w').write(str(g.pid))\n"
    )
    child = subprocess.Popen([sys.executable, "-I", "-c", code, str(pids)])
    grandchild = int(_wait_for_text(pids)[0])
    child.wait(timeout=10)  # the leader is gone: the grandchild is an orphan in its own session
    killed = process_launches.reap()
    assert grandchild in killed
    assert procguard.wait_gone(grandchild)
    process_launches.items.clear()


def test_reap_kills_a_background_job_of_a_shell_in_the_test_s_own_group(
    process_launches: procguard.Launches, tmp_path: Path
) -> None:
    pids = tmp_path / "pids"
    shell = subprocess.Popen(["sh", "-c", f"sleep 60 & echo $! > {pids}; wait"])
    job = int(_wait_for_text(pids)[0])
    killed = process_launches.reap()
    assert shell.pid in killed and job in killed
    assert procguard.wait_gone(job)
    process_launches.items.clear()


def _reap_finished_launch_with_reused_pid(
    process_launches: procguard.Launches, tmp_path: Path, *, expect_kill: bool = False
) -> tuple[list[int], int, int]:
    """Reap a finished launch whose pid now belongs to an unrelated live group leader.

    Returns ``(killed, other_pid, member_pid)``. The unrelated leader and its member are cleaned
    up here by exact pid and start time.
    """
    fresh = procguard.Launches()  # built before the unrelated process exists
    pids = tmp_path / "member"
    other = subprocess.Popen(
        ["sh", "-c", f"sleep 60 & echo $! > {pids}; wait"], start_new_session=True
    )
    member = 0
    member_start = 0
    other_start = 0
    try:
        member = int(_wait_for_text(pids)[0])
        st_other = procguard._stat(other.pid)
        st_member = procguard._stat(member)
        assert st_other is not None and st_member is not None
        other_start, member_start = st_other.start, st_member.start
        # These two belong to someone else: the sweep of unknown descendants must skip them, so the
        # only path that can touch them is the group-member kill that the start-time check guards.
        fresh.baseline |= {(other.pid, other_start), (member, member_start)}
        finished = SimpleNamespace(returncode=0, poll=lambda: 0, pid=other.pid)
        fresh.items.append(
            procguard.Launch(finished, other.pid, other.pid, st_other.sid, other_start - 1000)  # type: ignore[arg-type]
        )
        killed = fresh.reap()
        # Give a wrongful kill time to land. When none is expected the short wait can only turn a
        # real wrongful kill into a false pass (never a failure); when one is, wait for it fully.
        procguard.wait_gone(member, timeout=30.0 if expect_kill else 0.5)
        for pid in (member, other.pid):
            now = procguard._stat(pid)
            if now is None or now.state == "Z":
                killed.append(-pid)  # marks "no longer alive" for the caller
        return killed, other.pid, member
    finally:
        for pid, start in ((member, member_start), (other.pid, other_start)):
            if pid and start:
                procguard._kill_exact(pid, start)
        other.wait(timeout=10)
        process_launches.items.clear()


def test_a_finished_launch_whose_pid_is_now_someone_else_s_is_left_alone(
    process_launches: procguard.Launches, tmp_path: Path
) -> None:
    killed, _other_pid, _member = _reap_finished_launch_with_reused_pid(process_launches, tmp_path)
    assert killed == []  # nothing signalled, and neither -member nor -other_pid (both alive)


def test_without_the_start_time_check_the_same_reap_kills_the_unrelated_member(
    process_launches: procguard.Launches, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sensitivity: the test above would fail were ``_ours`` to trust a reused pid."""
    monkeypatch.setattr(procguard.Launches, "_ours", staticmethod(lambda item, alive: True))
    killed, _other_pid, member = _reap_finished_launch_with_reused_pid(
        process_launches, tmp_path, expect_kill=True
    )
    assert member in killed


def test_reap_leaves_a_zombie_child_owned_by_an_earlier_fixture_waitable(
    process_launches: procguard.Launches,
) -> None:
    owned = subprocess.Popen(["sh", "-c", "exit 7"])  # an owner older than the guarded test body

    def is_zombie() -> bool:
        st = procguard._stat(owned.pid)
        return st is not None and st.state == "Z"

    wait_until("the short-lived child to become a zombie", is_zombie)
    guard = procguard.Launches()  # installed after the child exists: it is in the baseline
    guard.reap()
    assert owned.wait(timeout=10) == 7  # the owner still sees the real status
    process_launches.items.clear()


def test_the_guard_never_signals_pid_one_or_itself() -> None:
    assert procguard._kill_exact(1, 0) is False
    assert procguard._kill_exact(os.getpid(), 0) is False


def test_stat_parsing_survives_a_non_utf8_comm_with_spaces_and_parens() -> None:
    fields = ["S", "10", "20", "30"] + ["0"] * 15 + ["777"]
    raw = b"123 (a b) \xff(x) " + " ".join(fields).encode()
    st = procguard._parse_stat(raw)
    assert (st.state, st.ppid, st.pgrp, st.sid, st.start) == ("S", 10, 20, 30, 777)
