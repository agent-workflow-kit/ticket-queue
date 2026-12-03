"""Real processes claiming (issue #25): a race, a claim during a refresh, a SIGINT."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

from .claimhelpers import FakeBins, claim_rows, config_file, good, live, sql
from .helpers import clean_env
from .readhelpers import seed_ok
from .refreshhelpers import CONFIG as REFRESH_CONFIG
from .refreshhelpers import seed_pool


def start(args: list[str]) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "ticket_queue", *args],
        env=clean_env(Path(os.environ["HOME"])),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def finish(procs: list[subprocess.Popen[str]]) -> list[tuple[int, str, str]]:
    out = []
    try:
        for p in procs:  # exactly the processes this test started
            stdout, stderr = p.communicate(timeout=120)
            out.append((p.returncode, stdout, stderr))
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=30)
    return out


def test_two_claimers_of_one_ticket_exactly_one_wins(tmp_path: Path, fakebin: FakeBins) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    # The live read is gated: every claimer sits in it before any is let through, so all four
    # overlap by construction (a fixed sleep only made that likely).
    gated = {
        "match": ["get"],
        "gate": True,
        "stdout": {"tickets": [good("AB-1")], "errors": []},
        "unchecked": True,
    }
    live(fakebin, good("AB-1"), responses=[{**gated, "times": 4}])
    holders = ["h1", "h2", "h3", "h4"]
    procs = [
        start(["--config", str(cfg), "claim", "AB-1", "--holder", h, "--json"]) for h in holders
    ]
    fakebin.wait_gated("ticketctl", count=4)
    fakebin.open_gate("ticketctl")
    results = finish(procs)
    codes = sorted(c for c, _, _ in results)
    assert codes == [0, 20, 20, 20], results  # no spurious contended
    won = [json.loads(o) for c, o, _ in results if c == 0][0]
    lost = [json.loads(o) for c, o, _ in results if c == 20]
    assert all(b["error"]["reason"] == "claimed" for b in lost)
    assert [r["holder"] for r in claim_rows()] == [won["claim"]["holder"]]


def test_two_processes_of_one_holder_make_one_claim_and_one_renewal(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    gated = {
        "match": ["get"],
        "gate": True,
        "stdout": {"tickets": [good("AB-1")], "errors": []},
        "unchecked": True,
    }
    live(fakebin, good("AB-1"), responses=[{**gated, "times": 2}])
    procs = [
        start(["--config", str(cfg), "claim", "AB-1", "--holder", "h", "--json"]) for _ in range(2)
    ]
    fakebin.wait_gated("ticketctl", count=2)
    fakebin.open_gate("ticketctl")
    results = finish(procs)
    assert [c for c, _, _ in results] == [0, 0], results
    renewed = sorted(json.loads(o)["renewed"] for _, o, _ in results)
    assert renewed == [False, True]
    assert len(claim_rows()) == 1


def test_a_claim_does_not_wait_for_a_refresh_in_its_fetch_phase(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    cfg = config_file(tmp_path, REFRESH_CONFIG)
    # The refresh's search is gated and stays gated until the claim has finished: if the claim
    # waited for the refresh (a write lock held across the fetch), it could not finish (it would
    # hit its busy timeout and fail) while the refresh is still blocked. No elapsed-time window.
    blocked_search = {
        "match": ["search"],
        "gate": True,
        "stdout": {"tickets": [], "errors": []},
        "unchecked": True,
    }
    seed_pool(fakebin, responses=[blocked_search])
    refresh = start(["--config", str(cfg), "refresh", "--json"])
    try:
        fakebin.wait_gated("ticketctl")
        claimer = start(["--config", str(cfg), "claim", "APP-1", "--holder", "h", "--json"])
        ((code, out, err),) = finish([claimer])
        assert code == 0, err
        assert refresh.poll() is None  # still in its fetch phase: the claim did not need it
        assert json.loads(out)["claim"]["ref"] == "main:APP-1"
    finally:
        fakebin.open_gate("ticketctl")
        finish([refresh])
    assert [r["key"] for r in claim_rows()] == ["APP-1"]  # a refresh never releases a claim


def test_sigint_during_the_live_read_exits_130_and_writes_no_claim(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    hang = {
        "match": ["get"],
        "gate": True,  # blocked in the live read until signalled (the gate is never opened)
        "stdout": {"tickets": [], "errors": []},
        "unchecked": True,
    }
    live(fakebin, responses=[hang])
    proc = start(["--config", str(cfg), "claim", "AB-1", "--holder", "h"])
    try:
        fakebin.wait_gated("ticketctl")
        proc.send_signal(signal.SIGINT)
        code = proc.wait(timeout=60)
    finally:
        finish([proc])
    assert code == 130
    assert claim_rows() == [] and sql("SELECT count(*) FROM claims") == [(0,)]
