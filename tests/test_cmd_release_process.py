"""Real processes releasing (issue #26): races, exactly-once counting, a SIGINT."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
from pathlib import Path

import pytest

from ticket_queue import statedir
from ticket_queue.exitcodes import TqError
from ticket_queue.store import Store

from .claimhelpers import FakeBins, good, live
from .helpers import open_paths, wait_until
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


def gated_renewal(fakebin: FakeBins, cfg: Path) -> subprocess.Popen[str]:
    """A ``claim`` renewing the held claim, blocked in its live read (outside every lock)."""
    seed_ok("AB-1")
    hold("AB-1")
    gated = {
        "match": ["get"],
        "gate": True,
        "stdout": {"tickets": [good("AB-1")], "errors": []},
        "unchecked": True,
    }
    live(fakebin, good("AB-1"), responses=[{**gated, "times": 1}])
    renew = start(["--config", str(cfg), "claim", "AB-1", "--holder", "h", "--json"])
    fakebin.wait_gated("ticketctl")
    return renew


def test_a_release_committing_during_a_slow_renewal_leaves_a_new_claim(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    # The renewal is held in its live read while the release runs to completion (the order is
    # forced by the gate, not by a sleep); the renewal then finds the claim gone and makes a new
    # one.
    cfg = config_file(tmp_path)
    renew = gated_renewal(fakebin, cfg)
    try:
        ((lc, lo, _),) = finish([start(release_args(cfg))])
    finally:
        fakebin.open_gate("ticketctl")
    ((rc, ro, _),) = finish([renew])
    assert (rc, lc) == (0, 0)
    assert json.loads(ro)["renewed"] is False  # the claim it would renew was released first
    assert json.loads(lo)["released"] is True
    assert claim_keys() == [("main", "AB-1")]
    assert len(events("release")) == 1
    assert failures() == 0


def test_a_release_after_a_renewal_ends_the_renewed_claim(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    cfg = config_file(tmp_path)
    renew = gated_renewal(fakebin, cfg)
    fakebin.open_gate("ticketctl")
    ((rc, ro, _),) = finish([renew])  # the renewal commits first
    ((lc, lo, _),) = finish([start(release_args(cfg))])
    assert (rc, lc) == (0, 0)
    assert json.loads(ro)["renewed"] is True
    assert json.loads(lo)["released"] is True and claim_keys() == []
    assert failures() == 0


def log_lock_held() -> int:
    """An exclusive flock on ``log.lock`` held by the test (close the returned fd to release it)."""
    fd = os.open(statedir.state_directory() / "log.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def wait_in_transaction(proc: subprocess.Popen[str]) -> None:
    """Poll until ``proc`` holds the store's write lock and is blocked on the log lock.

    The test holds the log lock exclusively, and the log append opens ``log.lock`` right before it
    waits for the flock, so an open ``log.lock`` descriptor of ``proc`` taken while the store's
    write lock is held is the observable "every write is done; the append is blocked".
    """
    probe = Store.open(busy_timeout_ms=50)
    log_lock = str(statedir.state_directory().resolve() / "log.lock")

    def blocked_in_the_log_append() -> bool:
        assert proc.poll() is None, "the release ended before it reached the log append"
        if log_lock not in open_paths(proc.pid):
            return False
        try:
            with probe.write():
                return False  # nobody holds the write lock: not (yet) in the transaction
        except TqError:
            return True

    try:
        wait_until(
            "the release to block on the log lock inside its transaction", blocked_in_the_log_append
        )
    finally:
        probe.close()


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc/self/fd")
@pytest.mark.parametrize(
    ("sig", "code"), [(signal.SIGINT, 130), (signal.SIGTERM, 143)], ids=["sigint", "sigterm"]
)
@pytest.mark.parametrize("phase", ["store-open", "log-lock"])
def test_a_signal_before_the_commit_leaves_no_partial_change_and_no_orphan_record(
    tmp_path: Path, phase: str, sig: signal.Signals, code: int
) -> None:
    cfg = config_file(tmp_path)
    seed("AB-1")
    hold("AB-1")
    set_failures(2)  # the third failure: a claim delete, a counter, a skip and two records
    before = dump()
    holder = Store.open()
    log_fd = None
    proc = None
    try:
        if phase == "store-open":
            with holder.write():
                proc = start(release_args(cfg, "--failed"))
                # Past its start-up: the store is open and the write lock is held above, so it is
                # waiting for that lock or about to. The phase pins "signalled once the store is
                # open, with no write done", not the exact instant of the lock wait (the signal
                # lands in the same handler whichever instant it arrives).
                db = str(statedir.state_directory().resolve() / "state.db")

                def store_open() -> bool:
                    assert proc.poll() is None, "the release ended before it opened the store"
                    return db in open_paths(proc.pid)

                wait_until("the release to open the store", store_open)
                assert proc.poll() is None  # still running: it cannot finish past the held lock
                proc.send_signal(sig)
                got = proc.wait(timeout=60)
        else:
            log_fd = log_lock_held()
            proc = start(release_args(cfg, "--failed"))
            wait_in_transaction(proc)  # every write is done; the log append is blocked
            proc.send_signal(sig)
            got = proc.wait(timeout=60)
    finally:
        holder.close()
        if log_fd is not None:
            os.close(log_fd)
        if proc is not None:
            finish([proc])
    assert got == code
    assert dump() == before  # the claim, counter and skip are as they were
    # The log appends are the last step before the commit, so no record exists for the change. (An
    # interrupt between the two appends could leave a release record without its auto_skip; the
    # blocked append here is the first.)
    assert events("release", "auto_skip") == []
