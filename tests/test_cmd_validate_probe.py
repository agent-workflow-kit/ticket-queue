"""``validate --probe``: one real re-rank of the sample with no effect on durable state (#38).

Everything runs against the fake claude-session and scripted custom commands, in an isolated HOME
and state directory (see conftest); no billed session, no real crontab. Processes the tests start
are waited for or killed by their own recorded pid.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.bundledhelpers import agent, calls, fake_sessions, rig, tmp_entries
from tests.cmdhelpers import run_json
from tests.fakes import FakeBins
from tests.helpers import ROOT, DeadlineClock, clean_env, file_text, validate_against
from tests.refreshhelpers import log_records, rows
from tests.rerankhelpers import config, seed_three
from ticket_queue import gateway, probe, render, scratch, statedir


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


def test_a_rejected_output_still_reports_the_time_the_command_took(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path, "import time\ntime.sleep(0.05)\nprint('not json')")
    code, body, _ = probe_run(capsys, cfg)
    assert code == 12 and body["probe"]["reason"] == "output_invalid"
    assert body["probe"]["duration_ms"] > 0


def test_a_hanging_command_is_a_deadline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pidfile = tmp_path / "pid"
    # The 1 s deadline starts once the command has recorded its pid (see DeadlineClock).
    monkeypatch.setattr(gateway, "time", DeadlineClock(lambda: file_text(pidfile) != ""))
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
    cfg = config(tmp_path, recorder(tmp_path, tail.replace("\n", "\n    ")), timeout="60s")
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
    assert render.sanitize_line("\x1b[31mred\x1b]0;title\x07 \u202eevil", max_chars=200) in message


def test_a_long_stderr_line_is_cut_to_200_characters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path, "import sys\nsys.stderr.write('y' * 500)\nsys.exit(1)")
    code, out = _raw(capsys, cfg)
    assert code == 12
    message = json.loads(out)["checks"][-1]["message"]
    shown = render.sanitize_line("y" * 500, max_chars=200)
    assert len(shown) == 200 and shown.endswith("\u2026")
    assert message.endswith(": " + shown)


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
    assert re.search(r"the sample was re-ranked in \d+ ms \(cost n/a, sandbox n/a\)", out), out


def test_bundled_probe_text_output_reports_cost_and_sandbox(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    from tests.cmdhelpers import run

    cfg = rig(tmp_path, fakebin)
    fakebin.scenario("claude-session", agent=agent(), cost_usd=0.25)
    code, out, _ = run(capsys, cfg, "validate", "--probe")
    assert code == 0
    assert re.search(r"re-ranked in \d+ ms \(cost 0\.25, sandbox active\)", out), out


def test_probe_with_dry_run_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.cmdhelpers import run

    cfg = config(tmp_path, recorder(tmp_path))
    code, out, err = run(capsys, cfg, "validate", "--probe", "--dry-run")
    assert code == 2 and "--dry-run does not apply to validate" in out + err
    assert not (tmp_path / "stdin.json").exists()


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
        for check in body["checks"]:
            if check["name"] == "probe":
                check["message"] = re.sub(r"\d+ ms", "N ms", check["message"])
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


def start_cli(*args: str, tmpdir: str | None = None) -> subprocess.Popen[str]:
    env = clean_env(Path(os.environ["HOME"]))
    if tmpdir is not None:
        env["TMPDIR"] = (
            tmpdir  # the probe's directory must land here (overrides what clean_env passes through)
        )
    return subprocess.Popen(
        [sys.executable, "-m", "ticket_queue", *args],
        env=env,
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


@pytest.mark.parametrize(
    ("sig", "exit_code"), [(signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 129)]
)
def test_a_signal_mid_probe_cleans_up_and_leaves_no_session(
    sig: signal.Signals,
    exit_code: int,
    tmp_path: Path,
    fakebin: FakeBins,
    probe_tmp: Path,
) -> None:
    cfg = rig(tmp_path, fakebin)
    fakebin.scenario("claude-session", agent=agent(), exec_hold=60)
    proc = start_cli("--config", str(cfg), "validate", "--probe", "--json", tmpdir=str(probe_tmp))
    try:
        (pid,) = fakebin.wait_ready("claude-session")
        # the child really uses the private TMPDIR: its probe directory is there while it runs
        assert [e.name.startswith("tq-probe-") for e in probe_tmp.iterdir()] == [True]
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


def test_a_running_probe_directory_survives_a_sweep_however_old_it_looks(
    tmp_path: Path, fakebin: FakeBins, probe_tmp: Path
) -> None:
    """The live owner holds the directory's lock: the age rule alone would remove it."""
    cfg = rig(tmp_path, fakebin)
    fakebin.scenario("claude-session", agent=agent(), exec_hold=60)
    proc = start_cli("--config", str(cfg), "validate", "--probe", "--json", tmpdir=str(probe_tmp))
    try:
        fakebin.wait_ready("claude-session")
        (live,) = list(probe_tmp.iterdir())
        os.utime(live, (946684800, 946684800))  # the year 2000
        stale = probe_tmp / "tq-probe-dead0000"
        stale.mkdir(mode=0o700)
        os.utime(stale, (946684800, 946684800))
        assert scratch.sweep(datetime(2031, 1, 1, tzinfo=UTC)) == (1, [])
        assert live.is_dir() and not stale.exists()
        proc.send_signal(signal.SIGTERM)
        finish(proc)
    finally:
        finish(proc)
    assert list(probe_tmp.iterdir()) == []


def test_a_probe_start_removes_the_stale_directories_of_killed_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins, probe_tmp: Path
) -> None:
    cfg = rig(tmp_path, fakebin)
    old = probe_tmp / "tq-rerank-dead0000"
    old.mkdir(mode=0o700)
    os.utime(old, (946684800, 946684800))
    young = probe_tmp / "tq-probe-live0000"
    young.mkdir(mode=0o700)
    code, body, _ = probe_run(capsys, cfg)
    assert code == 0 and body["probe"]["probe_ok"] is True
    assert not old.exists() and young.exists()


def test_a_real_rerank_is_not_blocked_by_a_started_probe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    """The probe holds no lease and counts no start; its exec is running when the real run begins.

    The fake offers no release handshake, so overlap with the probe's end is not asserted: only
    that the probe's session is working (ready) before the real re-rank starts and that the real
    run takes its lease and counts its own start regardless.
    """
    cfg = rig(tmp_path, fakebin)
    fakebin.scenario("claude-session", agent=agent(), exec_hold=2)
    proc = start_cli("--config", str(cfg), "validate", "--probe", "--json")
    try:
        fakebin.wait_ready("claude-session")
        assert [s["state"] for s in fake_sessions(fakebin)] == ["working"]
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
    private_tmp = tmp_path / "tmpdir"
    private_tmp.mkdir()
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
        "TMPDIR": str(private_tmp),
    }
    proc = subprocess.run(
        [sys.executable, "-m", "ticket_queue", "--config", str(cfg)]
        + ["validate", "--probe", "--json"],
        env=env, capture_output=True, text=True, timeout=900, check=False, cwd=ROOT,
    )  # fmt: skip
    body = json.loads(proc.stdout)
    validate_against("cli/validate.json", body)
    assert body["probe"]["probe_ok"] is True, body
    assert isinstance(body["probe"]["cost_usd"], float) and body["probe"]["cost_usd"] > 0
    assert isinstance(body["probe"]["sandbox_active"], bool)
    assert [p.name for p in private_tmp.iterdir() if p.name.startswith("tq-probe-")] == []
