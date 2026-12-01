"""Real processes releasing (issue #26): races, exactly-once counting, a SIGINT."""

from __future__ import annotations

import json
import signal
import time
from pathlib import Path

from ticket_queue.store import Store

from .claimhelpers import FakeBins, good, live
from .readhelpers import seed_ok
from .releasehelpers import (
    claim_keys,
    config_file,
    dump,
    events,
    failures,
    hold,
    seed,
    set_failures,
    skip_rows,
    sql,
)
from .test_cmd_claim_process import finish, start


def release_args(cfg: Path, *extra: str) -> list[str]:
    return ["--config", str(cfg), "release", "AB-1", "--holder", "h", "--json", *extra]


def test_concurrent_failed_releases_count_exactly_once(tmp_path: Path) -> None:
    cfg = config_file(tmp_path)
    seed("AB-1")
    hold("AB-1")
    results = finish([start(release_args(cfg, "--failed")) for _ in range(4)])
    assert [c for c, _, _ in results] == [0, 0, 0, 0], results
    bodies = [json.loads(o) for _, o, _ in results]
    assert sorted(b["unchanged"] for b in bodies) == [False, True, True, True]
    assert failures() == 1 and claim_keys() == []
    assert len(events("release")) == 1


def test_concurrent_failed_releases_at_the_threshold_make_one_auto_skip(tmp_path: Path) -> None:
    cfg = config_file(tmp_path)
    seed("AB-1")
    hold("AB-1")
    set_failures(2)
    results = finish([start(release_args(cfg, "--failed")) for _ in range(4)])
    assert [c for c, _, _ in results] == [0, 0, 0, 0], results
    assert failures() == 3
    assert [r[2] for r in skip_rows()] == ["auto"]
    assert len(events("auto_skip")) == 1 and len(events("release")) == 1


def test_a_holder_and_a_non_holder_racing_end_with_the_claim_released(tmp_path: Path) -> None:
    cfg = config_file(tmp_path)
    seed("AB-1")
    hold("AB-1")
    mine = start(release_args(cfg))
    other = start(["--config", str(cfg), "release", "AB-1", "--holder", "x", "--json", "--failed"])
    (mine_r, other_r) = finish([mine, other])
    assert mine_r[0] == 0 and json.loads(mine_r[1])["released"] is True
    assert other_r[0] in (0, 20)  # unchanged if it ran after the release, refused if before
    if other_r[0] == 0:
        assert json.loads(other_r[1])["unchanged"] is True
    assert claim_keys() == [] and failures() == 0 and skip_rows() == []


def test_release_racing_a_renewal_has_one_consistent_winner(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    hold("AB-1")
    slow = {
        "match": ["get"],
        "sleep": 1,
        "stdout": {"tickets": [good("AB-1")], "errors": []},
        "unchecked": True,
    }
    live(fakebin, good("AB-1"), responses=[{**slow, "times": 2}])
    renew = start(["--config", str(cfg), "claim", "AB-1", "--holder", "h", "--json"])
    time.sleep(0.2)
    rel = start(release_args(cfg))
    ((rc, ro, _), (lc, lo, _)) = finish([renew, rel])
    assert (rc, lc) == (0, 0)
    renewed = json.loads(ro)["renewed"]
    released = json.loads(lo)
    if renewed:  # the renewal committed first: the release then ended it
        assert released["released"] is True and claim_keys() == []
    else:  # the release came first: the claim is a new one
        assert released["released"] is True and claim_keys() == [("main", "AB-1")]
        assert len(events("release")) == 1
    assert failures() == 0


def test_sigint_while_waiting_for_the_lock_leaves_no_partial_change(tmp_path: Path) -> None:
    cfg = config_file(tmp_path)
    seed("AB-1")
    hold("AB-1")
    set_failures(2)
    before = dump()
    holder = Store.open()
    proc = None
    try:
        with holder.write():
            proc = start(release_args(cfg, "--failed"))
            time.sleep(2.0)
            assert proc.poll() is None  # waiting for the lock
            proc.send_signal(signal.SIGINT)
            code = proc.wait(timeout=60)
    finally:
        holder.close()
        if proc is not None:
            finish([proc])
    assert code == 130
    assert dump() == before
    assert sql("SELECT count(*) FROM skips") == [(0,)] and events("release") == []
