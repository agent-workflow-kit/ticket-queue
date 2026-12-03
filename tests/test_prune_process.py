"""Real processes pruning (issue #32): races with claims, releases and refreshes, a SIGINT.

Every process is one this test started (``finish`` kills exactly those); the store is the test's
isolated state directory.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from datetime import timedelta
from pathlib import Path

from ticket_queue import statedir

from .claimhelpers import FakeBins, claim_rows, good, live
from .helpers import clean_env, open_paths, wait_until
from .prunehelpers import (
    add_claim,
    add_member,
    age,
    alias_rows,
    claim_keys,
    config_file,
    events,
    make_done,
    member_rows,
    seed_ok,
    sql,
    ticket_keys,
)
from .refreshhelpers import CONFIG as REFRESH_CONFIG
from .refreshhelpers import seed_pool
from .test_cmd_claim_process import finish, start


def prune_args(cfg: Path, *extra: str) -> list[str]:
    return ["--config", str(cfg), "prune", "--json", *extra]


def wait_started(procs: list[subprocess.Popen[str]]) -> None:
    """Wait until every process has opened ``state.db`` (or already ended). Overlap is probable.

    Opening the store is start-up, not prune work, and the prune has no cheaper marker to watch
    (waiting for its own writes could deadlock if a pruner legitimately blocks on the renewal).
    So this only makes the overlap with the gated renewal probable, not forced: the gate no longer
    opens in the same instant the pruners are spawned, but a pruner may still do its prune after
    the gate opens. The invariant assertions of the callers hold in either order. Without
    ``/proc`` (macOS) there is nothing to observe and this returns at once.
    """
    if not os.path.isdir("/proc/self/fd"):
        return
    db = str(statedir.state_directory().resolve() / "state.db")

    def begun(proc: subprocess.Popen[str]) -> bool:
        return proc.poll() is not None or db in open_paths(proc.pid)

    for proc in procs:
        wait_until("the pruner to open the store or end", lambda proc=proc: begun(proc))


def test_two_concurrent_prunes_remove_every_row_exactly_once(tmp_path: Path) -> None:
    cfg = config_file(tmp_path)
    for n in range(1, 31):
        seed_ok(f"AB-{n}", board=None)
        age(f"AB-{n}", 60)
        add_member(f"AB-{n}", "alpha")
    results = finish([start(prune_args(cfg)) for _ in range(3)])
    assert [c for c, _, _ in results] == [0, 0, 0], results
    bodies = [json.loads(o)["removed"] for _, o, _ in results]
    assert sum(b["tickets"] for b in bodies) == 30
    assert sum(b["member_rows"] for b in bodies) == 30
    assert ticket_keys() == [] and member_rows() == []
    assert sql("PRAGMA integrity_check") == [("ok",)]
    seqs = [r["seq"] for r in events("prune")]
    assert len(seqs) == 3 and len(set(seqs)) == 3


def test_prune_racing_releases_ends_each_claim_exactly_once(tmp_path: Path) -> None:
    cfg = config_file(tmp_path)
    keys = [f"AB-{n}" for n in range(1, 7)]
    for key in keys:
        make_done(key, 9)
        add_claim(key, holder="h", ttl=timedelta(days=20))
    procs = [start(prune_args(cfg)) for _ in range(2)]
    procs += [
        start(["--config", str(cfg), "release", key, "--holder", "h", "--json"]) for key in keys
    ]
    results = finish(procs)
    assert all(c == 0 for c, _, _ in results), results
    assert claim_keys() == []
    ended = [r["key"] for r in events("release")]
    assert sorted(ended) == keys  # one end record per claim, whoever won
    pruned = sum(json.loads(o)["removed"]["claims_released"] for _, o, _ in results[:2])
    released = sum(1 for _, o, _ in results[2:] if json.loads(o)["released"])
    assert pruned + released == len(keys)
    assert sorted(r["reason"] for r in events("release")) == sorted(
        ["pruned"] * pruned + ["released"] * released
    )


def test_prune_beside_claims_never_leaves_a_claim_without_its_ticket(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    cfg = config_file(tmp_path)
    keys = [f"AB-{n}" for n in range(1, 5)]
    for key in keys:
        seed_ok(key, board=None)
        age(key, 60)  # old, in no pool: prune's to delete unless a claim keeps it
    for key in keys:  # held before prune starts: only the claim row keeps the old ticket
        add_claim(key, holder="h", ttl=timedelta(hours=1))
    slow = [
        {
            "match": ["get", k],
            "gate": True,
            "stdout": {"tickets": [good(k)], "errors": []},
            "unchecked": True,
            "times": 1,
        }
        for k in keys
    ]
    live(fakebin, *[good(k) for k in keys], responses=slow)
    procs = [start(["--config", str(cfg), "claim", k, "--holder", "h", "--json"]) for k in keys]
    fakebin.wait_gated("ticketctl", count=len(keys))  # every renewal is mid-read ...
    pruners = [start(prune_args(cfg)) for _ in range(2)]  # ... when the pruners start
    procs += pruners
    wait_started(pruners)  # each pruner is at work (or done) while every renewal is still mid-read
    fakebin.open_gate("ticketctl")
    results = finish(procs)
    assert [c for c, _, _ in results] == [0] * 6, [(c, e[-300:]) for c, _, e in results]
    assert [r["key"] for r in claim_rows()] == keys
    assert ticket_keys() == keys  # a claimed ticket is never deleted from under its holder
    assert all(r["holder"] == "h" for r in claim_rows())
    # the end state alone cannot tell (a claim stores its own ticket again): prune must not
    # have deleted a ticket a live claim kept
    assert [json.loads(o)["removed"]["tickets"] for _, o, _ in results[4:]] == [0, 0]
    orphans = sql(
        "SELECT c.key FROM claims c WHERE NOT EXISTS (SELECT 1 FROM tickets t WHERE "
        "t.site = c.site AND t.key = c.key)"
    )
    assert orphans == []


def test_prune_beside_a_renewal_keeps_the_claim_and_its_ticket(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1", board=None)
    age("AB-1", 60)
    add_claim("AB-1", holder="h", ttl=timedelta(hours=1))
    slow = {
        "match": ["get"],
        "gate": True,
        "stdout": {"tickets": [good("AB-1")], "errors": []},
        "unchecked": True,
    }
    live(fakebin, good("AB-1"), responses=[{**slow, "times": 1}])
    renew = start(["--config", str(cfg), "claim", "AB-1", "--holder", "h", "--json"])
    fakebin.wait_gated("ticketctl")  # the renewal is mid-read when the pruners start
    pruners = [start(prune_args(cfg)) for _ in range(2)]
    wait_started(pruners)  # each pruner is at work (or done) while the renewal is still mid-read
    fakebin.open_gate("ticketctl")
    results = finish([renew, *pruners])
    assert all(c == 0 for c, _, _ in results), results
    assert json.loads(results[0][1])["renewed"] is True
    assert [r["key"] for r in claim_rows()] == ["AB-1"] and ticket_keys() == ["AB-1"]


def test_prune_beside_a_refresh_leaves_consistent_pools(tmp_path: Path, fakebin: FakeBins) -> None:
    cfg = config_file(tmp_path, REFRESH_CONFIG)
    for key in ("APP-1", "APP-2", "ZZ-9"):
        seed_ok(key, board=None)
        age(key, 60)
    seed_pool(fakebin)
    pruners = [start(prune_args(cfg)) for _ in range(2)]
    refresh = start(["--config", str(cfg), "refresh", "--json"])
    results = finish([refresh, *pruners])
    assert [c for c, _, _ in results] == [0, 0, 0], results
    left = ticket_keys()
    assert "ZZ-9" not in left  # in no pool: pruned whichever process came first
    members = {k for k, _b in member_rows()}
    assert members <= set(left)  # no member row without its ticket
    assert sql("PRAGMA integrity_check") == [("ok",)]
    assert {"APP-1", "APP-2"} <= members  # the refresh's own commit is never undone


INTERRUPTED = textwrap.dedent(
    """
    import os, signal, sys
    from ticket_queue import cli, retention, ticketstore
    retention.BATCH = 1
    real = ticketstore.delete_tickets
    count = [0]
    def spy(tx, site, keys):
        result = real(tx, site, keys)
        count[0] += 1
        if count[0] == 3:
            os.kill(os.getpid(), signal.SIGINT)  # lands inside the third batch's transaction
        return result
    ticketstore.delete_tickets = spy
    sys.exit(cli.main(sys.argv[1:]))
    """
)


def test_sigint_mid_prune_leaves_whole_batches_and_a_rerun_finishes(tmp_path: Path) -> None:
    cfg = config_file(tmp_path)
    for n in range(1, 11):
        seed_ok(f"AB-{n}", board=None)
        age(f"AB-{n}", 60)
        add_member(f"AB-{n}", "alpha")
        sql(
            "INSERT INTO aliases(site, alias_key, key) VALUES ('main', ?, ?)", f"OLD-{n}", f"AB-{n}"
        )
    proc = subprocess.Popen(
        [sys.executable, "-c", INTERRUPTED, *prune_args(cfg)],
        env=clean_env(Path(os.environ["HOME"])),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _out, err = proc.communicate(timeout=120)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)
    assert proc.returncode == 130 and "SIGINT" in err
    left = ticket_keys()
    assert len(left) == 8  # two batches committed, the third rolled back whole
    members = {k for k, _b in member_rows()}
    assert members <= set(left)  # no member row outlives its ticket
    assert {a for a, _k in alias_rows()} == {f"OLD-{k[3:]}" for k in left}
    assert all(k in left for _a, k in alias_rows())  # an alias goes with its ticket, in its batch
    assert sql("PRAGMA integrity_check") == [("ok",)]
    ((code, out, _),) = finish([start(prune_args(cfg))])
    assert code == 0 and json.loads(out)["removed"]["tickets"] == 8
    assert ticket_keys() == []
    assert [r["seq"] for r in events("prune")] == sorted(r["seq"] for r in events("prune"))
