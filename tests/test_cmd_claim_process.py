"""Real processes claiming (issue #25): a race, a claim during a refresh, a SIGINT."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

from .claimhelpers import FakeBins, claim_rows, config_file, good, live, sql
from .helpers import clean_env
from .readhelpers import add_claim, seed_ok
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


def test_a_batch_renewal_sees_a_concurrent_renewal_of_a_later_key(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    cfg = config_file(tmp_path)
    for key in ("AB-1", "AB-2"):
        seed_ok(key)
        add_claim(key, holder="h", ttl=timedelta(minutes=10))
    # Only the batch's first live read (AB-1) is gated; the other process renews AB-2 and
    # finishes while the batch is parked there, so the batch's own AB-2 renewal comes after it.
    gated = {
        "match": ["get"],
        "gate": True,
        "stdout": {"tickets": [good("AB-1")], "errors": []},
        "unchecked": True,
        "times": 1,
    }
    live(fakebin, good("AB-1"), good("AB-2"), responses=[gated])
    batch = start(
        ["--config", str(cfg), "claim", "AB-1", "AB-2", "--holder", "h", "--renew", "--json"]
    )
    try:
        fakebin.wait_gated("ticketctl", count=1)
        other = start(
            ["--config", str(cfg), "claim", "AB-2", "--holder", "h", "--renew", "--ttl", "2h"]
            + ["--json"]
        )
        ((code, out, err),) = finish([other])
        assert code == 0, err
        assert json.loads(out)["claim"]["ttl_s"] == 2 * 3600
        assert {r["key"]: r["ttl_s"] for r in claim_rows()} == {"AB-1": 600, "AB-2": 7200}
    finally:
        fakebin.open_gate("ticketctl")
    ((code, out, err),) = finish([batch])
    assert code == 0, err
    body = json.loads(out)
    assert [(r["key"], r["ok"]) for r in body["results"]] == [("AB-1", True), ("AB-2", True)]
    assert all(r["result"]["renewed"] for r in body["results"])
    # a plain renewal keeps the stored ttl: the batch read AB-2's row after the other process
    # wrote 2h (a stale snapshot would have written back 600), and no claim was lost or duplicated
    assert {r["key"]: r["ttl_s"] for r in claim_rows()} == {"AB-1": 600, "AB-2": 7200}


def test_a_sigterm_after_the_first_key_committed_lets_the_key_in_flight_finish(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    cfg = config_file(tmp_path)
    for key in ("AB-1", "AB-2", "AB-3"):
        seed_ok(key)
        add_claim(key, holder="h", ttl=timedelta(minutes=10))
    before = {r["key"]: r for r in claim_rows()}
    gated = {  # only the live read of AB-2 blocks, after AB-1 committed
        "match": ["get", "AB-2"],
        "gate": True,
        "stdout": {"tickets": [good("AB-2")], "errors": []},
        "unchecked": True,
        "times": 1,
    }
    live(fakebin, good("AB-1"), good("AB-2"), good("AB-3"), responses=[gated])
    batch = start(
        ["--config", str(cfg), "claim", "AB-1", "AB-2", "AB-3", "--holder", "h", "--renew"]
        + ["--ttl", "5h", "--json"]
    )
    try:
        fakebin.wait_gated("ticketctl", count=1)
        batch.send_signal(signal.SIGTERM)  # the recorded Popen of this test
    finally:
        fakebin.open_gate("ticketctl")
    ((code, out, err),) = finish([batch])
    assert code == 143 and "terminated by SIGTERM" in err
    body = json.loads(out)
    assert [(r["key"], r["ok"]) for r in body["results"]] == [("AB-1", True), ("AB-2", True)]
    assert body["complete"] is False and body["failed"] == 0
    after = {r["key"]: r for r in claim_rows()}
    assert after["AB-1"]["ttl_s"] == after["AB-2"]["ttl_s"] == 18000
    assert after["AB-3"] == before["AB-3"]  # never reached
