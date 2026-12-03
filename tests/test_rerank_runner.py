"""The custom re-rank command runner (interface.md, Slot contract; issue #35).

Every command here is a small Python script started through the gateway. A script that leaves a
process behind writes its pid to a file named by an allowlisted variable; the test then checks that
exactly that pid is gone (never a search by name).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import DeadlineClock, file_text
from tests.test_rerank_input import RUN, build, cand
from ticket_queue import gateway
from ticket_queue.config_model import Rerank
from ticket_queue.rerank import runner
from ticket_queue.rerank.errors import DocumentError
from ticket_queue.rerank.runner import CommandFailure, run_command

SECRET_TEXT = "hunter2-ticket-body-must-stay-off-argv"

# Echoes the candidate keys back in reverse order: a valid output document.
OK_BODY = """
    import json, sys
    doc = json.load(sys.stdin)
    keys = [c["key"] for c in doc["candidates"]]
    keys.reverse()
    out = {"schema_version": 1, "run_id": doc["run_id"],
           "ranking": [{"key": k, "reason": "because"} for k in keys]}
    sys.stdout.write(json.dumps(out))
"""


def script(tmp_path: Path, body: str, name: str = "cmd.py") -> list[str]:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body))
    return [sys.executable, "-I", str(path)]


def cat(*parts: str) -> str:
    return "".join(textwrap.dedent(p) for p in parts)


def cfg(command: list[str], **over: Any) -> Rerank:
    over.setdefault("timeout", "60s")  # a ceiling for a hang; the deadline tests choose their own
    return Rerank(enabled=True, command=command, **over)


def doc2() -> dict[str, Any]:
    return build([cand("AB-1", description=SECRET_TEXT), cand("AB-2")])


def alive(pid: int) -> bool:
    # A killed orphan can linger as a zombie under the test's subreaper; that is dead.
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            state = fh.read().rsplit(b")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state not in (b"Z", b"X")


def wait_dead(pid: int) -> bool:
    end = time.monotonic() + 30
    while time.monotonic() < end:
        if not alive(pid):
            return True
        time.sleep(0.02)
    return not alive(pid)


def read_pids(path: Path) -> list[int]:
    return [int(x) for x in path.read_text().split()]


# -- the happy path ------------------------------------------------------------------------------


def test_a_valid_document_is_parsed(tmp_path: Path) -> None:
    result = run_command(cfg(script(tmp_path, OK_BODY)), doc2())
    assert [e.key for e in result.output.ranking] == ["AB-2", "AB-1"]
    assert result.output.skill_marker is None
    assert result.dropped == ()
    assert result.duration_ms >= 0


def test_the_input_document_arrives_on_stdin_with_the_run_id(tmp_path: Path) -> None:
    body = """
        import json, sys
        doc = json.load(sys.stdin)
        out = {"schema_version": 1, "run_id": doc["run_id"] + "x", "ranking": []}
        sys.stdout.write(json.dumps(out))
    """
    with pytest.raises(DocumentError) as exc:
        run_command(cfg(script(tmp_path, body)), doc2())
    assert exc.value.reason == "run_id_mismatch"


def test_the_log_fields_are_those_of_the_rerank_record(tmp_path: Path) -> None:
    ok = run_command(cfg(script(tmp_path, OK_BODY)), doc2())
    assert ok.log_fields() == {
        "outcome": "ok",
        "reason": None,
        "run_id": RUN,
        "duration_ms": ok.duration_ms,
        "candidates_dropped": 0,
    }
    with pytest.raises(CommandFailure) as exc:
        run_command(cfg(script(tmp_path, "import sys; sys.exit(3)")), doc2())
    fields = exc.value.log_fields()
    assert fields["outcome"] == "failed"
    assert fields["reason"] == "command_failed"
    assert fields["run_id"] == RUN


def test_a_failure_logs_the_count_the_caller_already_dropped(tmp_path: Path) -> None:
    with pytest.raises(CommandFailure) as exc:
        run_command(cfg(script(tmp_path, "import sys; sys.exit(3)")), doc2(), dropped=4)
    assert exc.value.log_fields()["candidates_dropped"] == 4
    assert exc.value.dropped == 4


# -- isolation: argv, environment, directory, process group ---------------------------------------


def test_ticket_text_is_never_in_argv_or_environment_and_the_world_is_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = tmp_path / "probe.json"
    monkeypatch.setenv("PROBE_PATH", str(probe))
    monkeypatch.setenv("ALLOWED_VAR", "allowed-value")
    monkeypatch.setenv("SECRET_TOKEN", "do-not-pass")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    body = cat(
        """
        import json, os, sys
        probe = os.environ["PROBE_PATH"]
        with open(probe, "w") as fh:
            json.dump({"argv": sys.argv, "env": dict(os.environ), "cwd": os.getcwd(),
                       "listing": os.listdir("."), "mode": os.stat(".").st_mode & 0o777,
                       "pgrp": os.getpgrp(), "sid": os.getsid(0)},
                      fh)
        """,
        OK_BODY,
    )
    command = [*script(tmp_path, body), "--flag", "$(touch pwned)", "a;b"]
    result = run_command(cfg(command, env_allowlist=["PATH", "PROBE_PATH", "ALLOWED_VAR"]), doc2())
    seen = json.loads(probe.read_text())
    assert [e.key for e in result.output.ranking] == ["AB-2", "AB-1"]
    blob = json.dumps(seen["argv"]) + json.dumps(seen["env"])
    assert SECRET_TEXT not in blob
    assert RUN not in blob
    assert seen["argv"][-3:] == ["--flag", "$(touch pwned)", "a;b"]  # literal, no shell
    assert not (Path(seen["cwd"]) / "pwned").exists()
    assert set(seen["env"]) == {"PATH", "HOME", "LC_ALL", "PROBE_PATH", "ALLOWED_VAR"}
    assert seen["env"]["LC_ALL"] == "C"
    assert seen["env"]["ALLOWED_VAR"] == "allowed-value"
    assert seen["listing"] == []
    assert seen["mode"] == 0o700
    assert Path(seen["cwd"]) != Path.cwd()
    assert not Path(seen["cwd"]).exists()  # removed afterwards
    assert seen["pgrp"] == seen["sid"] != os.getpgrp()  # its own session and group


def test_an_allowlisted_name_that_is_unset_is_simply_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = tmp_path / "env.json"
    monkeypatch.setenv("PROBE_PATH", str(probe))
    monkeypatch.delenv("NOT_SET_ANYWHERE", raising=False)
    body = (
        'import json, os\njson.dump(dict(os.environ), open(os.environ["PROBE_PATH"], "w"))\n'
        + textwrap.dedent(OK_BODY)
    )
    run_command(
        cfg(script(tmp_path, body), env_allowlist=["PROBE_PATH", "NOT_SET_ANYWHERE"]), doc2()
    )
    assert "NOT_SET_ANYWHERE" not in json.loads(probe.read_text())


def test_an_allowlist_cannot_override_lc_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = tmp_path / "env.json"
    monkeypatch.setenv("PROBE_PATH", str(probe))
    monkeypatch.setenv("LC_ALL", "fr_FR.UTF-8")
    body = (
        'import json, os\njson.dump(dict(os.environ), open(os.environ["PROBE_PATH"], "w"))\n'
        + textwrap.dedent(OK_BODY)
    )
    run_command(cfg(script(tmp_path, body), env_allowlist=["PROBE_PATH", "LC_ALL"]), doc2())
    assert json.loads(probe.read_text())["LC_ALL"] == "C"


def test_the_directory_is_removed_even_when_the_command_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = tmp_path / "cwd.txt"
    monkeypatch.setenv("PROBE_PATH", str(probe))
    body = """
        import os, sys
        open(os.environ["PROBE_PATH"], "w").write(os.getcwd())
        open("junk", "w").write("x")
        sys.exit(1)
    """
    with pytest.raises(CommandFailure):
        run_command(cfg(script(tmp_path, body), env_allowlist=["PROBE_PATH"]), doc2())
    assert not Path(probe.read_text()).exists()


# -- failures and their reasons -------------------------------------------------------------------


def test_a_non_zero_exit_is_command_failed_with_sanitized_stderr(tmp_path: Path) -> None:
    body = """
        import sys
        sys.stderr.write("boom \\x1b[31mred\\x1b[0m\\n")
        sys.stdout.write("{}")
        sys.exit(7)
    """
    with pytest.raises(CommandFailure) as exc:
        run_command(cfg(script(tmp_path, body)), doc2())
    assert exc.value.reason == "command_failed"
    assert exc.value.exit_code == 7
    assert "\x1b" not in exc.value.stderr
    assert "<U+001B>" in exc.value.stderr
    assert "\x1b" not in str(exc.value)


def test_a_valid_document_with_a_non_zero_exit_is_still_a_failure(tmp_path: Path) -> None:
    body = OK_BODY + "\nimport sys\nsys.exit(1)\n"
    with pytest.raises(CommandFailure) as exc:
        run_command(cfg(script(tmp_path, body)), doc2())
    assert exc.value.reason == "command_failed"


def test_a_command_killed_by_a_signal_is_command_failed(tmp_path: Path) -> None:
    body = "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n"
    with pytest.raises(CommandFailure) as exc:
        run_command(cfg(script(tmp_path, body)), doc2())
    assert exc.value.reason == "command_failed"
    assert exc.value.exit_code is not None and exc.value.exit_code < 0


def test_a_missing_program_is_command_failed(tmp_path: Path) -> None:
    with pytest.raises(CommandFailure) as exc:
        run_command(cfg([str(tmp_path / "nope")]), doc2())
    assert exc.value.reason == "command_failed"


def test_a_huge_allowlisted_variable_is_command_failed_not_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HUGE", "x" * (4 * 1024 * 1024))
    with pytest.raises(CommandFailure) as exc:
        run_command(cfg(script(tmp_path, OK_BODY), env_allowlist=["PATH", "HUGE"]), doc2())
    assert exc.value.reason == "command_failed"


def test_a_hang_is_a_deadline_and_the_whole_group_dies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pids = tmp_path / "pids"
    monkeypatch.setenv("PID_FILE", str(pids))
    body = """
        import os, subprocess, sys, time
        g = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"])
        open(os.environ["PID_FILE"], "w").write(f"{os.getpid()} {g.pid}")
        time.sleep(60)
    """
    # The deadline clock starts when both pids are recorded (see DeadlineClock): a slow start
    # of the interpreter cannot expire it before the group exists.
    monkeypatch.setattr(gateway, "time", DeadlineClock(lambda: len(file_text(pids).split()) == 2))
    with pytest.raises(CommandFailure) as exc:
        run_command(cfg(script(tmp_path, body), timeout="5s", env_allowlist=["PID_FILE"]), doc2())
    assert exc.value.reason == "deadline"
    leader, grandchild = read_pids(pids)
    assert wait_dead(leader) and wait_dead(grandchild)


def test_a_command_that_ignores_sigterm_is_still_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pids = tmp_path / "pids"
    monkeypatch.setenv("PID_FILE", str(pids))
    body = """
        import os, signal, time
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        open(os.environ["PID_FILE"], "w").write(str(os.getpid()))
        while True:
            time.sleep(0.05)
    """
    monkeypatch.setattr(gateway, "time", DeadlineClock(lambda: file_text(pids) != ""))
    with pytest.raises(CommandFailure) as exc:
        run_command(cfg(script(tmp_path, body), timeout="5s", env_allowlist=["PID_FILE"]), doc2())
    assert exc.value.reason == "deadline"
    assert wait_dead(read_pids(pids)[0])


def test_output_one_byte_over_the_cap_is_output_invalid(tmp_path: Path) -> None:
    body = f"import sys\nsys.stdout.write('x' * {runner.STDOUT_CAP + 1})\n"
    with pytest.raises(CommandFailure) as exc:
        run_command(cfg(script(tmp_path, body)), doc2())
    assert exc.value.reason == "output_invalid"


def test_an_endless_stdout_flood_is_stopped_and_the_group_dies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pids = tmp_path / "pids"
    monkeypatch.setenv("PID_FILE", str(pids))
    body = """
        import os, sys
        open(os.environ["PID_FILE"], "w").write(str(os.getpid()))
        chunk = b"y" * 65536
        while True:
            os.write(1, chunk)
    """
    with pytest.raises(CommandFailure) as exc:
        run_command(cfg(script(tmp_path, body), timeout="60s", env_allowlist=["PID_FILE"]), doc2())
    # killed by the cap, not left to run on: a flood left running would end as a "deadline" at 60 s
    assert exc.value.reason == "output_invalid"
    assert wait_dead(read_pids(pids)[0])


def test_an_endless_stderr_flood_is_stopped_and_what_is_kept_is_4_kib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pids = tmp_path / "pids"
    monkeypatch.setenv("PID_FILE", str(pids))
    body = """
        import os
        open(os.environ["PID_FILE"], "w").write(str(os.getpid()))
        chunk = b"e" * 65536
        while True:
            os.write(2, chunk)
    """
    with pytest.raises(CommandFailure) as exc:
        run_command(cfg(script(tmp_path, body), env_allowlist=["PID_FILE"]), doc2())
    assert exc.value.reason == "output_invalid"
    assert "combined output cap" in str(exc.value)
    assert len(exc.value.stderr) <= runner.STDERR_CAP
    assert wait_dead(read_pids(pids)[0])


def test_chatty_stderr_alongside_a_valid_document_is_kept_to_4_kib(tmp_path: Path) -> None:
    body = "import sys\nsys.stderr.write('w' * 20000)\n" + textwrap.dedent(OK_BODY)
    result = run_command(cfg(script(tmp_path, body)), doc2())
    assert result.stderr == "w" * runner.STDERR_CAP


def test_printing_a_skill_marker_is_marker_mismatch(tmp_path: Path) -> None:
    body = """
        import json, sys
        doc = json.load(sys.stdin)
        keys = [c["key"] for c in doc["candidates"]]
        out = {"schema_version": 1, "run_id": doc["run_id"], "skill_marker": "ticket-queue.rank",
               "ranking": [{"key": k, "reason": "r"} for k in keys]}
        sys.stdout.write(json.dumps(out))
    """
    with pytest.raises(DocumentError) as exc:
        run_command(cfg(script(tmp_path, body)), doc2())
    assert exc.value.reason == "marker_mismatch"


@pytest.mark.parametrize(
    "emit",
    [
        "sys.stdout.buffer.write(b'\\xff\\xfe{}')",
        'sys.stdout.buffer.write(b\'{"a": "\\xed\\xa0\\x80"}\')',
        "sys.stdout.write('not json')",
        "pass",
    ],
)
def test_non_utf8_malformed_or_empty_output_is_output_invalid(tmp_path: Path, emit: str) -> None:
    with pytest.raises(DocumentError) as exc:
        run_command(cfg(script(tmp_path, f"import sys\n{emit}\n")), doc2())
    assert exc.value.reason == "output_invalid"


def test_wrong_keys_is_keys_mismatch(tmp_path: Path) -> None:
    body = """
        import json, sys
        doc = json.load(sys.stdin)
        out = {"schema_version": 1, "run_id": doc["run_id"],
               "ranking": [{"key": "ZZ-9", "reason": "r"}]}
        sys.stdout.write(json.dumps(out))
    """
    with pytest.raises(DocumentError) as exc:
        run_command(cfg(script(tmp_path, body)), doc2())
    assert exc.value.reason == "keys_mismatch"


# -- stdin handling ------------------------------------------------------------------------------


def big_doc() -> dict[str, Any]:
    cands = [cand(f"AB-{i}", description="d" * 1000) for i in range(1, 31)]
    return build(cands)


def test_a_command_that_closes_stdin_without_reading_it_is_not_a_hang(tmp_path: Path) -> None:
    body = """
        import os, sys
        os.close(0)
        sys.stdout.write("not a document")
    """
    with pytest.raises(DocumentError) as exc:
        run_command(cfg(script(tmp_path, body), timeout="60s"), big_doc())
    assert exc.value.reason == "output_invalid"  # a hang would end as a "deadline" instead


def test_large_input_is_written_while_output_is_read(tmp_path: Path) -> None:
    # The command prints a full document first and only then drains stdin: both pipes carry more
    # than a pipe buffer, so a writer that waits for the child to finish reading would deadlock.
    body = """
        import json, sys
        raw = sys.stdin.buffer.read(1)
        out = {"schema_version": 1, "run_id": "0123456789abcdef0123456789abcdef",
               "ranking": [], "excluded": []}
        sys.stderr.write("s" * 30000)
        sys.stderr.flush()
        rest = sys.stdin.buffer.read()
        doc = json.loads(raw + rest)
        out["ranking"] = [{"key": c["key"], "reason": "r"} for c in doc["candidates"]]
        sys.stdout.write(json.dumps(out))
    """
    doc = big_doc()
    result = run_command(cfg(script(tmp_path, body)), doc)
    assert len(result.output.ranking) == len(doc["candidates"]) - len(result.dropped)


def test_dropped_candidates_are_reported_and_not_expected_back(tmp_path: Path) -> None:
    doc = build([cand(f"AB-{i}", description="é" * 1000) for i in range(1, 31)])
    result = run_command(cfg(script(tmp_path, OK_BODY)), doc)
    given = {c["key"] for c in doc["candidates"]} - set(result.dropped)
    assert {e.key for e in result.output.ranking} == given
    assert result.log_fields()["candidates_dropped"] == len(result.dropped)


def test_a_document_of_exactly_the_stdout_cap_is_accepted(tmp_path: Path) -> None:
    body = """
        import json, sys
        doc = json.load(sys.stdin)
        out = {"schema_version": 1, "run_id": doc["run_id"],
               "ranking": [{"key": c["key"], "reason": "r"} for c in doc["candidates"]]}
        text = json.dumps(out)
        sys.stdout.write(text + " " * (CAP - len(text)))
    """.replace("CAP", str(runner.STDOUT_CAP))
    result = run_command(cfg(script(tmp_path, body)), doc2())
    assert len(result.output.ranking) == 2


def test_80_kib_of_stderr_with_a_valid_document_succeeds_with_4_kib_kept(tmp_path: Path) -> None:
    body = "import sys\nsys.stderr.write('w' * 80000)\n" + textwrap.dedent(OK_BODY)
    result = run_command(cfg(script(tmp_path, body)), doc2())
    assert result.stderr == "w" * runner.STDERR_CAP


def test_an_oversized_goals_document_is_input_invalid_and_never_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kw: Any) -> Any:
        raise AssertionError("the gateway must not be called")

    monkeypatch.setattr(gateway, "run", boom)
    doc = build([cand("AB-1")], goals="\U0001f600" * 1400)
    with pytest.raises(DocumentError) as exc:
        run_command(cfg(script(tmp_path, OK_BODY)), doc)
    assert exc.value.reason == "input_invalid"


def test_a_non_positive_timeout_is_command_failed_and_never_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kw: Any) -> Any:
        raise AssertionError("the gateway must not be called")

    monkeypatch.setattr(gateway, "run", boom)
    with pytest.raises(CommandFailure) as exc:
        run_command(cfg(script(tmp_path, OK_BODY), timeout="0s"), doc2())
    assert exc.value.reason == "command_failed"
    assert "rerank.timeout must be positive" in str(exc.value)


def test_a_directory_the_command_made_unreadable_is_still_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = tmp_path / "cwd.txt"
    monkeypatch.setenv("PROBE_PATH", str(probe))
    body = cat(
        """
        import os
        open(os.environ["PROBE_PATH"], "w").write(os.getcwd())
        os.mkdir("sub")
        open("sub/f", "w").write("x")
        os.chmod("sub", 0)
        """,
        OK_BODY,
    )
    run_command(cfg(script(tmp_path, body), env_allowlist=["PROBE_PATH"]), doc2())
    assert not Path(probe.read_text()).exists()


def test_a_private_directory_that_cannot_be_made_is_command_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*args: Any, **kw: Any) -> str:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(tempfile, "mkdtemp", full)
    with pytest.raises(CommandFailure) as exc:
        run_command(cfg(script(tmp_path, OK_BODY)), doc2())
    assert exc.value.reason == "command_failed"


# -- processes that outlive the leader -----------------------------------------------------------


def test_a_child_that_outlives_the_leader_is_killed_and_the_output_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pids = tmp_path / "pids"
    monkeypatch.setenv("PID_FILE", str(pids))
    body = cat(
        """
        import os, subprocess, sys
        g = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"])
        open(os.environ["PID_FILE"], "w").write(str(g.pid))
        """,
        OK_BODY,
    )
    result = run_command(cfg(script(tmp_path, body), env_allowlist=["PID_FILE"]), doc2())
    assert [e.key for e in result.output.ranking] == ["AB-2", "AB-1"]
    assert wait_dead(read_pids(pids)[0])


# -- plumbing ------------------------------------------------------------------------------------


def test_it_runs_through_the_gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    real = gateway.run

    def spy(argv: Any, **kw: Any) -> Any:
        seen.update(kw)
        seen["argv"] = list(argv)
        return real(argv, **kw)

    monkeypatch.setattr(gateway, "run", spy)
    command = script(tmp_path, OK_BODY)
    run_command(cfg(command, timeout="7s"), doc2())
    assert seen["argv"] == command
    assert seen["timeout"] == 7.0
    assert seen["cwd"] is not None
    assert set(seen["env"]) <= {"PATH", "HOME", "LC_ALL"}


def test_without_a_command_it_is_refused() -> None:
    with pytest.raises(ValueError, match="command"):
        run_command(Rerank(enabled=True), doc2())


def test_remove_tree_never_chmods_the_parent_of_a_locked_workdir(tmp_path: Path) -> None:
    parent = tmp_path / "tmpdir"
    parent.mkdir()
    parent.chmod(0o755)
    workdir = parent / "work"
    workdir.mkdir()
    workdir.chmod(0)  # what `chmod 0 .` in the command leaves behind
    runner._remove_tree(str(workdir))
    assert not workdir.exists()
    assert parent.stat().st_mode & 0o777 == 0o755
