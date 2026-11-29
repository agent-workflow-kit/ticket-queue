"""The gateway: the one place child processes start (docs/interface.md, Refresh)."""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

from tests.fakes import FakeBins
from tests.procguard import Launches, wait_gone
from tests.untrusted import CANARY, assert_no_ticket_text, record_gateway
from ticket_queue import gateway
from ticket_queue.exitcodes import TqError

PY = sys.executable


def py(code: str) -> list[str]:
    return [PY, "-I", "-c", code]


# --- argv, env, text ---------------------------------------------------------------------


@pytest.mark.parametrize("argv", ["ticketctl get A-1", [], [""], ["a\0b"], [b"x"], [1]])
def test_bad_argv_is_refused_before_anything_starts(
    argv: object, process_launches: Launches
) -> None:
    with pytest.raises(ValueError):
        gateway.run(argv)  # type: ignore[arg-type]
    assert process_launches.items == []


def test_bad_env_is_refused() -> None:
    for env in ({"A=B": "x"}, {"A": "x\0"}, {"": "x"}):
        with pytest.raises(ValueError):
            gateway.run(py("pass"), env=env)


def test_no_shell_metacharacters_are_interpreted(tmp_path: Path) -> None:
    marker = tmp_path / "pwned"
    done = gateway.run(py("import sys; print(sys.argv[1])") + [f"; touch {marker}; $(id)"])
    assert not marker.exists()
    assert done.stdout.startswith("; touch")


def test_output_is_utf8_with_surrogateescape_whatever_the_locale() -> None:
    code = "import sys; sys.stdout.buffer.write('é☃'.encode() + b'\\xff\\n')"
    done = gateway.run(py(code), env={**gateway.base_env(), "LC_ALL": "C"})
    assert done.stdout == "é☃\udcff\n"
    assert done.stdout.encode("utf-8", "surrogateescape") == "é☃".encode() + b"\xff\n"


def test_stdin_is_utf8_and_large_input_does_not_deadlock() -> None:
    big = ("é" * 400_000) + "\udcff"
    code = "import sys; d=sys.stdin.buffer.read(); sys.stdout.buffer.write(d)"
    done = gateway.run(py(code), stdin=big, timeout=30)
    assert done.stdout == big


def test_unencodable_stdin_is_a_value_error() -> None:
    with pytest.raises(ValueError):
        gateway.run(py("pass"), stdin="\ud800")


def test_no_stdin_gives_the_child_dev_null() -> None:
    done = gateway.run(py("import sys; print(repr(sys.stdin.read()))"))
    assert done.stdout.strip() == "''"


def test_child_exit_code_and_stderr_are_returned() -> None:
    done = gateway.run(py("import sys; sys.stderr.write('bad'); sys.exit(7)"))
    assert (done.returncode, done.stderr) == (7, "bad")


def test_default_environment_is_never_the_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SECRET_TOKEN", "hunter2")
    monkeypatch.setenv("TICKET_QUEUE_X", "1")
    done = gateway.run(py("import os, json; print(json.dumps(dict(os.environ)))"))
    env = json.loads(done.stdout)
    assert "SECRET_TOKEN" not in env and "TICKET_QUEUE_X" not in env
    assert env["LC_ALL"] == "C" and env["HOME"] == os.environ["HOME"]


def test_ticketctl_env_is_the_allowlist_plus_ticketctl_names_and_pass_env() -> None:
    environ = {
        "PATH": "/p",
        "HOME": "/h",
        "XDG_CONFIG_HOME": "/c",
        "XDG_STATE_HOME": "/s",
        "LC_ALL": "en_US.UTF-8",
        "TICKETCTL_CONFIG": "x",
        "TOKEN_A": "a",
        "TOKEN_B": "b",
        "ANTHROPIC_API_KEY": "k",
        "TICKET_QUEUE_Y": "y",
        "LANG": "x",
    }
    env = gateway.ticketctl_env(["TOKEN_A", "MISSING"], environ)
    assert env == {
        "PATH": "/p",
        "HOME": "/h",
        "XDG_CONFIG_HOME": "/c",
        "XDG_STATE_HOME": "/s",
        "LC_ALL": "C",
        "TICKETCTL_CONFIG": "x",
        "TOKEN_A": "a",
    }


def test_claude_session_env_never_carries_ticketctl_names() -> None:
    environ = {
        "PATH": "/p",
        "HOME": "/h",
        "TICKETCTL_CONFIG": "x",
        "TOKEN_A": "a",
        "ANTHROPIC_API_KEY": "k",
    }
    env = gateway.claude_session_env(["ANTHROPIC_API_KEY"], environ)
    assert env == {"PATH": "/p", "HOME": "/h", "LC_ALL": "C", "ANTHROPIC_API_KEY": "k"}


@pytest.mark.parametrize("name", ["", "A=B", "1A", "A B", "A\0", "x" * 129])
def test_pass_env_names_are_validated(name: str) -> None:
    with pytest.raises(ValueError):
        gateway.ticketctl_env([name], {})
    with pytest.raises(ValueError):
        gateway.claude_session_env([name], {})


# --- deadline, output cap, process groups ------------------------------------------------

GRANDCHILD = """
import os, subprocess, sys, time
g = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'])
open(sys.argv[1], 'w').write(f'{os.getpid()} {g.pid}')
time.sleep(60)
"""


def test_deadline_kills_the_whole_process_group_and_reports_deadline(tmp_path: Path) -> None:
    pids = tmp_path / "pids"
    with pytest.raises(gateway.DeadlineExceeded) as info:
        gateway.run([PY, "-I", "-c", GRANDCHILD, str(pids)], timeout=1.0, term_grace=0.2)
    leader, grandchild = (int(p) for p in pids.read_text().split())
    assert wait_gone(leader) and wait_gone(grandchild)
    assert info.value.timeout == 1.0


def test_a_child_that_ignores_sigterm_is_killed_after_the_grace() -> None:
    code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    with pytest.raises(gateway.DeadlineExceeded):
        gateway.run(py(code), timeout=0.5, term_grace=0.3)


def test_output_over_the_cap_kills_the_group_and_keeps_partial_output(tmp_path: Path) -> None:
    pids = tmp_path / "pids"
    code = (
        "import os, subprocess, sys, time\n"
        "g = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'])\n"
        "open(sys.argv[1], 'w').write(str(g.pid))\n"
        "while True:\n    sys.stdout.buffer.write(b'x' * 65536); sys.stdout.buffer.flush()\n"
    )
    with pytest.raises(gateway.OutputTooLarge) as info:
        gateway.run([PY, "-I", "-c", code, str(pids)], max_output=200_000, timeout=30)
    assert wait_gone(int(pids.read_text()))
    assert 200_000 < len(info.value.stdout) < 200_000 + 1_000_000


def test_stderr_counts_against_the_cap() -> None:
    code = "import sys\nwhile True:\n    sys.stderr.write('e' * 65536); sys.stderr.flush()"
    with pytest.raises(gateway.OutputTooLarge):
        gateway.run(py(code), max_output=100_000, timeout=30)


def test_the_limits_are_the_documented_ones() -> None:
    assert gateway.DEFAULT_TIMEOUT == 300
    assert gateway.MAX_OUTPUT == 64 * 1024 * 1024


def test_an_orphan_holding_the_pipe_open_is_killed_and_output_returned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "DRAIN_GRACE", 0.3)
    pids = tmp_path / "pid"
    code = (
        "import subprocess, sys\n"
        "g = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'])\n"
        "open(sys.argv[1], 'w').write(str(g.pid)); print('hello')\n"
    )
    done = gateway.run([PY, "-I", "-c", code, str(pids)], timeout=30)
    assert done.stdout == "hello\n" and done.returncode == 0
    assert wait_gone(int(pids.read_text()))


def test_a_child_that_closes_its_pipes_but_keeps_running_hits_the_deadline() -> None:
    code = "import os, time; os.close(1); os.close(2); time.sleep(60)"
    with pytest.raises(gateway.DeadlineExceeded):
        gateway.run(py(code), timeout=0.5, term_grace=0.2)


def test_stop_tracked_kills_running_children_and_run_returns_the_signal_exit() -> None:
    started = threading.Event()

    def stopper() -> None:
        started.wait(10)
        threading.Event().wait(0.5)
        gateway.stop_tracked()

    thread = threading.Thread(target=stopper)
    thread.start()
    started.set()
    done = gateway.run(py("import time; time.sleep(60)"), timeout=30)
    thread.join()
    assert done.returncode == -9


def test_an_exception_while_waiting_kills_the_group(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_k: object) -> str | None:
        raise KeyboardInterrupt

    monkeypatch.setattr(gateway, "_communicate", boom)
    with pytest.raises(KeyboardInterrupt):
        gateway.run(py("import time; time.sleep(60)"))


# --- ticketctl and claude-session -------------------------------------------------------


def test_ticketctl_call_is_logged_with_the_scrubbed_environment(
    fakebin: FakeBins, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TICKETCTL_CONFIG", "/x")
    monkeypatch.setenv("JIRA_TOKEN", "t")
    monkeypatch.setenv("UNRELATED", "u")
    fakebin.scenario("ticketctl", tickets=[])
    result = gateway.ticketctl(
        ["--site", "main", "search", "--project", "ABC"], pass_env=["JIRA_TOKEN"]
    )
    assert result.returncode == 0 and result.data == {
        "tickets": [],
        "truncated": False,
        "next": None,
    }
    [call] = fakebin.invocations("ticketctl")
    assert call["argv"] == ["--json", "--site", "main", "search", "--project", "ABC"]
    env = call["env"]
    assert set(env) >= {"PATH", "HOME", "LC_ALL", "TICKETCTL_CONFIG", "JIRA_TOKEN"}
    assert "UNRELATED" not in env and env["LC_ALL"] == "C"


def test_ticketctl_config_flag_comes_before_the_subcommand(fakebin: FakeBins) -> None:
    gateway.ticketctl(["whoami"], config="/etc/tc.yaml")
    assert fakebin.argvs("ticketctl") == [["--json", "--config", "/etc/tc.yaml", "whoami"]]


def test_failure_envelope_is_a_result_with_lower_error(fakebin: FakeBins) -> None:
    result = gateway.ticketctl(["get", "ABC-9"])
    assert result.returncode == 10
    assert result.lower_error() == {
        "tool": "ticketctl",
        "exit": 10,
        "code": "not_found",
        "reason": None,
    }


def test_non_json_output_gives_no_data(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "ticketctl", responses=[{"match": ["whoami"], "stdout": "not json", "unchecked": True}]
    )
    result = gateway.ticketctl(["whoami"])
    assert result.data is None and result.error is None
    assert result.lower_error()["code"] is None


@pytest.mark.parametrize(
    "text",
    [
        '{"a": 1, "a": 2}',
        '{"a": NaN}',
        '{"a": Infinity}',
        "[1]",
        '{"a": 1} x',
        "",
        "null",
        "[" * 100_000 + "]" * 100_000,
        '{"a": ' + "9" * 5000 + "}",
    ],
)
def test_parse_json_object_is_strict(text: str) -> None:
    assert gateway.parse_json_object(text) is None


def test_parse_json_object_accepts_one_object() -> None:
    assert gateway.parse_json_object(' {"a": [1, {"b": null}]}\n') == {"a": [1, {"b": None}]}


def test_missing_ticketctl_is_tool_missing_exit_12_with_install_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(TqError) as info:
        gateway.ticketctl(["whoami"])
    err = info.value
    assert (err.code, err.exit_code) == ("tool_missing", 12)
    assert "uv tool install git+https://github.com/agent-workflow-kit/ticketctl" in err.message
    assert err.details["tool"] == "ticketctl"


def test_missing_claude_session_is_tool_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(TqError) as info:
        gateway.claude_session(["--version"])
    assert info.value.code == "tool_missing" and "--link-mode=copy" in info.value.message


def test_a_child_over_the_deadline_is_lower_failed_deadline(
    fakebin: FakeBins, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "TERM_GRACE", 0.2)
    fakebin.scenario("ticketctl", responses=[{"match": ["whoami"], "sleep": 30}])
    with pytest.raises(TqError) as info:
        gateway.ticketctl(["whoami"], timeout=1.0)
    err = info.value
    assert (err.code, err.reason, err.exit_code) == ("lower_failed", "deadline", 12)
    assert "TQ" not in err.message


def test_default_deadline_is_300_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[float | None] = []

    def spy(argv: list[str], **kw: object) -> object:
        seen.append(kw["timeout"])  # type: ignore[arg-type]
        raise gateway.DeadlineExceeded("x", argv0="ticketctl", timeout=300)

    monkeypatch.setattr(gateway, "run", spy)
    with pytest.raises(TqError):
        gateway.ticketctl(["whoami"])
    assert seen == [None]  # None means DEFAULT_TIMEOUT inside run


def test_output_flood_is_lower_failed_output_too_large(
    fakebin: FakeBins, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "MAX_OUTPUT", 100_000)
    fakebin.scenario("ticketctl", responses=[{"match": ["whoami"], "flood_bytes": 2_000_000}])
    with pytest.raises(TqError) as info:
        gateway.ticketctl(["whoami"], timeout=30)
    assert (info.value.code, info.value.reason) == ("lower_failed", "output_too_large")


def test_claude_session_call_uses_its_own_environment(
    fakebin: FakeBins, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TICKETCTL_CONFIG", "/x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    result = gateway.claude_session(["--version"], pass_env=["ANTHROPIC_API_KEY"])
    assert result.stdout.startswith("claude-session ") and result.data is None
    [call] = fakebin.invocations("claude-session")
    assert "TICKETCTL_CONFIG" not in call["env"] and call["env"]["ANTHROPIC_API_KEY"] == "k"


def test_ticket_text_in_stdin_never_reaches_argv_or_env(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = record_gateway(monkeypatch)
    rec.stdout = '{"tickets": [], "errors": []}'
    gateway.ticketctl(["get", "ABC-1"], stdin=f"title {CANARY}")
    gateway.claude_session(["start", "--json"], stdin=f"title {CANARY}")
    assert [c.stdin for c in rec.calls] == [f"title {CANARY}"] * 2
    assert_no_ticket_text(CANARY, rec)
