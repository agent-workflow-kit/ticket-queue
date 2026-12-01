"""Real processes delivering the outbox (issue #30): two deliverers, a SIGINT, closed output."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from ticket_queue import config as config_module

from .claimhelpers import FakeBins, good, live
from .cmdhelpers import write_config
from .helpers import clean_env
from .outboxhelpers import alive, enqueue_claim, kill_recorded, rows
from .readhelpers import seed_ok

DEADLINE_S = 60


def wait_for(path: Path) -> None:
    end = time.monotonic() + DEADLINE_S
    while time.monotonic() < end:
        if path.exists() and path.stat().st_size:
            return
        time.sleep(0.02)
    raise AssertionError(f"{path} never appeared")


def gated(tmp_path: Path, name: str = "run") -> tuple[str, Path, Path]:
    """A hook command that records its start in ``<name>.log`` and waits (bounded) for the gate."""
    log, gate = tmp_path / f"{name}.log", tmp_path / f"{name}.gate"
    cmd = (
        f'echo "$$ $TICKET_QUEUE_ID" >> {log}; '
        f"n=0; while [ ! -f {gate} ] && [ $n -lt 600 ]; do n=$((n+1)); sleep 0.05; done"
    )
    return cmd, log, gate


def config_file(tmp_path: Path, cmd: str) -> Path:
    return write_config(tmp_path, json.dumps({"hooks": {"post-claim": [{"cmd": cmd}]}}))


def home_env() -> dict[str, str]:
    return clean_env(Path(os.environ["HOME"]))


DELIVER = (
    "import sys\n"
    "from ticket_queue import config, outbox\n"
    "cfg = config.load_config(sys.argv[1])\n"
    "print(outbox.deliver(cfg).attempted)\n"
)


def deliverer(cfg_path: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", DELIVER, str(cfg_path)],
        env=home_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_two_processes_never_run_one_delivery_at_once(tmp_path: Path) -> None:
    cmd, log, gate = gated(tmp_path)
    cfg_path = config_file(tmp_path, cmd)
    enqueue_claim(config_module.load_config(cfg_path))
    first = deliverer(cfg_path)
    try:
        wait_for(log)  # the first holds the event's lease and is running the hook
        second = deliverer(cfg_path)
        out2, _ = second.communicate(timeout=DEADLINE_S)
        assert second.returncode == 0 and out2.strip() == "0"  # nothing due: the lease is live
        assert len(log.read_text().splitlines()) == 1
        gate.write_text("go")
        out1, _ = first.communicate(timeout=DEADLINE_S)
        assert out1.strip() == "1"
    finally:
        for p in (first,):
            if p.poll() is None:
                p.kill()
                p.wait(timeout=30)
    assert len(log.read_text().splitlines()) == 1
    assert [r["delivered_at"] is not None for r in rows()] == [True]


def test_two_processes_draining_a_queue_deliver_each_event_exactly_once(tmp_path: Path) -> None:
    log = tmp_path / "done.log"
    log.mkdir()
    cmd = f"cat > {log}/$$.json"
    cfg_path = config_file(tmp_path, cmd)
    ids = enqueue_claim(config_module.load_config(cfg_path), n=8)
    procs = [deliverer(cfg_path), deliverer(cfg_path)]
    for p in procs:
        p.communicate(timeout=DEADLINE_S)
        assert p.returncode == 0
    for p in procs:
        assert p.poll() is not None
    outbox_rows = rows()
    delivered = [r for r in outbox_rows if r["delivered_at"]]
    # at least once: every event is delivered; with a live lease and a success, once
    assert {r["event_id"] for r in delivered} == set(ids)
    seen = [json.loads(p.read_text())["event_id"] for p in log.glob("*.json")]
    assert sorted(seen) == sorted(ids)
    assert all(r["attempts"] == 1 for r in outbox_rows)


def start_release(cfg_path: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "ticket_queue", "--config", str(cfg_path), "release", "AB-1"],
        env=home_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_a_sigint_during_delivery_leaves_the_row_due_and_kills_the_hook_group(
    tmp_path: Path,
) -> None:
    pidfile = tmp_path / "hookpid"
    cmd = f"sleep 60 & echo $! > {pidfile}; echo up >> {tmp_path}/up; wait"
    cfg_path = config_file(tmp_path, cmd)
    enqueue_claim(config_module.load_config(cfg_path))
    proc = start_release(cfg_path)
    try:
        wait_for(tmp_path / "up")
        os.kill(proc.pid, signal.SIGINT)  # exactly the process this test started
        proc.communicate(timeout=DEADLINE_S)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)
        kill_recorded(pidfile)
    assert proc.returncode == 130
    assert not alive(int(pidfile.read_text()))
    (row,) = rows()
    assert row["delivered_at"] is None and row["lease_until"] is None and row["attempts"] == 1


def test_the_output_is_closed_before_the_hooks_run(tmp_path: Path) -> None:
    cmd, log, gate = gated(tmp_path)
    cfg_path = config_file(tmp_path, cmd)
    enqueue_claim(config_module.load_config(cfg_path))
    proc = start_release(cfg_path)
    try:
        assert proc.stdout is not None and proc.stderr is not None
        out = proc.stdout.read()  # ends when the process closes its stdout
        err = proc.stderr.read()
        still_running = proc.poll() is None
        wait_for(log)  # the hook started after the output was closed
        gate.write_text("go")
        proc.wait(timeout=DEADLINE_S)
    finally:
        gate.write_text("go")
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)
    assert still_running and "AB-1" in out and err == ""
    assert proc.returncode == 0
    assert [r["delivered_at"] is not None for r in rows()] == [True]


def test_a_sigint_during_a_claims_delivery_kills_the_hook_and_frees_the_lease(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    pidfile = tmp_path / "hookpid"
    cmd = f"sleep 60 & echo $! > {pidfile}; echo up >> {tmp_path}/up; wait"
    cfg_path = write_config(
        tmp_path,
        "ticketctl: {default_site: main}\nboards:\n  zeta: {source: {query: q}}\n"
        + "hooks: "
        + json.dumps({"post-claim": [{"cmd": cmd}]})
        + "\n",
    )
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    proc = subprocess.Popen(
        [sys.executable, "-m", "ticket_queue", "--config", str(cfg_path), "claim", "AB-1",
         "--holder", "h"],
        env=home_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        wait_for(tmp_path / "up")
        os.kill(proc.pid, signal.SIGINT)  # exactly the process this test started
        proc.communicate(timeout=DEADLINE_S)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)
        kill_recorded(pidfile)
    assert proc.returncode == 130
    assert not alive(int(pidfile.read_text()))
    (row,) = rows()
    # released at once, not recorded as a failed attempt after the budget ran out
    assert row["delivered_at"] is None and row["lease_until"] is None
    assert row["attempts"] == 1 and row["next_attempt_at"] is None
