"""``validate --probe``: one real re-rank of the sample with no effect on durable state (#38).

Everything runs against the fake claude-session and scripted custom commands, in an isolated HOME
and state directory (see conftest); no billed session, no real crontab. Processes the tests start
are waited for or killed by their own recorded pid.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.bundledhelpers import agent, calls, fake_sessions, rig, tmp_entries
from tests.cmdhelpers import run_json
from tests.fakes import FakeBins
from tests.helpers import ROOT, clean_env, validate_against
from tests.refreshhelpers import log_records, rows
from tests.rerankhelpers import config, seed_three
from ticket_queue import probe, statedir


def probe_run(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> tuple[int, dict[str, Any], dict[str, dict[str, Any]]]:
    code, body = run_json(capsys, cfg, "validate", "--probe")
    validate_against("cli/validate.json", body)
    return code, body, {c["name"]: c for c in body["checks"]}


@pytest.fixture(autouse=True)
def _fakes(fakebin: FakeBins) -> FakeBins:
    """Every test here runs ``validate``, which calls ticketctl and claude-session: fakes only."""
    return fakebin


@pytest.fixture
def probe_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A private TMPDIR, so a test can see that the probe leaves nothing in it."""
    target = tmp_path / "tmpdir"
    target.mkdir()
    monkeypatch.setenv("TMPDIR", str(target))
    monkeypatch.setattr("tempfile.tempdir", None)
    return target


# --- the sample -------------------------------------------------------------------------------


def test_sample_input_matches_the_input_schema_and_fits() -> None:
    from ticket_queue.rerank.input_doc import fit_input, render_candidates_md

    doc = probe.sample_input("0123456789abcdef0123456789abcdef")
    validate_against("rerank-input.json", doc)
    assert [c["key"] for c in doc["candidates"]] == ["PROBE-1", "PROBE-2", "PROBE-3"]
    fitted, dropped = fit_input(doc)
    assert dropped == [] and fitted == doc
    render_candidates_md(doc)


# --- a custom command -------------------------------------------------------------------------


def recorder(tmp_path: Path, tail: str = "") -> str:
    """A command body that records its stdin and then prints a valid reversed ranking."""
    return f"""
    import json, sys
    raw = sys.stdin.read()
    open({str(tmp_path / "stdin.json")!r}, "w").write(raw)
    doc = json.loads(raw)
    keys = [c["key"] for c in doc["candidates"]][::-1]
    {tail}
    print(json.dumps({{"schema_version": 1, "run_id": doc["run_id"],
                      "ranking": [{{"key": k, "reason": "r"}} for k in keys]}}))
    """


def test_command_probe_ok_runs_on_the_sample(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path, recorder(tmp_path))
    code, body, checks = probe_run(capsys, cfg)
    assert code == 0 and body["ok"] is True
    p = body["probe"]
    assert p["probe_ok"] is True and p["sandbox_active"] is None and p["cost_usd"] is None
    assert p["reason"] is None and isinstance(p["duration_ms"], int)
    assert checks["probe"]["ok"] is True
    doc = json.loads((tmp_path / "stdin.json").read_text())
    assert [c["key"] for c in doc["candidates"]] == ["PROBE-1", "PROBE-2", "PROBE-3"]
    assert doc["board"] == "probe"
    assert not any(w["code"] == "sandbox_inactive" for w in body["warnings"])


def test_without_probe_no_probe_is_made(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = config(tmp_path, recorder(tmp_path))
    code, body = run_json(capsys, cfg, "validate")
    assert (
        code == 0 and body["probe"] is None and "probe" not in {c["name"] for c in body["checks"]}
    )
    assert not (tmp_path / "stdin.json").exists()


FAILURES = {
    "exit": ("import sys\nsys.stdin.read()\nsys.exit(3)", "command_failed"),
    "garbage": ("print('not json')", "output_invalid"),
    "flood": ("import sys\nsys.stdout.write('x' * 400000)", "output_invalid"),
    "empty": ("pass", "output_invalid"),
    "marker": (
        "import json,sys\nd=json.load(sys.stdin)\n"
        "print(json.dumps({'schema_version':1,'run_id':d['run_id'],'ranking':"
        "[{'key':c['key'],'reason':'r'} for c in d['candidates']],'skill_marker':'m'}))",
        "marker_mismatch",
    ),
    "run_id": (
        "import json,sys\nd=json.load(sys.stdin)\n"
        "print(json.dumps({'schema_version':1,'run_id':'0'*32,'ranking':"
        "[{'key':c['key'],'reason':'r'} for c in d['candidates']]}))",
        "run_id_mismatch",
    ),
    "keys": (
        "import json,sys\nd=json.load(sys.stdin)\n"
        "print(json.dumps({'schema_version':1,'run_id':d['run_id'],'ranking':"
        "[{'key':'PROBE-1','reason':'r'}]}))",
        "keys_mismatch",
    ),
}


@pytest.mark.parametrize("name", sorted(FAILURES))
def test_command_probe_reports_each_failure_reason(
    name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body_src, reason = FAILURES[name]
    cfg = config(tmp_path, body_src)
    code, body, checks = probe_run(capsys, cfg)
    assert code == 12 and body["ok"] is False
    assert body["probe"]["probe_ok"] is False and body["probe"]["reason"] == reason
    assert body["probe"]["sandbox_active"] is None and body["probe"]["cost_usd"] is None
    assert checks["probe"]["ok"] is False and reason in checks["probe"]["message"]


def test_a_hanging_command_is_a_deadline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pidfile = tmp_path / "pid"
    src = f"import os,time\nopen({str(pidfile)!r},'w').write(str(os.getpid()))\ntime.sleep(300)"
    cfg = config(tmp_path, src, timeout="1s")
    code, body, _ = probe_run(capsys, cfg)
    assert code == 12 and body["probe"]["reason"] == "deadline"
    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)  # the group was killed


def test_a_zero_timeout_never_starts_the_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path, recorder(tmp_path), timeout="0s")
    code, body, _ = probe_run(capsys, cfg)
    assert code == 12 and body["probe"]["reason"] == "command_failed"
    assert not (tmp_path / "stdin.json").exists()


def test_a_missing_command_tool_is_command_failed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path, None, command=["/nonexistent/tq-probe-tool"])
    code, body, _ = probe_run(capsys, cfg)
    assert code == 12 and body["probe"]["reason"] == "command_failed"


def test_a_command_that_leaves_a_child_holding_the_pipes_is_killed_with_its_group(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pidfile = tmp_path / "child"
    tail = (
        "import subprocess\n"
        f"c = subprocess.Popen(['sleep','300'])\nopen({str(pidfile)!r},'w').write(str(c.pid))"
    )
    cfg = config(tmp_path, recorder(tmp_path, tail.replace("\n", "\n    ")), timeout="5s")
    code, body, _ = probe_run(capsys, cfg)
    assert body["probe"]["probe_ok"] is True  # the output was valid; the group kill ended it
    pid = int(pidfile.read_text())
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return
    assert state == "Z"  # killed with its group, only waiting to be reaped by its parent


def test_hostile_stderr_is_sanitized_in_the_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = (
        "import sys\nsys.stderr.write('\\x1b[31mred\\x1b]0;title\\x07 \\u202eevil\\r\\nsecond')\n"
        "sys.exit(1)"
    )
    cfg = config(tmp_path, src)
    code, out = _raw(capsys, cfg)
    assert code == 12
    message = json.loads(out)["checks"][-1]["message"]
    assert "\x1b" not in message and "\x07" not in message and "‮" not in message
    assert "\n" not in message and "second" not in message


def _raw(capsys: pytest.CaptureFixture[str], cfg: Path) -> tuple[int, str]:
    from tests.cmdhelpers import run

    code, out, _ = run(capsys, cfg, "validate", "--probe", "--json")
    return code, out


def test_probe_text_output_names_the_probe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.cmdhelpers import run

    cfg = config(tmp_path, recorder(tmp_path))
    code, out, _ = run(capsys, cfg, "validate", "--probe")
    assert code == 0 and "ok   probe" in out


# --- no state change --------------------------------------------------------------------------


def snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    } | {f"{p.relative_to(root)}/": b"" for p in sorted(root.rglob("*")) if p.is_dir()}


def counts() -> list[Any]:
    return [
        rows("SELECT count(*) FROM rerank_runs"),
        rows("SELECT count(*) FROM rerank_results"),
        rows("SELECT count(*) FROM leases"),
        rows("SELECT count(*) FROM events"),
    ]


def test_a_command_probe_changes_no_durable_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], probe_tmp: Path
) -> None:
    cfg = config(tmp_path, recorder(tmp_path), extra="")
    seed_three()
    run_json(capsys, cfg, "validate")  # settles whatever a plain validate touches
    before = snapshot(statedir.state_directory())
    before_counts = counts()
    code, body, _ = probe_run(capsys, cfg)
    assert code == 0 and body["probe"]["probe_ok"] is True
    assert snapshot(statedir.state_directory()) == before
    assert counts() == before_counts == [[(0,)], [(0,)], [(0,)], [(0,)]]
    assert [r for r in log_records() if r["event"].startswith("rerank")] == []
    assert list(probe_tmp.iterdir()) == []


def test_a_failed_probe_changes_no_durable_state_either(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path, "import sys\nsys.exit(2)")
    seed_three()
    run_json(capsys, cfg, "validate")
    before = snapshot(statedir.state_directory())
    code, _, _ = probe_run(capsys, cfg)
    assert code == 12
    assert snapshot(statedir.state_directory()) == before
    assert counts() == [[(0,)], [(0,)], [(0,)], [(0,)]]  # no start, no backoff, no post-rerank


def test_hidden_tickets_do_not_change_the_probe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.readhelpers import seed_ok

    cfg = config(tmp_path, recorder(tmp_path), extra="hidden:\n  projects: [SECRET]\n")
    seed_three()
    _, first, _ = probe_run(capsys, cfg)
    stdin_first = json.loads((tmp_path / "stdin.json").read_text())
    seed_ok("SECRET-1")
    _, second, _ = probe_run(capsys, cfg)
    stdin_second = json.loads((tmp_path / "stdin.json").read_text())
    for body in (first, second):
        body["probe"]["duration_ms"] = 0
    assert first == second
    stdin_first["run_id"] = stdin_second["run_id"] = ""
    assert stdin_first == stdin_second


# --- the bundled slot -------------------------------------------------------------------------


def test_bundled_probe_ok_reports_sandbox_and_cost(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins, probe_tmp: Path
) -> None:
    cfg = rig(tmp_path, fakebin)
    fakebin.scenario("claude-session", agent=agent(), cost_usd=0.25)
    run_json(capsys, cfg, "validate")
    before = snapshot(statedir.state_directory())
    code, body, checks = probe_run(capsys, cfg)
    assert code == 0, body
    p = body["probe"]
    assert p["probe_ok"] is True and p["sandbox_active"] is True and p["cost_usd"] == 0.25
    assert checks["probe"]["ok"] is True
    assert len(calls(fakebin, "start")) == 1 and len(calls(fakebin, "exec")) == 1
    start = calls(fakebin, "start")[0]
    assert "rerank=" in " ".join(start)
    assert all(s.get("forgotten") for s in fake_sessions(fakebin))
    assert snapshot(statedir.state_directory()) == before
    assert counts() == [[(0,)], [(0,)], [(0,)], [(0,)]]
    assert tmp_entries() == [] and list(probe_tmp.iterdir()) == []
    assert not any(w["code"] == "sandbox_inactive" for w in body["warnings"])


def test_bundled_probe_warns_sandbox_inactive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = rig(tmp_path, fakebin)
    fakebin.scenario("claude-session", agent=agent(), sandbox_active=False)
    code, body, _ = probe_run(capsys, cfg)
    assert code == 0 and body["probe"]["sandbox_active"] is False
    assert [w["code"] for w in body["warnings"]] == ["sandbox_inactive"]


def test_required_sandbox_off_fails_without_the_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = rig(tmp_path, fakebin, sandbox="required")
    fakebin.scenario("claude-session", agent=agent(), sandbox_active=False)
    code, body, _ = probe_run(capsys, cfg)
    assert code == 12 and body["probe"]["reason"] == "sandbox_unavailable"
    assert body["probe"]["sandbox_active"] is None
    assert all(s.get("forgotten") for s in fake_sessions(fakebin))


BUNDLED_FAILURES: list[tuple[str, dict[str, Any], str]] = [
    ("blocked", {"outcome": "blocked"}, "blocked"),
    ("unreported", {"outcome": "exited-unreported"}, "unreported"),
    ("timeout", {"outcome": "timeout"}, "timeout"),
    ("failed", {"outcome": "failed"}, "session_failed"),
    (
        "start",
        {"start_failure": {"end_reason": "x", "message": "\x1b[31mHOSTILE\x1b[0m", "hint": "h"}},
        "launch_failed",
    ),
    ("no_artifact", {"agent": agent(no_artifact=True)}, "artifact_missing"),
    ("marker", {"agent": agent(marker="wrong")}, "marker_mismatch"),
    ("keys", {"agent": agent(keys=["PROBE-1"])}, "keys_mismatch"),
    ("old", {"version": "0.36.9"}, "tool_too_old"),
]


@pytest.mark.parametrize(("name", "scenario", "reason"), BUNDLED_FAILURES)
def test_bundled_probe_reports_each_failure_reason(
    name: str,
    scenario: dict[str, Any],
    reason: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = rig(tmp_path, fakebin)
    fakebin.scenario("claude-session", **({"agent": agent()} | scenario))
    code, out = _raw(capsys, cfg)
    body = json.loads(out)
    assert code == 12 and body["probe"]["reason"] == reason, body
    assert "HOSTILE" not in out and "\x1b" not in out
    assert all(s.get("forgotten") for s in fake_sessions(fakebin))
    assert tmp_entries() == []


def test_bundled_probe_without_claude_session_is_tool_missing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = rig(tmp_path, fakebin)
    (fakebin.path / "claude-session").unlink()
    monkeypatch.setenv("PATH", f"{fakebin.path}{os.pathsep}/usr/bin{os.pathsep}/bin")
    code, body, _ = probe_run(capsys, cfg)
    assert code == 12 and body["probe"]["reason"] == "tool_missing"


def test_a_bad_custom_plugin_dir_is_launch_failed_and_starts_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = rig(tmp_path, fakebin, plugin_dir=str(tmp_path / "missing-plugin"))
    code, body, _ = probe_run(capsys, cfg)
    assert code == 12 and body["probe"]["reason"] == "launch_failed"
    assert calls(fakebin, "start") == []


def test_a_disabled_rerank_is_still_probed_when_asked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = rig(tmp_path, fakebin, enabled=False)
    code, body, _ = probe_run(capsys, cfg)
    assert code == 0 and body["probe"]["probe_ok"] is True


# --- processes --------------------------------------------------------------------------------


def start_cli(*args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "ticket_queue", *args],
        env=clean_env(Path(os.environ["HOME"])),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=ROOT,
    )


def finish(proc: subprocess.Popen[str]) -> tuple[int, str, str]:
    try:
        out, err = proc.communicate(timeout=120)
        return proc.returncode, out, err
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)


@pytest.mark.parametrize(("sig", "exit_code"), [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_a_signal_mid_probe_cleans_up_and_leaves_no_session(
    sig: signal.Signals,
    exit_code: int,
    tmp_path: Path,
    fakebin: FakeBins,
    probe_tmp: Path,
) -> None:
    cfg = rig(tmp_path, fakebin)
    fakebin.scenario("claude-session", agent=agent(), exec_hold=60)
    env_tmp = str(probe_tmp)
    os.environ["TMPDIR"] = env_tmp
    proc = start_cli("--config", str(cfg), "validate", "--probe", "--json")
    try:
        (pid,) = fakebin.wait_ready("claude-session")
        proc.send_signal(sig)
        code, _, _ = finish(proc)
    finally:
        finish(proc)
    assert code == exit_code
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert all(s.get("forgotten") for s in fake_sessions(fakebin))
    assert list(probe_tmp.iterdir()) == [] and tmp_entries() == []
    assert counts() == [[(0,)], [(0,)], [(0,)], [(0,)]]


def test_a_real_rerank_runs_while_a_probe_is_in_flight(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = rig(tmp_path, fakebin)
    fakebin.scenario("claude-session", agent=agent(), exec_hold=2)
    proc = start_cli("--config", str(cfg), "validate", "--probe", "--json")
    try:
        fakebin.wait_ready("claude-session")
        code, body = run_json(capsys, cfg, "rerank")
        assert code == 0, body
        pcode, out, err = finish(proc)
    finally:
        finish(proc)
    assert pcode == 0, err
    assert json.loads(out)["probe"]["probe_ok"] is True
    assert rows("SELECT started FROM rerank_runs") == [(1,)]  # only the real run counted
    assert rows("SELECT count(*) FROM rerank_results") == [(1,)]
    assert tmp_entries() == []


# --- live (never run by ``make verify``; billed) ----------------------------------------------


@pytest.mark.live
def test_live_probe_with_a_real_claude_session(tmp_path: Path) -> None:
    """One billed re-rank of the sample. Set ``TQ_LIVE_CLAUDE_SESSION_DIR`` to the directory with
    the real ``claude-session`` and ``TQ_LIVE_HOME`` to the home that holds its login; the
    ticket-queue state and config stay in a private temporary directory."""
    tool_dir = os.environ.get("TQ_LIVE_CLAUDE_SESSION_DIR")
    home = os.environ.get("TQ_LIVE_HOME")
    if not tool_dir or not home or not (Path(tool_dir) / "claude-session").exists():
        pytest.skip("TQ_LIVE_CLAUDE_SESSION_DIR and TQ_LIVE_HOME are not set")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "ticketctl: {default_site: main}\nrerank: {enabled: true, timeout: 10m}\n"
        "boards:\n  a: {source: {query: q}}\n",
        encoding="utf-8",
    )
    cfg.chmod(0o600)
    env = {
        **clean_env(Path(home)),
        "PATH": f"{tool_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
    }
    proc = subprocess.run(
        [sys.executable, "-m", "ticket_queue", "--config", str(cfg)]
        + ["validate", "--probe", "--json"],
        env=env, capture_output=True, text=True, timeout=900, check=False, cwd=ROOT,
    )  # fmt: skip
    body = json.loads(proc.stdout)
    assert body["probe"]["probe_ok"] is True, body
    assert isinstance(body["probe"]["sandbox_active"], bool | None)
