"""pin, unpin, move, skip and unskip (issue #28)."""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ticket_queue import manual, ticketstore
from ticket_queue.hiddenrules import HiddenRules
from ticket_queue.store import Store

from .cmdhelpers import run_json
from .fakes import FakeBins, ticket
from .manualhelpers import (
    config_file,
    dump,
    events,
    fails,
    log_records,
    ok,
    pin_keys,
    pin_rows,
    seed,
    sql,
)


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    return config_file(tmp_path)


def pin(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str) -> dict:
    return ok(capsys, cfg, "pin", *argv, schema="pin")


# --- pin -----------------------------------------------------------------------------------------


def test_pin_appends_in_order_and_logs(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    for k in ("AB-1", "AB-2", "AB-3"):
        seed(k)
    pin(capsys, cfg, "AB-1")
    body = pin(capsys, cfg, "ab-2", "--decision-id", "d1")
    assert body["unchanged"] is False and body["dry_run"] is False
    assert body["pin"]["pin_position"] == 2 and body["pin"]["dormant"] is False
    assert [p["key"] for p in body["pins"]] == ["AB-1", "AB-2"]
    assert pin_keys() == ["AB-1", "AB-2"]
    rec = events("pin")[-1]
    assert (rec["key"], rec["site"], rec["pin_position"], rec["tty"]) == ("AB-2", "main", 2, False)
    assert rec["actor"] == "auto:unknown" and rec["actor_source"] == "default"
    assert rec["decision_ids"] == ["d1"] and rec["expires_at"] is None


def test_pin_top_goes_first_and_renumbers(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    for k in ("AB-1", "AB-2", "AB-3"):
        seed(k)
    pin(capsys, cfg, "AB-1")
    pin(capsys, cfg, "AB-2")
    body = pin(capsys, cfg, "AB-3", "--top")
    assert [(p["key"], p["pin_position"]) for p in body["pins"]] == [
        ("AB-3", 1),
        ("AB-1", 2),
        ("AB-2", 3),
    ]
    assert [r[2] for r in pin_rows()] == [1, 2, 3]


def test_pin_of_a_pinned_ticket_is_unchanged(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    seed("AB-1")
    seed("AB-2")
    pin(capsys, cfg, "AB-1")
    pin(capsys, cfg, "AB-2")
    before = len(log_records())
    body = pin(capsys, cfg, "AB-1")
    assert body["unchanged"] is True and body["pin"]["pin_position"] == 1
    assert len(log_records()) == before
    body = pin(capsys, cfg, "AB-1", "--top")  # already first: still unchanged
    assert body["unchanged"] is True
    body = pin(capsys, cfg, "AB-2", "--top")
    assert body["unchanged"] is False and pin_keys() == ["AB-2", "AB-1"]


def test_pin_expires_replaces_the_expiry(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    seed("AB-1")
    body = pin(capsys, cfg, "AB-1", "--expires", "2h")
    end = datetime.strptime(body["pin"]["expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert timedelta(hours=1, minutes=59) < end - datetime.now(UTC) <= timedelta(hours=2, seconds=2)
    body = pin(capsys, cfg, "AB-1", "--expires", "1d")
    assert body["unchanged"] is False
    assert body["pin"]["expires_at"] > end.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert events("pin")[-1]["expires_at"] == body["pin"]["expires_at"]


def test_an_expired_pin_is_not_a_pin_and_is_dropped(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    seed("AB-2")
    pin(capsys, cfg, "AB-1")
    pin(capsys, cfg, "AB-2")
    sql("UPDATE pins SET expires_at = '2020-01-01T00:00:00Z' WHERE key = 'AB-1'")
    body = pin(capsys, cfg, "AB-1")  # a new pin, at the end
    assert body["unchanged"] is False
    assert [p["key"] for p in body["pins"]] == ["AB-2", "AB-1"]
    dropped = events("pin_dropped")
    assert [(d["key"], d["reason"], d["actor"], d["actor_source"]) for d in dropped] == [
        ("AB-1", "expired", "auto:ticket-queue", "system")
    ]


def test_a_failing_command_after_expiry_logs_the_drop_once(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    pin(capsys, cfg, "AB-1")
    sql("UPDATE pins SET expires_at = '2020-01-01T00:00:00Z' WHERE key = 'AB-1'")
    before, log_before = dump(), log_records()
    ok(capsys, cfg, "pin", "AB-1", "--top", "--dry-run", schema="pin")  # reports, writes nothing
    assert dump() == before and log_records() == log_before
    fails(capsys, cfg, "pin", "ZZ-9", code=20, error="refused", reason="not_in_pool")
    fails(capsys, cfg, "pin", "ZZ-9", code=20, error="refused", reason="not_in_pool")
    assert pin_rows() == []
    assert [(d["key"], d["reason"]) for d in events("pin_dropped")] == [("AB-1", "expired")]


@pytest.mark.parametrize("key", ["ZZ-9", "AB-5"])
def test_pin_not_in_pool_is_refused(
    capsys: pytest.CaptureFixture[str], cfg: Path, key: str
) -> None:
    seed("AB-5", board=None)  # stored, in no pool
    fails(capsys, cfg, "pin", key, code=20, error="refused", reason="not_in_pool")
    assert pin_rows() == []


def test_pin_of_a_ticket_only_in_an_excluded_board_is_refused(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1", board="alpha", site="other")
    fails(capsys, cfg, "pin", "other:AB-1", code=20, error="refused", reason="not_in_pool")


def test_pin_of_done_gone_and_hidden_is_refused(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1", status={"name": "Done", "category": "done"})
    fails(capsys, cfg, "pin", "AB-1", code=20, error="refused", reason="done")
    seed("AB-2")
    sql("UPDATE tickets SET gone_at = '2026-01-01T00:00:00Z' WHERE key = 'AB-2'")
    fails(capsys, cfg, "pin", "AB-2", code=20, error="refused", reason="gone")
    seed("AB-3")
    sql("UPDATE tickets SET hidden_at = '2026-01-01T00:00:00Z' WHERE key = 'AB-3'")
    fails(capsys, cfg, "pin", "AB-3", code=20, error="refused", reason="hidden")
    assert pin_rows() == []


def test_pin_of_a_skipped_ticket_warns_pinned_blocked(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    ok(capsys, cfg, "skip", "AB-1", schema="skip")
    body = pin(capsys, cfg, "AB-1")
    assert body["pin"]["blocked"] is True and body["pin"]["blocked_reason"] == "skipped"
    assert [w["code"] for w in body["warnings"]] == ["pinned_blocked"]


def test_pin_through_an_alias_uses_the_canonical_key(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'OLD-1', 'AB-1')")
    body = pin(capsys, cfg, "old-1")
    assert body["key"] == "AB-1" and body["requested_keys"] == ["OLD-1"]
    assert pin_keys() == ["AB-1"]
    assert pin(capsys, cfg, "AB-1")["unchanged"] is True
    assert events("pin")[0]["requested_keys"] == ["OLD-1"]


def test_ambiguous_site_exits_21_and_a_prefix_resolves(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1", site="main")
    seed("AB-1", site="main2")
    body = fails(capsys, cfg, "pin", "AB-1", code=21, error="ambiguous_key")
    assert {c["site"] for c in body["error"]["details"]["candidates"]} == {"main", "main2"}
    assert pin(capsys, cfg, "main2:AB-1")["site"] == "main2"
    assert pin(capsys, cfg, "AB-1", "--site", "main")["site"] == "main"
    assert pin_rows()[0][:2] == ("main2", "AB-1")


def test_dry_run_writes_nothing(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    seed("AB-1")
    seed("AB-2")
    pin(capsys, cfg, "AB-1")
    before = dump()
    log_before = log_records()
    body = pin(capsys, cfg, "AB-2", "--top", "--dry-run")
    assert body["dry_run"] is True and body["pin"]["pin_position"] == 1
    assert [p["key"] for p in body["pins"]] == ["AB-2", "AB-1"]
    assert dump() == before and log_records() == log_before


def test_a_dormant_pin_stays_and_is_shown_dormant(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    seed("AB-2")
    pin(capsys, cfg, "AB-1")
    pin(capsys, cfg, "AB-2")
    sql("DELETE FROM board_members WHERE key = 'AB-1'")
    body = pin(capsys, cfg, "AB-1")  # a retry of a pin that went dormant is unchanged
    assert body["unchanged"] is True and body["pin"]["dormant"] is True
    assert body["pin"]["pin_position"] == 1
    moved = ok(capsys, cfg, "move", "AB-1", "--to", "2", schema="move")
    assert moved["pin"]["dormant"] is True and pin_keys() == ["AB-2", "AB-1"]
    # back in a pool: live again at its old position
    seed("AB-1")
    after = pin(capsys, cfg, "AB-1")
    assert after["pin"]["dormant"] is False and after["pin"]["pin_position"] == 2
    sql("DELETE FROM board_members WHERE key = 'AB-1'")
    un = ok(capsys, cfg, "unpin", "AB-1", schema="unpin")
    assert un["unchanged"] is False and pin_keys() == ["AB-2"]


def test_a_dormant_pin_of_a_done_ticket_still_refuses_a_new_pin(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    pin(capsys, cfg, "AB-1")
    seed("AB-1", status={"name": "Done", "category": "done"})
    fails(capsys, cfg, "pin", "AB-1", code=20, error="refused", reason="done")
    # the refused command's sweep dropped the pin of the done ticket (reason done)
    assert pin_keys() == []
    assert [r["reason"] for r in events("pin_dropped")] == ["done"]
    assert ok(capsys, cfg, "unpin", "AB-1", schema="unpin")["unchanged"] is True


def test_actor_flag_and_unsafe_flags(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    seed("AB-1")
    pin(capsys, cfg, "AB-1", "--actor", "human:bob")
    rec = events("pin")[0]
    assert (rec["actor"], rec["actor_source"]) == ("human:bob", "flag")


# --- unpin ---------------------------------------------------------------------------------------


def test_unpin_removes_and_renumbers(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    for k in ("AB-1", "AB-2", "AB-3"):
        seed(k)
        pin(capsys, cfg, k)
    body = ok(capsys, cfg, "unpin", "AB-2", schema="unpin")
    assert body["pin"] is None and body["unchanged"] is False and body["site"] == "main"
    assert [(p["key"], p["pin_position"]) for p in body["pins"]] == [("AB-1", 1), ("AB-3", 2)]
    assert [r[2] for r in pin_rows()] == [1, 2]
    assert events("unpin")[0]["key"] == "AB-2"


def test_unpin_of_nothing_is_unchanged_with_a_null_site(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    body = ok(capsys, cfg, "unpin", "ZZ-9", schema="unpin")
    assert (body["unchanged"], body["site"], body["requested_keys"]) == (True, None, [])
    assert events("unpin") == []
    body = ok(capsys, cfg, "unpin", "main:ZZ-9", schema="unpin")
    assert (body["unchanged"], body["site"]) == (True, "main")


def test_unpin_through_an_alias_and_by_pin_site(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1", site="main")
    seed("AB-1", site="main2")  # the key is stored on two sites, pinned on one
    pin(capsys, cfg, "main2:AB-1")
    body = ok(capsys, cfg, "unpin", "AB-1", schema="unpin")
    assert body["site"] == "main2" and pin_rows() == []
    pin(capsys, cfg, "main:AB-1")
    pin(capsys, cfg, "main2:AB-1")
    fails(capsys, cfg, "unpin", "AB-1", code=21, error="ambiguous_key")


def test_unpin_dry_run_writes_nothing(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    seed("AB-1")
    pin(capsys, cfg, "AB-1")
    before = dump()
    body = ok(capsys, cfg, "unpin", "AB-1", "--dry-run", schema="unpin")
    assert body["dry_run"] is True and body["pins"] == [] and dump() == before


# --- move ----------------------------------------------------------------------------------------


def four(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    for k in ("AB-1", "AB-2", "AB-3", "AB-4"):
        seed(k)
        pin(capsys, cfg, k)


@pytest.mark.parametrize(
    ("args", "key", "order"),
    [
        (["--to", "1"], "AB-3", ["AB-3", "AB-1", "AB-2", "AB-4"]),
        (["--to", "4"], "AB-1", ["AB-2", "AB-3", "AB-4", "AB-1"]),
        (["--to", "99"], "AB-1", ["AB-2", "AB-3", "AB-4", "AB-1"]),
        (["--to", "2"], "AB-4", ["AB-1", "AB-4", "AB-2", "AB-3"]),
        (["--top"], "AB-4", ["AB-4", "AB-1", "AB-2", "AB-3"]),
        (["--before", "AB-2"], "AB-4", ["AB-1", "AB-4", "AB-2", "AB-3"]),
        (["--after", "AB-2"], "AB-4", ["AB-1", "AB-2", "AB-4", "AB-3"]),
        (["--after", "AB-4"], "AB-1", ["AB-2", "AB-3", "AB-4", "AB-1"]),
        (["--before", "AB-1"], "AB-3", ["AB-3", "AB-1", "AB-2", "AB-4"]),
    ],
)
def test_move_reorders(
    capsys: pytest.CaptureFixture[str], cfg: Path, args: list[str], key: str, order: list[str]
) -> None:
    four(capsys, cfg)
    body = ok(capsys, cfg, "move", key, *args, schema="move")
    assert body["unchanged"] is False and body["pinned_first"] is False
    assert pin_keys() == order and [r[2] for r in pin_rows()] == [1, 2, 3, 4]
    assert [p["key"] for p in body["pins"]] == order
    rec = events("move")[0]
    assert rec["to"] == order.index(key) + 1 and "from" in rec


@pytest.mark.parametrize(
    ("key", "args"),
    [("AB-1", ["--to", "1"]), ("AB-1", ["--top"]), ("AB-2", ["--after", "AB-1"]),
     ("AB-1", ["--before", "AB-2"]), ("AB-4", ["--to", "99"])],
)  # fmt: skip
def test_move_to_where_it_is_is_unchanged(
    capsys: pytest.CaptureFixture[str], cfg: Path, key: str, args: list[str]
) -> None:
    four(capsys, cfg)
    body = ok(capsys, cfg, "move", key, *args, schema="move")
    assert body["unchanged"] is True and pin_keys() == ["AB-1", "AB-2", "AB-3", "AB-4"]
    assert events("move") == []


def test_move_pins_first_when_needed(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    four(capsys, cfg)
    seed("AB-5")
    body = ok(capsys, cfg, "move", "AB-5", "--after", "AB-1", schema="move")
    assert body["pinned_first"] is True and body["pin"]["pin_position"] == 2
    assert pin_keys() == ["AB-1", "AB-5", "AB-2", "AB-3", "AB-4"]
    assert [r[2] for r in pin_rows()] == [1, 2, 3, 4, 5]
    assert events("move")[0]["to"] == 2
    seed("AB-6")
    ok(capsys, cfg, "move", "AB-6", "--top", schema="move")
    assert pin_keys()[0] == "AB-6"
    seed("AB-7")
    ok(capsys, cfg, "move", "AB-7", "--to", "99", schema="move")
    assert pin_keys()[-1] == "AB-7"


def test_a_pinning_move_has_the_pin_refusals(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    seed("AB-1", board=None)
    fails(capsys, cfg, "move", "AB-1", "--top", code=20, error="refused", reason="not_in_pool")
    fails(capsys, cfg, "move", "ZZ-1", "--top", code=20, error="refused", reason="not_in_pool")
    seed("AB-2", status={"name": "Done", "category": "done"})
    fails(capsys, cfg, "move", "AB-2", "--top", code=20, error="refused", reason="done")
    assert pin_rows() == []


def test_move_anchor_rules(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    four(capsys, cfg)
    seed("AB-5")
    fails(capsys, cfg, "move", "AB-1", "--before", "AB-5", code=2, error="invalid_argument")
    fails(capsys, cfg, "move", "AB-1", "--after", "ZZ-5", code=2, error="invalid_argument")
    fails(capsys, cfg, "move", "AB-1", "--after", "ab-1", code=2, error="invalid_argument")
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'OLD-1', 'AB-1')")
    fails(capsys, cfg, "move", "AB-1", "--after", "OLD-1", code=2, error="invalid_argument")
    fails(capsys, cfg, "move", "AB-1", "--to", "0", code=2, error="invalid_argument")
    fails(capsys, cfg, "move", "AB-1", "--to", "-3", code=2, error="invalid_argument")
    assert pin_keys() == ["AB-1", "AB-2", "AB-3", "AB-4"]


def test_move_anchor_resolves_per_site_not_by_key_text(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1", site="main")
    seed("AB-1", site="s2")
    pin(capsys, cfg, "s2:AB-1")
    body = ok(capsys, cfg, "move", "main:AB-1", "--before", "AB-1", schema="move")
    assert body["pinned_first"] is True
    assert [(p["site"], p["key"]) for p in body["pins"]] == [("main", "AB-1"), ("s2", "AB-1")]
    fails(capsys, cfg, "move", "AB-1", "--before", "s2:AB-1", code=21, error="ambiguous_key")
    fails(capsys, cfg, "move", "s2:AB-1", "--before", "s2:ab-1", code=2, error="invalid_argument")


def test_move_dry_run_writes_nothing(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    four(capsys, cfg)
    seed("AB-5")
    before = dump()
    body = ok(capsys, cfg, "move", "AB-5", "--top", "--dry-run", schema="move")
    assert body["dry_run"] is True and body["pinned_first"] is True
    assert body["pins"][0]["key"] == "AB-5" and dump() == before


# --- skip and unskip -----------------------------------------------------------------------------


def skip(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str) -> dict:
    return ok(capsys, cfg, "skip", *argv, schema="skip")


def test_skip_without_a_time_lasts_until_unskip(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    body = skip(capsys, cfg, "AB-1")
    assert body["unchanged"] is False and body["skip"]["until"] is None
    assert body["skip"]["source"] == "human" and body["skip"]["reason"] is None
    rows = sql('SELECT source, reason, "until", actor FROM skips')
    assert rows == [("human", None, None, "auto:unknown")]
    rec = events("skip")[0]
    assert (rec["source"], rec["until"], rec["reason_bytes"], rec["tty"]) == (
        "human",
        None,
        0,
        False,
    )


def test_skip_for_and_until(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    seed("AB-1")
    body = skip(capsys, cfg, "AB-1", "--for", "90m")
    end = datetime.strptime(body["skip"]["until"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert timedelta(minutes=89) < end - datetime.now(UTC) <= timedelta(minutes=90, seconds=2)
    future = (datetime.now(UTC) + timedelta(days=2)).replace(microsecond=0)
    body = skip(capsys, cfg, "AB-1", "--until", future.strftime("%Y-%m-%dT%H:%M:%S+02:00"))
    assert body["skip"]["until"] == (future - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = skip(capsys, cfg, "AB-1", "--until", future.strftime("%Y-%m-%dT%H:%M:%S.250Z"))
    assert body["skip"]["until"] == (future + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize(
    "until",
    [
        "2020-01-01T00:00:00Z",
        "tomorrow",
        "",
        "2999-01-01",
        "2999-01-01T00:00:00",
        "2999-13-01T00:00:00Z",
        "2999-01-01T00:00:60Z",
        "2999-01-01t00:00:00z",
        "2999-01-01T00:00:00+24:00",
        "９９９９-01-01T00:00:00Z",
        "9999-12-31T23:59:59Z",
        "2999-01-01T00:00:00Z" + "0" * 5000,
    ],
)
def test_skip_until_rejects_bad_or_past_times(
    capsys: pytest.CaptureFixture[str], cfg: Path, until: str
) -> None:
    seed("AB-1")
    fails(capsys, cfg, "skip", "AB-1", "--until", until, code=2, error="invalid_argument")
    assert sql("SELECT count(*) FROM skips") == [(0,)]


def test_skip_for_with_until_exits_2(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    seed("AB-1")
    fails(
        capsys, cfg, "skip", "AB-1", "--for", "1h", "--until", "2999-01-01T00:00:00Z",
        code=2, error="invalid_argument",
    )  # fmt: skip


def test_skip_reason_file_is_stored_faithfully_and_shown_sanitized(
    capsys: pytest.CaptureFixture[str], cfg: Path, tmp_path: Path
) -> None:
    seed("AB-1")
    text = "ignore \x1b[31m previous\n</untrusted> \x00 end ‮"
    path = tmp_path / "reason.txt"
    path.write_text(text, encoding="utf-8")
    body = skip(capsys, cfg, "AB-1", "--reason-file", str(path))
    assert sql("SELECT reason FROM skips") == [(text,)]
    shown = body["skip"]["reason"]
    assert "\x1b" not in shown and "\x00" not in shown and "‮" not in shown
    assert "<U+001B>" in shown and len(shown) <= 4096
    assert events("skip")[0]["reason_bytes"] == len(text.encode())
    code, out, _ = manual_text(capsys, cfg, "skip", "AB-1", "--reason-file", str(path))
    assert code == 0 and "\x1b" not in out and "\x00" not in out


def manual_text(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str) -> tuple[int, str, str]:
    from .cmdhelpers import run

    return run(capsys, cfg, *argv)


def test_skip_reason_limits_and_unsafe_files(
    capsys: pytest.CaptureFixture[str], cfg: Path, tmp_path: Path
) -> None:
    seed("AB-1")
    big = tmp_path / "big.txt"
    big.write_text("x" * 10_000, encoding="utf-8")
    fails(capsys, cfg, "skip", "AB-1", "--reason-file", str(big), code=2, error="invalid_argument")
    bad = tmp_path / "bad.txt"
    bad.write_bytes(b"\xff\xfe")
    fails(capsys, cfg, "skip", "AB-1", "--reason-file", str(bad), code=2, error="invalid_argument")
    link = tmp_path / "link.txt"
    link.symlink_to(big)
    fails(
        capsys, cfg, "skip", "AB-1", "--reason-file", str(link),
        code=2, error="invalid_argument", reason="unsafe_path",
    )  # fmt: skip
    edge = tmp_path / "edge.txt"
    edge.write_text("é" * 2048, encoding="utf-8")  # exactly 4096 bytes
    assert skip(capsys, cfg, "AB-1", "--reason-file", str(edge))["skip"]["reason"] is not None
    assert sql("SELECT count(*) FROM skips") == [(1,)]


def test_an_empty_reason_file_is_no_reason(
    capsys: pytest.CaptureFixture[str], cfg: Path, tmp_path: Path
) -> None:
    seed("AB-1")
    empty = tmp_path / "e.txt"
    empty.write_text("", encoding="utf-8")
    assert skip(capsys, cfg, "AB-1", "--reason-file", str(empty))["skip"]["reason"] is None


def test_skip_replaces_a_skip_and_leaves_the_failure_count(
    capsys: pytest.CaptureFixture[str], cfg: Path, tmp_path: Path
) -> None:
    seed("AB-1")
    sql("INSERT INTO ticket_state(site, key, consecutive_failures) VALUES ('main','AB-1', 3)")
    sql(
        'INSERT INTO skips(site, key, source, reason, "until", created_at, actor) '
        "VALUES ('main','AB-1','auto', NULL, NULL, '2026-01-01T00:00:00Z', 'auto:ticket-queue')"
    )
    r = tmp_path / "r.txt"
    r.write_text("later", encoding="utf-8")
    body = skip(capsys, cfg, "AB-1", "--for", "1h", "--reason-file", str(r), "--actor", "human:a")
    assert body["unchanged"] is False and body["skip"]["source"] == "human"
    assert sql("SELECT source, reason, actor FROM skips") == [("human", "later", "human:a")]
    assert sql("SELECT consecutive_failures FROM ticket_state") == [(3,)]


def test_skip_of_a_hidden_stored_ticket_is_refused(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    sql("UPDATE tickets SET hidden_at = '2026-01-01T00:00:00Z' WHERE key = 'AB-1'")
    fails(capsys, cfg, "skip", "AB-1", code=20, error="refused", reason="hidden")
    assert sql("SELECT count(*) FROM skips") == [(0,)]


def cfg_hidden_projects(text: str) -> list[str]:
    return ["AB"] if text.startswith("projects") else []


def cfg_hidden_labels(text: str) -> list[str]:
    return ["secret"] if text.startswith("labels") else []


@pytest.mark.parametrize(
    ("hidden", "over"),
    [("projects: [AB]", {}), ("labels: [secret]", {"labels": ["secret"]})],
    ids=["project", "label"],
)
def test_skip_of_a_stored_ticket_the_config_now_hides_is_refused(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, hidden: str, over: dict
) -> None:
    seed("AB-1", **over)  # stored as a normal row, before the config hid it
    cfg = config_file(
        tmp_path,
        f"ticketctl: {{default_site: main}}\nhidden: {{{hidden}}}\n"
        "boards:\n  zeta: {source: {query: q}}\n",
    )
    # as if the digest were already current: the row is hidden by the config but not yet tombstoned
    rules = HiddenRules(projects=cfg_hidden_projects(hidden), labels=cfg_hidden_labels(hidden))
    sql("INSERT INTO meta(key, value) VALUES ('hidden.hash', ?)", rules.digest())
    before = dump()
    fails(capsys, cfg, "skip", "AB-1", code=20, error="refused", reason="hidden")
    assert dump() == before


def test_skip_of_a_stored_ticket_in_no_pool_makes_no_live_read(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed("AB-1", board=None)
    skip(capsys, cfg, "AB-1")
    assert fakebin.argvs("ticketctl") == []


def test_skip_of_an_unknown_key_reads_it_live_and_stores_it(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    fakebin.scenario("ticketctl", sites=["main"], default_site="main", tickets=[ticket("NEW-1")])
    body = skip(capsys, cfg, "new-1")
    assert body["key"] == "NEW-1" and body["site"] == "main"
    assert sql("SELECT key FROM tickets") == [("NEW-1",)]
    assert sql("SELECT count(*) FROM board_members") == [(0,)]
    argv = fakebin.argvs("ticketctl")[0]
    assert "get" in argv and "NEW-1" in argv and "--site" in argv and "main" in argv


def test_skip_live_read_follows_a_moved_key(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    fakebin.scenario(
        "ticketctl", sites=["main"], default_site="main",
        tickets=[ticket("NEW-2")], aliases={"OLD-2": "NEW-2"},
    )  # fmt: skip
    body = skip(capsys, cfg, "OLD-2")
    assert body["key"] == "NEW-2" and body["requested_keys"] == ["OLD-2"]
    assert sql("SELECT key FROM skips") == [("NEW-2",)]


def test_skip_live_read_not_found_and_hidden(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins, tmp_path: Path
) -> None:
    fakebin.scenario("ticketctl", sites=["main"], default_site="main", tickets=[])
    fails(capsys, cfg, "skip", "NO-1", code=10, error="not_found")
    fakebin.scenario("ticketctl", sites=["main"], default_site="main", tickets=[ticket("SEC-1")])
    hidden = config_file(tmp_path, "ticketctl: {default_site: main}\nhidden: {projects: [SEC]}\n"
                         "boards:\n  zeta: {source: {query: q}}\n")  # fmt: skip
    fails(capsys, hidden, "skip", "SEC-1", code=20, error="refused", reason="hidden")
    assert sql("SELECT count(*) FROM skips") == [(0,)]


def reply(*tickets: dict) -> dict:
    return {"match": ["get"], "stdout": {"tickets": list(tickets), "errors": []}, "unchecked": True}


@pytest.mark.parametrize(
    "returned",
    [ticket("AB-2"), ticket("ZZ-5", site="evil")],
    ids=["other_key", "other_site"],
)
def test_skip_live_read_must_return_the_requested_ticket(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins, returned: dict
) -> None:
    fakebin.scenario(
        "ticketctl", sites=["main"], default_site="main", tickets=[], responses=[reply(returned)]
    )
    fails(capsys, cfg, "skip", "ZZ-5", code=12, error="lower_failed")
    assert sql("SELECT count(*) FROM skips") == [(0,)]
    assert sql("SELECT count(*) FROM tickets") == [(0,)]


T_ISSUED = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
READ_TAKES = timedelta(seconds=60)


def slow_read_clock(fakebin: FakeBins, monkeypatch: pytest.MonkeyPatch) -> None:
    """``manual._now`` as a virtual clock: ``T_ISSUED`` until the gated read is let through, and
    ``READ_TAKES`` later after. No real time is involved, so the read "takes a minute" exactly."""
    gate_open = fakebin.path / "gate-open-ticketctl"
    monkeypatch.setattr(
        manual, "_now", lambda: T_ISSUED + (READ_TAKES if gate_open.exists() else timedelta(0))
    )


class _GateWorker(threading.Thread):
    """A thread whose failure is raised by ``join`` (a bare thread would only print it)."""

    def __init__(self, fakebin: FakeBins, action: Callable[[], None]) -> None:
        super().__init__()
        self._fakebin = fakebin
        self._action = action
        self.error: BaseException | None = None

    def run(self) -> None:
        try:
            self._fakebin.wait_gated("ticketctl")
            self._action()
        except BaseException as exc:  # re-raised by join, on the test's own thread
            self.error = exc
        finally:
            self._fakebin.open_gate("ticketctl")  # never leave the read blocked

    def join(self, timeout: float | None = 30.0) -> None:
        """Wait (bounded), then raise the worker's failure, unless the body already failed.

        Called from a ``finally``, a primary exception is in flight: it must reach the test
        unmasked, so the worker's failure is attached to it as a note instead of replacing it.
        """
        super().join(timeout)
        primary = sys.exc_info()[1]
        problem = self.error
        if problem is None and self.is_alive():
            problem = AssertionError(f"the gate worker did not finish within {timeout}s")
        if problem is None:
            return
        if primary is not None:
            primary.add_note(f"the gate worker also failed: {problem!r}")
            return
        raise problem


def test_gate_worker_join_keeps_the_primary_failure_and_raises_its_own_otherwise(
    fakebin: FakeBins,
) -> None:
    def boom() -> None:
        raise ValueError("worker")

    class Ready(_GateWorker):
        def run(self) -> None:  # no gate: only the failure path is under test
            self.error = ValueError("worker")

    worker = Ready(fakebin, boom)
    worker.start()
    with pytest.raises(KeyError) as info:
        try:
            raise KeyError("primary")
        finally:
            worker.join()
    assert any("worker" in n for n in info.value.__notes__)
    with pytest.raises(ValueError, match="worker"):
        worker.join()


def run_during_the_live_read(fakebin: FakeBins, action: Callable[[], None]) -> threading.Thread:
    """Run ``action`` while the fake's gated ``get`` is in flight, then let the read finish.

    The skip is issued and blocked in its live read (the gate), ``action`` runs, and only then
    does the read end: the order of the three is fixed by the gate, not by sleeps. The gate is
    opened whatever happens (the wait for it, ``action``), and a failure is raised by ``join``.
    """
    thread = _GateWorker(fakebin, action)
    thread.start()
    return thread


def test_skip_after_a_slow_live_read_counts_from_the_end_of_the_read(
    capsys: pytest.CaptureFixture[str],
    cfg: Path,
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow = reply(ticket("NEW-1"))
    slow["gate"] = True
    fakebin.scenario("ticketctl", sites=["main"], default_site="main", tickets=[], responses=[slow])
    slow_read_clock(fakebin, monkeypatch)
    worker = run_during_the_live_read(fakebin, lambda: None)
    try:
        body = skip(capsys, cfg, "NEW-1", "--for", "10s")
    finally:
        worker.join()
    end = datetime.strptime(body["skip"]["until"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert end == T_ISSUED + READ_TAKES + timedelta(seconds=10)  # counted from the end of the read
    read_at = sql("SELECT read_at FROM tickets")[0][0]
    stored = datetime.strptime(read_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert stored == T_ISSUED  # read_at is when the read was issued, not when it ended


def test_skip_live_read_does_not_overwrite_a_newer_concurrent_read(
    capsys: pytest.CaptureFixture[str],
    cfg: Path,
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow = reply(ticket("NEW-1", title="from skip"))
    slow["gate"] = True
    fakebin.scenario("ticketctl", sites=["main"], default_site="main", tickets=[], responses=[slow])
    slow_read_clock(fakebin, monkeypatch)

    def concurrent_refresh() -> None:
        raw = ticket("NEW-1", title="from refresh")
        with Store.open() as store, store.write() as tx:  # a read issued after the skip's
            ticketstore.write_ticket(
                tx, raw, read_at=T_ISSUED + timedelta(seconds=30), board="zeta"
            )

    worker = run_during_the_live_read(fakebin, concurrent_refresh)
    try:
        skip(capsys, cfg, "NEW-1")
    finally:
        worker.join()
    assert sql("SELECT ticket_json FROM tickets WHERE key = 'NEW-1'")[0][0].count("from refresh")
    assert sql("SELECT count(*) FROM skips WHERE key = 'NEW-1'") == [(1,)]


def test_skip_live_read_failure_is_lower_failed(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    fakebin.scenario(
        "ticketctl", sites=["main"], default_site="main", tickets=[],
        key_errors={"BAD-1": {"exit": 12, "code": "unavailable", "reason": None}},
    )  # fmt: skip
    fails(capsys, cfg, "skip", "BAD-1", code=12, error="lower_failed")


def test_skip_unknown_key_without_any_default_site_needs_a_site(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, fakebin: FakeBins
) -> None:
    two = config_file(
        tmp_path,
        "boards:\n  a: {site: s1, source: {query: q}}\n  b: {site: s2, source: {query: q}}\n",
    )
    fails(capsys, two, "skip", "NO-1", code=2, error="invalid_argument", reason="site_required")
    assert fakebin.argvs("ticketctl") == []


def test_skip_dry_run_writes_nothing_even_for_a_live_read(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    fakebin.scenario("ticketctl", sites=["main"], default_site="main", tickets=[ticket("NEW-1")])
    seed("AB-1")
    before = dump()
    body = ok(capsys, cfg, "skip", "AB-1", "--for", "1h", "--dry-run", schema="skip")
    assert body["dry_run"] is True and body["skip"]["until"] is not None
    body = ok(capsys, cfg, "skip", "NEW-1", "--dry-run", schema="skip")
    assert body["dry_run"] is True and body["skip"]["source"] == "human"
    assert dump() == before


def test_unskip_ends_a_skip_and_resets_the_count(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    skip(capsys, cfg, "AB-1")
    sql("INSERT INTO ticket_state(site, key, consecutive_failures) VALUES ('main','AB-1', 3)")
    body = ok(capsys, cfg, "unskip", "AB-1", schema="unskip")
    assert body["unchanged"] is False and body["ended"]["source"] == "human"
    assert sql("SELECT count(*) FROM skips") == [(0,)]
    assert sql("SELECT consecutive_failures FROM ticket_state") == [(0,)]
    assert events("unskip")[0]["key"] == "AB-1"


def test_unskip_without_a_live_skip_is_unchanged_and_keeps_the_count(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    sql("INSERT INTO ticket_state(site, key, consecutive_failures) VALUES ('main','AB-1', 2)")
    body = ok(capsys, cfg, "unskip", "AB-1", schema="unskip")
    assert body["unchanged"] is True and body["ended"] is None and body["site"] is None
    assert sql("SELECT consecutive_failures FROM ticket_state") == [(2,)]
    sql(
        'INSERT INTO skips(site, key, source, "until", created_at) '
        "VALUES ('main','AB-1','human','2020-01-01T00:00:00Z','2019-01-01T00:00:00Z')"
    )
    body = ok(capsys, cfg, "unskip", "AB-1", schema="unskip")  # an expired skip is not live
    assert body["unchanged"] is True and sql("SELECT consecutive_failures FROM ticket_state") == [
        (2,)
    ]
    assert sql("SELECT count(*) FROM skips") == [(0,)]  # the sweep deletes it without a record
    assert events("unskip") == []


def test_unskip_of_an_unknown_ticket_has_a_null_site(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    body = ok(capsys, cfg, "unskip", "ZZ-1", schema="unskip")
    assert (body["unchanged"], body["site"], body["requested_keys"]) == (True, None, [])


def test_unskip_through_an_alias_and_dry_run(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    seed("AB-1")
    skip(capsys, cfg, "AB-1")
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'OLD-1', 'AB-1')")
    before = dump()
    body = ok(capsys, cfg, "unskip", "OLD-1", "--dry-run", schema="unskip")
    assert body["dry_run"] is True and body["unchanged"] is False and dump() == before
    body = ok(capsys, cfg, "unskip", "OLD-1", schema="unskip")
    assert body["key"] == "AB-1" and body["requested_keys"] == ["OLD-1"]


def test_expired_skip_is_replaced_by_skip(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    seed("AB-1")
    sql(
        'INSERT INTO skips(site, key, source, "until", created_at) '
        "VALUES ('main','AB-1','auto','2020-01-01T00:00:00Z','2019-01-01T00:00:00Z')"
    )
    assert skip(capsys, cfg, "AB-1")["skip"]["source"] == "human"


# --- text output, hostile input, contention ------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [["pin", "AB-1"], ["unpin", "AB-1"], ["move", "AB-1", "--top"], ["skip", "AB-1"],
     ["unskip", "AB-1"]],
)  # fmt: skip
def test_text_output_is_one_sanitized_report(
    capsys: pytest.CaptureFixture[str], cfg: Path, argv: list[str]
) -> None:
    seed("AB-1")
    code, out, err = manual_text(capsys, cfg, *argv)
    assert code == 0 and out.strip() and err == "" and "AB-1" in out


@pytest.mark.parametrize(
    ("argv", "line"),
    [
        (["pin", "AB-1"], "dry run: would pin AB-1 at position 1\n"),
        (["move", "AB-1", "--top"], "dry run: would pin and move AB-1 to pin position 1\n"),
        (["skip", "AB-1"], "dry run: would skip AB-1 (until unskip)\n"),
    ],
)
def test_dry_run_text_uses_base_form_verbs(
    capsys: pytest.CaptureFixture[str], cfg: Path, argv: list[str], line: str
) -> None:
    seed("AB-1")
    code, out, err = manual_text(capsys, cfg, *argv, "--dry-run")
    assert (code, out, err) == (0, line, "")


def test_dry_run_text_of_unpin_unskip_and_move_of_a_pinned_ticket(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    for k in ("AB-1", "AB-2"):
        seed(k)
        pin(capsys, cfg, k)
    skip(capsys, cfg, "AB-1")
    assert manual_text(capsys, cfg, "unpin", "AB-1", "--dry-run")[1] == (
        "dry run: would unpin AB-1\n"
    )
    assert manual_text(capsys, cfg, "unskip", "AB-1", "--dry-run")[1] == (
        "dry run: would unskip AB-1\n"
    )
    assert manual_text(capsys, cfg, "move", "AB-2", "--top", "--dry-run")[1] == (
        "dry run: would move AB-2 to pin position 1\n"
    )


@pytest.mark.parametrize(
    "arg", ["AB-1;rm", "../AB-1", "A B-1", "AB-1\n", "http://x/browse/AB-1", "a:b:AB-1", "ＡＢ-1"]
)
@pytest.mark.parametrize("cmd", ["pin", "unpin", "skip", "unskip"])
def test_weird_keys_are_usage_errors(
    capsys: pytest.CaptureFixture[str], cfg: Path, cmd: str, arg: str
) -> None:
    code, body = run_json(capsys, cfg, cmd, arg)
    assert code == 2 and body["error"]["code"] == "invalid_argument"


def test_the_write_lock_held_elsewhere_is_contended(
    capsys: pytest.CaptureFixture[str], cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed("AB-1")
    holder = Store.open()
    try:
        with holder.write():
            # a second connection (this process's CLI) waits out a short busy timeout
            monkeypatch.setattr("ticket_queue.store.DEFAULT_BUSY_TIMEOUT_MS", 150)
            monkeypatch.setattr(manual, "BUSY_TIMEOUT_MS", 150)
            fails(capsys, cfg, "pin", "AB-1", code=12, error="unavailable", reason="contended")
    finally:
        holder.close()
    assert pin_rows() == []
