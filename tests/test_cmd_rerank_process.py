"""Real processes re-ranking (issue #34): one run per board at a time, and a SIGINT mid-run.

The command waits for a ``go`` file with a bounded poll, so no test relies on a fixed sleep; every
process started here is waited for (or killed by its own handle) in ``finish``.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from .cmdhelpers import run_json
from .helpers import clean_env
from .readhelpers import seed_ok
from .refreshhelpers import log_records, rows
from .rerankhelpers import config, seed_three

WAITS = """
    import json, os, sys, time
    doc = json.load(sys.stdin)
    open(os.environ["TQ_STARTED"], "w").write("1")
    end = time.monotonic() + 40
    while not os.path.exists(os.environ["TQ_GO"]) and time.monotonic() < end:
        time.sleep(0.05)
    print(json.dumps({"schema_version": 1, "run_id": doc["run_id"],
        "ranking": [{"key": c["key"], "reason": "r"} for c in reversed(doc["candidates"])]}))
"""


def start(args: list[str], tmp_path: Path) -> subprocess.Popen[str]:
    env = clean_env(Path(os.environ["HOME"]))
    env["TQ_STARTED"] = str(tmp_path / "started")
    env["TQ_GO"] = str(tmp_path / "go")
    return subprocess.Popen(
        [sys.executable, "-m", "ticket_queue", *args],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def wait_for(path: Path, proc: subprocess.Popen[str]) -> None:
    end = time.monotonic() + 60
    while not path.exists():
        assert proc.poll() is None, proc.communicate()
        assert time.monotonic() < end, "the command never started"
        time.sleep(0.05)


def finish(proc: subprocess.Popen[str]) -> tuple[int, str, str]:
    try:
        out, err = proc.communicate(timeout=120)
        return proc.returncode, out, err
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TQ_STARTED", str(tmp_path / "started"))
    monkeypatch.setenv("TQ_GO", str(tmp_path / "go"))
    cfg = config(tmp_path, WAITS, env_allowlist=["PATH", "TQ_STARTED", "TQ_GO"])
    seed_three()
    return cfg


def test_two_concurrent_re_ranks_of_one_board_run_exactly_one(
    tmp_path: Path, rig: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = start(["--config", str(rig), "rerank", "--json"], tmp_path)
    try:
        wait_for(tmp_path / "started", first)
        code, body = run_json(capsys, rig, "rerank")
        assert code == 0
        assert body["results"][0]["outcome"] == "already_running"
        (tmp_path / "go").write_text("x")
        code1, out, err = finish(first)
    finally:
        finish(first)
    assert code1 == 0, err
    assert json.loads(out)["results"][0]["outcome"] == "ok"
    assert rows("SELECT started FROM rerank_runs") == [(1,)]
    assert rows("SELECT count(*) FROM rerank_results") == [(1,)]
    assert rows("SELECT count(*) FROM leases") == [(0,)]


def test_sigint_mid_run_exits_130_and_leaves_the_results_table_and_leases_clean(
    tmp_path: Path, rig: Path
) -> None:
    proc = start(["--config", str(rig), "rerank", "--json"], tmp_path)
    try:
        wait_for(tmp_path / "started", proc)
        proc.send_signal(signal.SIGINT)
        code, _, _ = finish(proc)
    finally:
        finish(proc)
    assert code == 130
    assert rows("SELECT count(*) FROM rerank_results") == [(0,)]
    assert rows("SELECT count(*) FROM leases") == [(0,)]
    assert rows("SELECT started FROM rerank_runs") == [(1,)]  # a started run counts
    assert [r for r in log_records() if r["event"] == "rerank"] == []
    seed_ok("AB-9")  # the store is writable and consistent afterwards


def test_sighup_mid_run_exits_129_and_removes_the_commands_scratch_directory(
    tmp_path: Path, rig: Path
) -> None:
    root = Path(os.environ["TMPDIR"])
    proc = start(["--config", str(rig), "rerank", "--json"], tmp_path)
    try:
        wait_for(tmp_path / "started", proc)
        assert len(list(root.glob("tq-rerank-*"))) == 1  # the command's directory is there
        proc.send_signal(signal.SIGHUP)
        code, _, err = finish(proc)
    finally:
        finish(proc)
    assert code == 129
    assert "terminated by SIGHUP" in err
    assert list(root.glob("tq-rerank-*")) == []
    assert rows("SELECT count(*) FROM leases") == [(0,)]
    assert rows("SELECT count(*) FROM rerank_results") == [(0,)]


def test_a_sighup_ignored_at_start_stays_ignored(tmp_path: Path, rig: Path) -> None:
    """``nohup`` semantics: a run started with SIGHUP ignored survives a hangup."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "ticket_queue", "--config", str(rig), "rerank", "--json"],
        env={
            **clean_env(Path(os.environ["HOME"])),
            "TQ_STARTED": str(tmp_path / "started"),
            "TQ_GO": str(tmp_path / "go"),
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN),
    )
    try:
        wait_for(tmp_path / "started", proc)
        proc.send_signal(signal.SIGHUP)
        (tmp_path / "go").write_text("x")
        code, out, err = finish(proc)
    finally:
        finish(proc)
    assert code == 0, err
    assert json.loads(out)["results"][0]["outcome"] == "ok"
