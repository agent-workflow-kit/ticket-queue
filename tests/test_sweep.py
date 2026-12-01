"""The housekeeping sweep (issue #32): what every state-changing command does first."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from .fakes import FakeBins
from .manualhelpers import ok
from .prunehelpers import (
    CONFIG,
    add_claim,
    add_pin,
    add_rerank,
    add_skip,
    claim_keys,
    config_file,
    dump,
    events,
    log_file_bytes,
    make_done,
    make_gone,
    pin_keys,
    rerank_rows,
    seed_ok,
    skip_keys,
    sql,
    stamp,
    ticket_keys,
)

HIDDEN = CONFIG + "hidden:\n  projects: [SECRET]\n"


def sweep(capsys: pytest.CaptureFixture[str], cfg: Path, *flags: str) -> None:
    ok(capsys, cfg, "unskip", "ZZ-99", *flags, schema="unskip")


def pin_at(key: str, position: int, *, expires: timedelta | None = None) -> None:
    add_pin(key, position, expires=expires)


def test_a_lapsed_claim_ends_with_a_system_lapse_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    seed_ok("AB-2")
    add_claim("AB-1", ttl=timedelta(minutes=-1))
    add_claim("AB-2")
    sweep(capsys, cfg)
    assert claim_keys() == ["AB-2"]
    (rec,) = events("release")
    assert (rec["key"], rec["reason"], rec["actor"], rec["actor_source"]) == (
        "AB-1",
        "lapsed",
        "auto:ticket-queue",
        "system",
    )
    assert rec["failed"] is False and rec["holder"] == "agent-1"


def test_a_claim_at_the_boundary_is_lapsed_exactly_at_expiry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    seed_ok("AB-2")
    add_claim("AB-1", ttl=timedelta(seconds=-1))  # ended a second ago
    add_claim("AB-2", ttl=timedelta(minutes=2))  # a margin the command's own clock cannot cross
    sweep(capsys, cfg)
    assert claim_keys() == ["AB-2"]


def test_pins_drop_for_expiry_done_and_gone_with_their_reasons(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    make_done("AB-2", 1)
    make_gone("AB-3", 1)
    seed_ok("AB-4")
    seed_ok("AB-5", board=None)  # dormant: no pool
    for n, key in enumerate(("AB-1", "AB-2", "AB-3", "AB-4", "AB-5"), 1):
        pin_at(key, n, expires=timedelta(hours=-1) if key == "AB-1" else None)
    sweep(capsys, cfg)
    assert pin_keys() == [("AB-4", 1), ("AB-5", 2)]
    got = {r["key"]: r["reason"] for r in events("pin_dropped")}
    assert got == {"AB-1": "expired", "AB-2": "done", "AB-3": "gone"}


def test_an_expired_pin_wins_over_a_done_ticket_in_the_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    make_done("AB-1", 1)
    pin_at("AB-1", 1, expires=timedelta(hours=-1))
    sweep(capsys, cfg)
    assert [r["reason"] for r in events("pin_dropped")] == ["expired"]


def test_a_dormant_pin_survives(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1", board=None)
    pin_at("AB-1", 1)
    sweep(capsys, cfg)
    assert pin_keys() == [("AB-1", 1)] and events("pin_dropped") == []


def test_skips_past_until_are_deleted_without_a_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    seed_ok("AB-2")
    seed_ok("AB-3")
    add_skip("AB-1", until=timedelta(hours=-1))
    add_skip("AB-2", until=timedelta(hours=2))
    add_skip("AB-3")
    sweep(capsys, cfg)
    assert skip_keys() == ["AB-2", "AB-3"] and events("skip", "unskip") == []


def test_the_sweep_is_idempotent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    add_claim("AB-1", ttl=timedelta(minutes=-1))
    make_done("AB-2", 1)
    pin_at("AB-2", 1)
    sweep(capsys, cfg)
    after_first, log_first = dump(), log_file_bytes()
    sweep(capsys, cfg)
    assert dump() == after_first and log_file_bytes() == log_first


@pytest.mark.parametrize("command", [["unskip", "ZZ-99"], ["unpin", "ZZ-99"]])
def test_dry_run_writes_nothing_log_included(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    add_claim("AB-1", ttl=timedelta(minutes=-1))
    make_done("AB-2", 1)
    pin_at("AB-2", 1)
    add_skip("AB-1", until=timedelta(hours=-1))
    before, log = dump(), log_file_bytes()
    ok(capsys, cfg, *command, "--dry-run", schema=command[0])
    assert dump() == before and log_file_bytes() == log


def test_every_writing_command_sweeps_first(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    for n, argv in enumerate((["release", "ZZ-99"], ["unpin", "ZZ-99"], ["unskip", "ZZ-99"]), 1):
        key = f"CD-{n}"
        seed_ok(key)
        add_claim(key, ttl=timedelta(minutes=-1))
        ok(capsys, cfg, *argv, schema=argv[0])
        assert key not in claim_keys()


# --- the hidden digest -----------------------------------------------------------------------


def test_a_changed_hidden_list_tombstones_rows_and_drops_naming_rerank_results(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plain = config_file(tmp_path)
    seed_ok("AB-1")
    seed_ok("SECRET-1")
    add_rerank("zeta", "h1", expires_days=-1, keys=["AB-1", "SECRET-1"])
    add_rerank("zeta", "h2", expires_days=-1, keys=["AB-1"])
    sweep(capsys, plain)  # stores the digest of the empty lists
    assert sql("SELECT hidden_at IS NULL FROM tickets WHERE key = 'SECRET-1'") == [(1,)]
    hidden = config_file(tmp_path, HIDDEN)
    sweep(capsys, hidden)
    assert sql("SELECT key, hidden_at IS NOT NULL FROM tickets ORDER BY key") == [
        ("AB-1", 0),
        ("SECRET-1", 1),
    ]
    assert rerank_rows() == [("zeta", "h2")]
    assert "title" not in sql("SELECT ticket_json FROM tickets WHERE key = 'SECRET-1'")[0][0]


def test_an_unchanged_hidden_list_is_a_no_op(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path, HIDDEN)
    seed_ok("AB-1")
    sweep(capsys, cfg)
    seed_ok("SECRET-2")  # stored in full after the digest was recorded: not swept again
    add_rerank("zeta", "h1", expires_days=-1, keys=["SECRET-2"])
    sweep(capsys, cfg)
    assert sql("SELECT hidden_at IS NULL FROM tickets WHERE key = 'SECRET-2'") == [(1,)]
    assert rerank_rows() == [("zeta", "h1")]


def test_a_hidden_lapsed_claim_ends_silently(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path, HIDDEN)
    seed_ok("SECRET-1")
    seed_ok("AB-1")
    add_claim("SECRET-1", ttl=timedelta(minutes=-1))
    add_claim("AB-1", ttl=timedelta(minutes=-1))
    sweep(capsys, cfg)
    assert claim_keys() == []
    assert [r["key"] for r in events("release")] == ["AB-1"]


def test_a_hidden_pin_ends_only_by_expiry_and_silently(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path, HIDDEN)
    for n, key in enumerate(("SECRET-1", "SECRET-2", "SECRET-3"), 1):
        seed_ok(key)
        pin_at(key, n, expires=timedelta(hours=-1) if key == "SECRET-2" else None)
    sql("UPDATE tickets SET gone_at = ?, state_since = ? WHERE key = 'SECRET-3'", stamp(), stamp())
    sweep(capsys, cfg)
    assert [k for k, _ in pin_keys()] == ["SECRET-1", "SECRET-3"]  # a hidden pin is never done/gone
    assert events("pin_dropped") == []
    assert [p for _, p in pin_keys()] == [1, 2]


def test_a_damaged_row_becomes_a_tombstone_not_a_crash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path, HIDDEN)
    seed_ok("AB-1")
    seed_ok("AB-2")
    sql("UPDATE tickets SET ticket_json = '{broken' WHERE key = 'AB-1'")
    sweep(capsys, cfg)
    assert sql("SELECT key, hidden_at IS NOT NULL FROM tickets ORDER BY key") == [
        ("AB-1", 1),
        ("AB-2", 0),
    ]
    assert ticket_keys() == ["AB-1", "AB-2"]


def test_refresh_sweeps_first_but_not_in_a_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    from .refreshhelpers import CONFIG as REFRESH_CONFIG
    from .refreshhelpers import refresh, seed_pool

    cfg = config_file(tmp_path, REFRESH_CONFIG)
    seed_pool(fakebin)
    seed_ok("AB-1")
    add_claim("AB-1", ttl=timedelta(minutes=-1))
    code, _, _ = refresh(capsys, cfg, "--dry-run")
    assert code == 0 and claim_keys() == ["AB-1"] and events("release") == []
    code, _, _ = refresh(capsys, cfg)
    assert code == 0 and claim_keys() == []
    assert [r["reason"] for r in events("release")] == ["lapsed"]
