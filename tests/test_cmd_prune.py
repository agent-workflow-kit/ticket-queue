"""``prune`` (issue #32): retention, the dead_grace release, orphans, --dry-run, bounds."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from ticket_queue import retention, ticketstore

from .golden import assert_golden
from .prunehelpers import (
    CONFIG,
    add_alias,
    add_board_row,
    add_claim,
    add_event,
    add_member,
    add_pin,
    add_rerank,
    add_skip,
    age,
    alias_rows,
    board_rows,
    claim_keys,
    config_file,
    dump,
    event_ids,
    events,
    fails,
    log_file_bytes,
    log_records,
    make_done,
    make_gone,
    member_rows,
    pin_keys,
    prune,
    removed,
    rerank_rows,
    seed_ok,
    skip_keys,
    sql,
    stamp,
    ticket_keys,
)


def test_an_empty_store_prunes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    body = prune(capsys, config_file(tmp_path))
    assert body["dry_run"] is False and removed(body) == {}
    assert body["warnings"] == []


def test_quiet_prints_nothing_on_success(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from .cmdhelpers import run

    code, out, err = run(capsys, config_file(tmp_path), "prune", "--quiet")
    assert (code, out, err) == (0, "", "")


def test_it_is_idempotent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1", board=None)
    age("AB-1", 31)
    assert removed(prune(capsys, cfg)) == {"tickets": 1}
    assert removed(prune(capsys, cfg)) == {}


# --- tickets ---------------------------------------------------------------------------------


def test_a_ticket_in_no_pool_goes_after_retention_tickets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1", board=None)
    seed_ok("AB-2", board=None)
    age("AB-1", 30 + 1 / 24 / 60)  # a minute past the boundary
    age("AB-2", 30 - 1 / 24 / 60)  # a minute inside it
    assert removed(prune(capsys, cfg)) == {"tickets": 1}
    assert ticket_keys() == ["AB-2"]


def test_a_pooled_ticket_is_kept_however_old(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")  # member of the enabled board zeta
    age("AB-1", 400)
    assert removed(prune(capsys, cfg)) == {}
    assert ticket_keys() == ["AB-1"]


def test_claim_pin_and_live_skip_keep_an_old_ticket(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    for key in ("AB-1", "AB-3", "AB-4", "AB-5"):
        seed_ok(key, board=None)
        age(key, 90)
    add_claim("AB-1")
    add_skip("AB-3")  # untimed
    add_skip("AB-4", until=__import__("datetime").timedelta(days=2))
    sql("INSERT INTO ticket_state(site, key, consecutive_failures) VALUES ('main','AB-5',2)")
    assert removed(prune(capsys, cfg)) == {}
    assert ticket_keys() == ["AB-1", "AB-3", "AB-4", "AB-5"]


def test_a_past_skip_is_swept_then_its_ticket_goes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1", board=None)
    age("AB-1", 90)
    sql(
        'INSERT INTO skips(site, key, source, "until", created_at) VALUES '
        "('main','AB-1','human',?,?)",
        stamp(hours=1),
        stamp(days=1),
    )
    assert removed(prune(capsys, cfg)) == {"tickets": 1}
    assert skip_keys() == [] and ticket_keys() == []


def test_a_ticket_with_zero_failures_loses_its_state_row(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1", board=None)
    age("AB-1", 90)
    sql("INSERT INTO ticket_state(site, key, consecutive_failures) VALUES ('main','AB-1',0)")
    assert removed(prune(capsys, cfg)) == {"tickets": 1}
    assert sql("SELECT count(*) FROM ticket_state") == [(0,)]


def test_member_rows_of_removed_and_excluded_boards_go(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)  # boards: zeta, mid enabled; alpha excluded
    seed_ok("AB-1")
    add_member("AB-1", "alpha")
    add_member("AB-1", "renamed-away")
    for name in ("zeta", "alpha", "renamed-away", "mid"):
        add_board_row(name)
    assert removed(prune(capsys, cfg)) == {"member_rows": 2}
    assert member_rows() == [("AB-1", "zeta")]
    assert board_rows() == ["mid", "zeta"]


def test_a_ticket_only_in_an_excluded_board_ages_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1", board="alpha")
    age("AB-1", 31)
    assert removed(prune(capsys, cfg)) == {"tickets": 1, "member_rows": 1}
    assert ticket_keys() == [] and member_rows() == []


def test_orphan_member_rows_and_dangling_aliases_go(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    add_member("AB-9", "zeta")  # no ticket row
    add_alias("AB-OLD-1", "AB-1")
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main','GONE-1','GONE-2')")
    assert removed(prune(capsys, cfg)) == {"member_rows": 1}
    assert alias_rows() == [("AB-OLD-1", "AB-1")]
    assert member_rows() == [("AB-1", "zeta")]


# --- re-rank results and events --------------------------------------------------------------


def test_expired_and_removed_board_rerank_results_go(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    add_rerank("zeta", "h1", expires_days=-1)  # in the future
    add_rerank("zeta", "h2", expires_days=1)  # expired
    add_rerank("zeta", "h3", expires_days=None)
    add_rerank("alpha", "h4", expires_days=-1)  # excluded board
    add_rerank("ghost", "h5", expires_days=-1)
    assert removed(prune(capsys, cfg)) == {"rerank_results": 3}
    assert rerank_rows() == [("zeta", "h1"), ("zeta", "h3")]


def test_old_events_go_and_undelivered_ones_get_a_final_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    add_event("ev-delivered-old", created_days=20, delivered_days=15, seq=1)
    add_event("ev-delivered-new", created_days=20, delivered_days=13, seq=2)
    add_event("ev-pending-old", created_days=15, seq=3)
    add_event("ev-pending-new", created_days=13, seq=4)
    assert removed(prune(capsys, cfg)) == {"events": 1, "events_expired": 1}
    # (a hook-less event that is still young is dropped by the delivery phase after the output)
    assert "ev-delivered-new" in event_ids()
    assert not {"ev-delivered-old", "ev-pending-old"} & set(event_ids())
    final = [r for r in events("hook_failed") if r["event_id"] == "ev-pending-old"]
    assert len(final) == 1 and final[0]["final"] is True


# --- claims ----------------------------------------------------------------------------------


def test_a_lapsed_claim_ends_with_a_lapse_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    add_claim("AB-1", ttl=__import__("datetime").timedelta(hours=-1))
    assert removed(prune(capsys, cfg)) == {"claims_lapsed": 1}
    assert claim_keys() == []
    (rec,) = events("release")
    assert rec["reason"] == "lapsed" and rec["actor"] == "auto:ticket-queue"
    assert rec["actor_source"] == "system" and rec["key"] == "AB-1"


def test_a_live_claim_is_never_released_by_the_lapse_test(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1")
    add_claim("AB-1")
    assert removed(prune(capsys, cfg)) == {}
    assert claim_keys() == ["AB-1"]


@pytest.mark.parametrize("days, released", [(8, True), (6.99, False), (7 + 1 / 1440, True)])
def test_dead_grace_boundary_for_a_done_ticket(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], days: float, released: bool
) -> None:
    cfg = config_file(tmp_path)
    make_done("AB-1", days)
    add_claim("AB-1", ttl=__import__("datetime").timedelta(days=20))
    out = removed(prune(capsys, cfg))
    assert out == ({"claims_released": 1} if released else {})
    assert claim_keys() == ([] if released else ["AB-1"])
    if released:
        (rec,) = events("release")
        assert rec["reason"] == "pruned" and rec["actor"] == "auto:ticket-queue"
        assert rec["holder"] == "agent-1" and rec["failed"] is False


def test_dead_grace_applies_to_a_gone_ticket_and_not_to_an_open_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import datetime

    cfg = config_file(tmp_path)
    make_gone("AB-1", 10)
    seed_ok("AB-2")
    age("AB-2", 100)
    add_claim("AB-1", ttl=datetime.timedelta(days=20))
    add_claim("AB-2", ttl=datetime.timedelta(days=20))
    assert removed(prune(capsys, cfg)) == {"claims_released": 1}
    assert claim_keys() == ["AB-2"]


def test_dead_grace_comes_from_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import datetime

    cfg = config_file(tmp_path, CONFIG + "claim:\n  dead_grace: 1d\n")
    make_done("AB-1", 2)
    add_claim("AB-1", ttl=datetime.timedelta(days=20))
    assert removed(prune(capsys, cfg)) == {"claims_released": 1}


def test_a_release_does_not_count_a_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import datetime

    cfg = config_file(tmp_path)
    make_done("AB-1", 9)
    add_claim("AB-1", ttl=datetime.timedelta(days=20))
    sql("INSERT INTO ticket_state(site, key, consecutive_failures) VALUES ('main','AB-1',2)")
    prune(capsys, cfg)
    assert sql("SELECT consecutive_failures FROM ticket_state") == [(2,)]


# --- pins ------------------------------------------------------------------------------------


def test_a_dormant_pin_is_dropped_after_retention_and_the_list_renumbers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1", board=None)
    age("AB-1", 31)
    seed_ok("AB-2", board=None)
    age("AB-2", 5)
    seed_ok("AB-3")  # pooled
    age("AB-3", 90)
    for n, key in enumerate(("AB-1", "AB-2", "AB-3"), 1):
        add_pin(key, n)
    prune(capsys, cfg)
    assert pin_keys() == [("AB-2", 1), ("AB-3", 2)]
    (rec,) = events("pin_dropped")
    assert rec["reason"] == "retention" and rec["key"] == "AB-1"
    assert "AB-1" not in ticket_keys()  # the pin went first, then the ticket


def test_a_dormant_pin_survives_the_sweep(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1", board=None)
    add_pin("AB-1", 1)
    prune(capsys, cfg)
    assert pin_keys() == [("AB-1", 1)]


# --- --dry-run and the log -------------------------------------------------------------------


def _world() -> None:
    import datetime

    seed_ok("AB-1", board=None)
    age("AB-1", 40)
    make_done("AB-2", 9)
    add_claim("AB-2", ttl=datetime.timedelta(days=20))
    seed_ok("AB-3")
    add_claim("AB-3", ttl=datetime.timedelta(hours=-3))
    seed_ok("AB-4", board=None)
    age("AB-4", 40)
    add_pin("AB-4", 1)
    sql(
        "INSERT INTO pins(site, key, pin_position, created_at, expires_at) "
        "VALUES ('main','AB-3',2,?,?)",
        stamp(days=1),
        stamp(hours=1),
    )
    add_member("AB-1", "alpha")
    add_rerank("ghost", "h", expires_days=-1)
    add_event("event-0001", created_days=20, delivered_days=16)
    add_event("event-0002", created_days=20, seq=2)


def test_dry_run_writes_nothing_and_reports_what_a_run_does(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    _world()
    before, log_before = dump(), log_file_bytes()
    dry = prune(capsys, cfg, "--dry-run")
    assert dump() == before and log_file_bytes() == log_before
    real = prune(capsys, cfg)
    assert dry["dry_run"] is True and real["dry_run"] is False
    assert dry["removed"] == real["removed"]
    assert removed(real) == {
        "tickets": 2,
        "member_rows": 1,
        "rerank_results": 1,
        "events": 1,
        "events_expired": 1,
        "claims_lapsed": 1,
        "claims_released": 1,
    }


def test_a_run_logs_one_prune_record_and_a_dry_run_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    _world()
    prune(capsys, cfg, "--dry-run")
    assert events("prune") == []
    body = prune(capsys, cfg)
    (rec,) = events("prune")
    assert rec["counts"] == body["removed"]
    assert rec["actor"] == "auto:ticket-queue" and rec["actor_source"] == "system"
    assert [r["seq"] for r in log_records()] == sorted(r["seq"] for r in log_records())


def test_golden_outputs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from .cmdhelpers import run

    cfg = config_file(tmp_path)
    _world()
    _, out, _ = run(capsys, cfg, "prune", "--dry-run")
    assert_golden("prune-dry-run.txt", out)
    _, out, _ = run(capsys, cfg, "prune", "--json")
    assert_golden("prune.json", out)
    _, out, _ = run(capsys, cfg, "prune")
    assert_golden("prune-nothing.txt", out)


def test_the_text_report(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from .cmdhelpers import run

    cfg = config_file(tmp_path)
    seed_ok("AB-1", board=None)
    age("AB-1", 40)
    _, out, _ = run(capsys, cfg, "prune")
    assert_golden("prune.txt", out)


# --- corrupt rows and bounds -----------------------------------------------------------------


def test_a_corrupt_row_does_not_abort_the_prune(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1", board=None)
    seed_ok("AB-2", board=None)
    seed_ok("AB-3", board=None)
    for key in ("AB-1", "AB-2", "AB-3"):
        age(key, 60)
    sql("UPDATE tickets SET ticket_json = '{not json' WHERE key = 'AB-2'")
    make_done("AB-4", 20)
    add_claim("AB-4", ttl=__import__("datetime").timedelta(days=20))
    sql("UPDATE claims SET labels_json = 'garbage'")
    body = prune(capsys, cfg)
    assert ticket_keys() == ["AB-4"]  # the corrupt row is old and unreferenced: it goes
    assert body["removed"]["tickets"] == 2
    assert body["removed"]["claims_released"] == 1


def test_a_corrupt_pooled_claim_ticket_is_skipped_not_fatal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    make_done("AB-1", 20)
    sql("UPDATE tickets SET ticket_json = '[1' WHERE key = 'AB-1'")
    add_claim("AB-1", ttl=__import__("datetime").timedelta(days=20))
    assert removed(prune(capsys, cfg)) == {}
    assert claim_keys() == ["AB-1"]


def test_every_transaction_is_bounded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config_file(tmp_path)
    for n in range(1, 11):
        key = f"AB-{n}"
        seed_ok(key, board=None)
        age(key, 60)
        add_member(key, "alpha")
    monkeypatch.setattr(retention, "BATCH", 3)
    sizes: list[int] = []
    real = ticketstore.delete_tickets

    def spy(tx, site, keys):  # type: ignore[no-untyped-def]
        keys = list(keys)
        sizes.append(len(keys))
        return real(tx, site, keys)

    monkeypatch.setattr(ticketstore, "delete_tickets", spy)
    body = prune(capsys, cfg)
    assert body["removed"]["tickets"] == 10 and body["removed"]["member_rows"] == 10
    assert sizes and max(sizes) <= 3 and sum(sizes) == 10
    assert ticket_keys() == [] and member_rows() == []


def test_an_interrupt_between_batches_leaves_whole_batches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config_file(tmp_path)
    for n in range(1, 8):
        seed_ok(f"AB-{n}", board=None)
        age(f"AB-{n}", 60)
        add_member(f"AB-{n}", "alpha")
    monkeypatch.setattr(retention, "BATCH", 2)
    real = ticketstore.delete_tickets
    calls = {"n": 0}

    def spy(tx, site, keys):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 3:
            raise KeyboardInterrupt
        return real(tx, site, keys)

    monkeypatch.setattr(ticketstore, "delete_tickets", spy)
    from ticket_queue.cli import main

    assert main(["--config", str(cfg), "prune"]) == 130
    capsys.readouterr()
    left = ticket_keys()
    assert len(left) == 3  # two batches of two committed, the third rolled back whole
    assert sql("PRAGMA integrity_check") == [("ok",)]
    monkeypatch.setattr(ticketstore, "delete_tickets", real)
    assert prune(capsys, cfg)["removed"]["tickets"] == 3


# --- review round 1 ---------------------------------------------------------------------------


def test_unreadable_lapsed_claims_do_not_stall_the_scan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config_file(tmp_path)
    monkeypatch.setattr(retention, "BATCH", 5)
    seed_ok("AB-1")
    add_claim("AB-1", ttl=timedelta(minutes=-1))
    for n in range(12):  # sort before the real one, match the GLOB, can never be read as a time
        key = f"BAD-{n}"
        add_claim(key)
        sql("UPDATE claims SET expires_at = ? WHERE key = ?", f"0000-01-{n + 1:02d}T00:00:00Z", key)
    body = prune(capsys, cfg)
    assert body["removed"]["claims_lapsed"] == 1
    assert "AB-1" not in claim_keys() and len(claim_keys()) == 12


def test_a_tombstone_with_a_failure_count_is_pruned(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1", board=None)
    seed_ok("AB-2", board=None)
    age("AB-2", 90)
    sql("UPDATE tickets SET hidden_at = ? WHERE key = 'AB-1'", stamp(days=1))
    for key in ("AB-1", "AB-2"):
        sql("INSERT INTO ticket_state(site, key, consecutive_failures) VALUES ('main',?,3)", key)
    prune(capsys, cfg)
    assert ticket_keys() == ["AB-2"]  # the visible ticket's counter keeps it, the tombstone goes
    assert sql("SELECT key FROM ticket_state") == [("AB-2",)]


def test_more_orphan_counters_than_a_batch_go_in_one_prune(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config_file(tmp_path)
    monkeypatch.setattr(retention, "BATCH", 3)
    for n in range(8):
        sql(
            "INSERT INTO ticket_state(site, key, consecutive_failures) VALUES ('main',?,1)",
            f"GONE-{n}",
        )
    prune(capsys, cfg)
    assert sql("SELECT count(*) FROM ticket_state") == [(0,)]


def test_a_locked_store_exits_12_unavailable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from ticket_queue import cmd_prune, statedir

    cfg = config_file(tmp_path)
    sql("SELECT 1")
    monkeypatch.setattr(cmd_prune, "DEFAULT_BUSY_TIMEOUT_MS", 200)
    db = sqlite3.connect(statedir.state_directory() / "state.db", isolation_level=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        fails(capsys, cfg, "prune", code=12, error="unavailable", reason="contended")
    finally:
        db.execute("ROLLBACK")
        db.close()


@pytest.mark.parametrize("column", ["key", "site"])
def test_a_ticket_whose_site_or_key_is_not_utf8_is_pruned_when_old_and_never_crashes(
    column: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    for key in ("AB-1", "AB-2", "AB-3"):
        seed_ok(key, board=None)
    age("AB-1", 31)
    age("AB-2", 31)
    age("AB-3", 1)
    sql(f"UPDATE tickets SET {column} = CAST(x'ff41' AS TEXT) WHERE key = 'AB-2'")
    assert removed(prune(capsys, cfg)) == {"tickets": 1}  # the junk row is not counted or named
    assert sql("SELECT count(*) FROM tickets")[0][0] == 1
    assert ticket_keys() == ["AB-3"]


@pytest.mark.parametrize("column", ["key", "site"])
def test_a_recent_ticket_whose_site_or_key_is_not_utf8_is_left_alone(
    column: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    seed_ok("AB-1", board=None)
    age("AB-1", 1)
    sql(f"UPDATE tickets SET {column} = CAST(x'ff41' AS TEXT) WHERE key = 'AB-1'")
    assert removed(prune(capsys, cfg)) == {}
    assert sql("SELECT count(*) FROM tickets")[0][0] == 1
