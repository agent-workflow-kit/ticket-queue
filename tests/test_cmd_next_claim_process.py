"""Real processes running ``next --claim`` (issue #27): a race and a SIGINT mid-scan."""

from __future__ import annotations

import json
import signal
from pathlib import Path
from typing import Any

from .claimhelpers import FakeBins, claim_rows, config_file, good, live, sql
from .readhelpers import seed_ok
from .test_cmd_claim_process import finish, start


def slow_get(tickets: list[dict[str, Any]], times: int) -> dict[str, Any]:
    return {
        "match": ["get"],
        "gate": True,  # both scanners sit in the read before either is let through
        "stdout": {"tickets": tickets, "errors": []},
        "unchecked": True,
        "times": times,
    }


def argv(cfg: Path, holder: str) -> list[str]:
    return ["--config", str(cfg), "next", "--claim", "--holder", holder, "--json"]


def test_two_scanners_get_different_tickets(tmp_path: Path, fakebin: FakeBins) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    seed_ok("AB-2")
    both = [good("AB-1"), good("AB-2")]
    live(fakebin, *both, responses=[slow_get(both, 2)])
    procs = [start(argv(cfg, h)) for h in ("h1", "h2")]
    fakebin.wait_gated("ticketctl", count=2)  # both listed the same candidates before any claim
    fakebin.open_gate("ticketctl")
    results = finish(procs)
    assert [c for c, _, _ in results] == [0, 0], results
    won = sorted(json.loads(o)["claim"]["key"] for _, o, _ in results)
    assert won == ["AB-1", "AB-2"]
    assert sorted(r["key"] for r in claim_rows()) == ["AB-1", "AB-2"]


def test_two_scanners_one_ticket_one_wins_and_the_loser_passes_it_over(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    only = [good("AB-1")]
    live(fakebin, *only, responses=[slow_get(only, 2)])
    procs = [start(argv(cfg, h)) for h in ("h1", "h2")]
    fakebin.wait_gated("ticketctl", count=2)
    fakebin.open_gate("ticketctl")
    results = finish(procs)
    assert sorted(c for c, _, _ in results) == [0, 22], results
    lost = [json.loads(o) for c, o, _ in results if c == 22][0]
    assert [(p["key"], p["reason"]) for p in lost["passed_over"]] == [("AB-1", "claimed")]
    assert lost["claim"] is None and len(claim_rows()) == 1


def test_sigint_during_the_scan_leaves_no_claim(tmp_path: Path, fakebin: FakeBins) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    hang = {
        "match": ["get"],
        "gate": True,  # blocked in the scan until signalled (the gate is never opened)
        "stdout": {"tickets": [], "errors": []},
        "unchecked": True,
    }
    live(fakebin, responses=[hang])
    proc = start(["--config", str(cfg), "next", "--claim", "--holder", "h"])
    try:
        fakebin.wait_gated("ticketctl")
        proc.send_signal(signal.SIGINT)
        code = proc.wait(timeout=60)
    finally:
        finish([proc])
    assert code == 130
    assert claim_rows() == [] and sql("SELECT count(*) FROM claims") == [(0,)]
