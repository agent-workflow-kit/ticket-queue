"""The single ticket writer: canonicalization, tombstones, newest read wins, moved keys."""
# ruff: noqa: E501

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import pytest

from ticket_queue import model, ticketstore
from ticket_queue.exitcodes import TqError
from ticket_queue.hiddenrules import NO_HIDDEN, HiddenRules
from ticket_queue.store import META_HIDDEN_HASH, Store

from .fakes import ticket

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
T0 = NOW - timedelta(hours=2)
T1 = NOW - timedelta(hours=1)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store.open(tmp_path / "state", now=NOW) as s:
        yield s


def put(store: Store, raw: dict[str, Any], at: datetime = T0, **kw: Any) -> ticketstore.WriteResult:
    with store.write() as tx:
        return ticketstore.write_ticket(tx, raw, read_at=at, **kw)


def load(store: Store, key: str, site: str = "main") -> model.StoredTicket | None:
    with store.read() as conn:
        return model.load_ticket(conn, site, key)


def gone(store: Store, key: str, at: datetime) -> ticketstore.WriteResult:
    with store.write() as tx:
        return ticketstore.mark_gone(tx, "main", key, read_at=at)


def rows(store: Store, sql: str, *args: Any) -> list[tuple[Any, ...]]:
    with store.read() as conn:
        return [tuple(r) for r in conn.execute(sql, args)]


# -- canonicalization ----------------------------------------------------------------------------


def test_canonical_json_is_key_order_independent_and_idempotent() -> None:
    a = ticket("PROJ-1")
    b = dict(reversed(list(a.items())))
    ca, cb = ticketstore.canonicalize(a), ticketstore.canonicalize(b)
    assert ca.json() == cb.json()
    again = ticketstore.canonicalize(json.loads(ca.json()))
    assert again.json() == ca.json()


def test_key_is_upper_cased_and_labels_are_sorted_and_unique() -> None:
    c = ticketstore.canonicalize(ticket("proj-1", labels=["b", "a", "b"]))
    assert c.key == "PROJ-1"
    assert json.loads(c.json())["labels"] == ["a", "b"]


@pytest.mark.parametrize("key", ["", "x", "PROJ-", "PROJ-1\n", "ÄB-1", "A" * 200 + "-1", "PROJ-١"])
def test_bad_keys_are_refused(key: str) -> None:
    with pytest.raises(TqError):
        ticketstore.canonicalize(ticket(key))


def test_bad_site_is_refused() -> None:
    with pytest.raises(TqError):
        ticketstore.canonicalize(ticket("A-1", site="bad site"))


def test_unknown_fields_are_dropped_and_wrong_types_become_incomplete() -> None:
    c = ticketstore.canonicalize(
        ticket("A-1", title=["not", "text"], estimate="3", extra="x", labels="oops")
    )
    fields = json.loads(c.json())
    assert "extra" not in fields
    assert {"title", "estimate", "labels"} <= set(c.invalid)
    assert "title" not in fields
    assert c.degraded


def test_long_fields_are_cut_to_their_caps_idempotently() -> None:
    c = ticketstore.canonicalize(ticket("A-1", title="t" * 10000, labels=["l" * 999]))
    f = json.loads(c.json())
    assert len(f["title"]) == 4096
    assert len(f["labels"][0]) == 256
    assert ticketstore.canonicalize(f).json() == c.json()


def test_description_is_cut_to_8_kib_on_a_character_boundary() -> None:
    c = ticketstore.canonicalize(ticket("A-1", description="é" * 5000))
    assert c.has_description
    assert c.description is not None
    assert len(c.description.encode()) <= 8192
    assert c.description == "é" * 4096


def test_nan_and_infinity_and_huge_ints_are_invalid_fields() -> None:
    c = ticketstore.canonicalize(ticket("A-1", estimate=float("nan")))
    assert "estimate" in c.invalid
    c = ticketstore.canonicalize(ticket("A-1", priority={"name": "x", "rank": 10**400}))
    assert "priority" in c.invalid


def test_url_must_be_http_or_https() -> None:
    assert "url" in ticketstore.canonicalize(ticket("A-1", url="javascript:alert(1)")).invalid
    assert "url" not in ticketstore.canonicalize(ticket("A-1", url="https://x.invalid/a")).invalid


def test_deeply_nested_and_huge_values_are_invalid_or_cut_never_crash(store: Store) -> None:
    deep: Any = "x"
    for _ in range(5000):
        deep = {"a": deep}
    put(store, ticket("A-1", title=deep, labels=[f"l{i}" for i in range(5000)], sprints=[deep]))
    got = load(store, "A-1")
    assert got is not None and got.degraded
    assert "labels" not in got.fields  # 5000 labels are above ticketctl's limit: invalid, not cut
    assert {"title", "sprints", "labels"} <= set(got.fields["incomplete"])


def test_description_named_incomplete_keeps_the_stored_description(store: Store) -> None:
    put(store, ticket("A-1", description="body"), at=T0)
    put(store, ticket("A-1", description=None, incomplete=["description"]), at=T1)
    got = load(store, "A-1")
    assert got is not None and got.description == "body"


def test_parse_ticket_json_refuses_duplicate_keys_nesting_and_size() -> None:
    with pytest.raises(TqError):
        ticketstore.parse_ticket_json('{"key": "A-1", "key": "B-2"}')
    with pytest.raises(TqError):
        ticketstore.parse_ticket_json("[" * 100000 + "]" * 100000)
    with pytest.raises(TqError):
        ticketstore.parse_ticket_json('{"a": "' + "x" * 3_000_000 + '"}')
    with pytest.raises(TqError):
        ticketstore.parse_ticket_json('{"a": NaN}')
    with pytest.raises(TqError):
        ticketstore.parse_ticket_json("[1]")
    assert ticketstore.parse_ticket_json('{"key": "A-1"}') == {"key": "A-1"}


HOSTILE = "a\x00b‮⁦\x1b[31m\ud800  z"


def test_hostile_text_is_stored_faithfully_and_sanitized_only_on_display(store: Store) -> None:
    put(store, ticket("A-1", title=HOSTILE, labels=[HOSTILE], description=HOSTILE))
    got = load(store, "A-1")
    assert got is not None
    assert got.fields["title"] == HOSTILE
    assert got.fields["labels"] == [HOSTILE]
    assert got.description == HOSTILE
    shown = json.dumps(got.display())
    for bad in ("\x00", "‮", "⁦", "\x1b", "\ud800", " "):
        assert bad not in json.loads(shown)["title"]
    assert "<U+202E>" in got.display()["title"]
    assert "<U+0000>" in got.display()["description"]


# -- the writer: storing, newest read wins -----------------------------------------------------


def test_first_write_stores_the_row(store: Store) -> None:
    res = put(store, ticket("A-1", description="d"), board="b1")
    assert res.applied and res.key == "A-1" and not res.tombstoned
    got = load(store, "A-1")
    assert got is not None
    assert got.read_at == "2026-11-29T10:00:00Z"
    assert got.first_seen == got.last_seen == "2026-11-29T10:00:00Z"
    assert got.fields["title"] == "Ticket A-1"
    assert got.description == "d" and got.description_read_at == got.read_at
    assert got.updated_remote == "2026-11-02T10:00:00Z"
    assert rows(store, "SELECT board, first_seen FROM board_members") == [
        ("b1", "2026-11-29T10:00:00Z")
    ]


def test_older_read_never_overwrites_a_newer_one(store: Store) -> None:
    put(store, ticket("A-1", title="new"), at=T1)
    res = put(store, ticket("A-1", title="old"), at=T0)
    assert not res.applied
    got = load(store, "A-1")
    assert got is not None and got.fields["title"] == "new" and got.read_at.endswith("11:00:00Z")


def test_an_equal_read_time_applies(store: Store) -> None:
    put(store, ticket("A-1", title="first"), at=T0)
    assert put(store, ticket("A-1", title="second"), at=T0).applied
    got = load(store, "A-1")
    assert got is not None and got.fields["title"] == "second"


def test_a_stored_read_in_the_future_counts_as_now(store: Store) -> None:
    with store.write() as tx:
        ticketstore.write_ticket(tx, ticket("A-1", title="future"), read_at=NOW)
        tx.conn.execute("UPDATE tickets SET read_at = '2099-01-01T00:00:00Z'")
    assert not put(store, ticket("A-1", title="before now"), at=NOW - timedelta(seconds=1)).applied
    assert put(store, ticket("A-1", title="at now"), at=NOW).applied


def test_a_read_after_now_is_stored_as_now(store: Store) -> None:
    put(store, ticket("A-1"), at=NOW + timedelta(days=30))
    got = load(store, "A-1")
    assert got is not None and got.read_at == "2026-11-29T12:00:00Z"


def test_ignored_read_still_writes_its_member_row_and_last_seen(store: Store) -> None:
    put(store, ticket("A-1"), at=T1, board="b1")
    put(store, ticket("A-1", title="old"), at=T0, board="b2")
    assert {r[0] for r in rows(store, "SELECT board FROM board_members")} == {"b1", "b2"}


def test_member_row_keeps_first_seen_and_advances_last_seen(store: Store) -> None:
    put(store, ticket("A-1"), at=T0, board="b1")
    put(store, ticket("A-1"), at=T1, board="b1")
    assert rows(store, "SELECT first_seen, last_seen FROM board_members") == [
        ("2026-11-29T10:00:00Z", "2026-11-29T11:00:00Z")
    ]


def test_incomplete_field_keeps_stored_value_and_incomplete_is_last_read(store: Store) -> None:
    put(store, ticket("A-1", estimate=5), at=T0)
    put(store, ticket("A-1", estimate=None, incomplete=["estimate"]), at=T1)
    got = load(store, "A-1")
    assert got is not None
    assert got.fields["estimate"] == 5
    assert got.fields["incomplete"] == ["estimate"]
    put(store, ticket("A-1", estimate=None, incomplete=[]), at=NOW)
    got = load(store, "A-1")
    assert got is not None and got.fields["estimate"] is None and got.fields["incomplete"] == []


def test_search_read_never_clears_the_description_but_a_get_does(store: Store) -> None:
    put(store, ticket("A-1", description="body"), at=T0)
    put(store, ticket("A-1"), at=T1)
    got = load(store, "A-1")
    assert got is not None and got.description == "body"
    assert got.description_read_at == "2026-11-29T10:00:00Z"
    put(store, ticket("A-1", description=None), at=NOW)
    got = load(store, "A-1")
    assert got is not None and got.description is None


def test_stub_changes_only_incomplete_and_degraded(store: Store) -> None:
    put(store, ticket("A-1", title="real"), at=T0)
    put(store, {"key": "A-1", "site": "main", "incomplete": ["title"]}, at=T1, stub=True)
    got = load(store, "A-1")
    assert got is not None
    assert got.fields["title"] == "real"
    assert got.fields["incomplete"] == ["title"]
    assert got.degraded
    assert got.read_at == "2026-11-29T10:00:00Z"
    put(store, ticket("A-1", title="again"), at=NOW)
    got = load(store, "A-1")
    assert got is not None and not got.degraded and got.fields["title"] == "again"


def test_stub_with_no_stored_row_creates_a_degraded_minimal_row(store: Store) -> None:
    put(store, {"key": "A-1", "site": "main"}, stub=True)
    got = load(store, "A-1")
    assert got is not None and got.degraded and "title" not in got.fields


def test_invalid_field_keeps_stored_value_and_degrades(store: Store) -> None:
    put(store, ticket("A-1", title="real"), at=T0)
    put(store, ticket("A-1", title={"x": 1}), at=T1)
    got = load(store, "A-1")
    assert got is not None and got.fields["title"] == "real" and got.degraded
    assert "title" in got.fields["incomplete"]


def test_gone_and_back(store: Store) -> None:
    put(store, ticket("A-1"), at=T0)
    assert gone(store, "A-1", T1).applied
    got = load(store, "A-1")
    assert got is not None and got.gone_at == "2026-11-29T11:00:00Z"
    assert got.state_since == "2026-11-29T11:00:00Z"
    put(store, ticket("A-1"), at=NOW)
    got = load(store, "A-1")
    assert got is not None and got.gone_at is None and got.state_since is None


def test_older_gone_report_is_ignored(store: Store) -> None:
    put(store, ticket("A-1"), at=T1)
    assert not gone(store, "A-1", T0).applied
    got = load(store, "A-1")
    assert got is not None and got.gone_at is None


def test_gone_for_an_unknown_ticket_stores_nothing(store: Store) -> None:
    assert not gone(store, "A-9", T0).applied
    assert load(store, "A-9") is None


def test_state_since_follows_done(store: Store) -> None:
    put(store, ticket("A-1", status={"name": "Done", "category": "done"}), at=T0)
    put(store, ticket("A-1", status={"name": "Done", "category": "done"}), at=T1)
    got = load(store, "A-1")
    assert got is not None and got.state_since == "2026-11-29T10:00:00Z"
    put(store, ticket("A-1"), at=NOW)
    got = load(store, "A-1")
    assert got is not None and got.state_since is None


# -- hidden tombstones ---------------------------------------------------------------------------

HIDE_X = HiddenRules(projects=(), labels=("secret",))


def seed_pin_skip_claim(store: Store, key: str = "A-1") -> None:
    with store.write() as tx:
        c = tx.conn
        c.execute("INSERT INTO pins VALUES ('main', ?, 1, '2026-11-01T00:00:00Z', NULL)", (key,))
        c.execute(
            "INSERT INTO skips VALUES ('main', ?, 'human', 'because private', NULL, "
            "'2026-11-01T00:00:00Z', 'me')",
            (key,),
        )
        c.execute(
            "INSERT INTO claims VALUES ('main', ?, ?, 'h', '[]', '2026-11-29T11:00:00Z', "
            "'2026-11-29T11:00:00Z', '2026-11-30T00:00:00Z', 3600, NULL)",
            (key, key),
        )


def test_hidden_read_replaces_the_row_with_a_tombstone(store: Store) -> None:
    put(store, ticket("A-1", description="body", labels=["secret", "x"]), at=T0, board="b1")
    seed_pin_skip_claim(store)
    res = put(store, ticket("A-1", labels=["secret", "x"]), at=T1, hidden=HIDE_X, board="b1")
    assert res.applied and res.tombstoned
    got = load(store, "A-1")
    assert got is not None and got.tombstone
    assert got.fields == {"site": "main", "key": "A-1", "labels": ["secret", "x"]}
    assert got.description is None and got.description_read_at is None
    assert got.hidden_at == "2026-11-29T11:00:00Z" and got.read_at == got.hidden_at
    assert got.first_seen == "2026-11-29T10:00:00Z"
    assert rows(store, "SELECT board FROM board_members") == [("b1",)]
    assert rows(store, "SELECT count(*) FROM pins") == [(1,)]
    assert rows(store, "SELECT count(*), max(reason) FROM skips") == [(1, None)]
    assert rows(store, "SELECT count(*) FROM claims") == [(1,)]


def test_hidden_by_project_stores_no_title(store: Store) -> None:
    put(store, ticket("SEC-1", title="classified"), hidden=HiddenRules(projects=("sec",)))
    got = load(store, "SEC-1")
    assert got is not None and got.tombstone
    assert "classified" not in rows(store, "SELECT ticket_json FROM tickets")[0][0]


def test_tombstone_read_at_is_compared_like_any_row(store: Store) -> None:
    put(store, ticket("A-1", labels=["secret"]), at=T1, hidden=HIDE_X)
    res = put(store, ticket("A-1", labels=[]), at=T0)
    assert not res.applied
    got = load(store, "A-1")
    assert got is not None and got.tombstone


def test_a_later_unhidden_read_restores_the_full_row(store: Store) -> None:
    put(store, ticket("A-1", labels=["secret"]), at=T0, hidden=HIDE_X)
    put(store, ticket("A-1", labels=["fine"]), at=T1, hidden=HIDE_X)
    got = load(store, "A-1")
    assert got is not None and not got.tombstone and got.hidden_at is None
    assert got.fields["title"] == "Ticket A-1"


def test_labels_incomplete_keeps_stored_labels_and_evaluates_hidden_on_them(store: Store) -> None:
    put(store, ticket("A-1", labels=["secret"]), at=T0)
    res = put(store, ticket("A-1", labels=[], incomplete=["labels"]), at=T1, hidden=HIDE_X)
    assert res.tombstoned
    got = load(store, "A-1")
    assert got is not None and got.fields["labels"] == ["secret"]


def test_labels_incomplete_visible_row_keeps_labels_without_tombstone(store: Store) -> None:
    put(store, ticket("A-1", labels=["ok"]), at=T0)
    res = put(store, ticket("A-1", labels=[], incomplete=["labels"]), at=T1, hidden=HIDE_X)
    assert not res.tombstoned
    got = load(store, "A-1")
    assert got is not None and got.fields["labels"] == ["ok"]


def test_labels_incomplete_first_read_fails_closed(store: Store) -> None:
    res = put(store, ticket("A-1", labels=[], incomplete=["labels"]), hidden=HIDE_X)
    assert res.tombstoned
    got = load(store, "A-1")
    assert got is not None and got.tombstone


def test_labels_incomplete_with_no_hidden_labels_is_not_a_tombstone(store: Store) -> None:
    res = put(store, ticket("A-1", labels=[], incomplete=["labels"]), hidden=NO_HIDDEN)
    assert not res.tombstoned


def test_sweep_hidden_tombstones_stored_rows_and_stores_the_hash(store: Store) -> None:
    put(store, ticket("A-1", labels=["secret"]), at=T0, board="b1")
    put(store, ticket("A-2", labels=["ok"]), at=T0)
    with store.write() as tx:
        done = ticketstore.sweep_hidden(tx, HIDE_X)
        assert done == [("main", "A-1")]
        assert tx.get_meta(META_HIDDEN_HASH) == HIDE_X.digest()
    got = load(store, "A-1")
    assert got is not None and got.tombstone
    with store.write() as tx:
        assert ticketstore.sweep_hidden(tx, HIDE_X) == []  # same hash: nothing to do


# -- moved keys and aliases ------------------------------------------------------------------


def test_requested_key_with_no_canonical_row_rekeys_the_old_row(store: Store) -> None:
    put(store, ticket("OLD-1", title="before"), at=T0, board="b1")
    seed_pin_skip_claim(store, "OLD-1")
    res = put(store, ticket("NEW-1", title="after"), at=T1, requested_key="old-1", board="b1")
    assert res.key == "NEW-1" and res.rekeyed_from == "OLD-1"
    assert load(store, "OLD-1") is None
    got = load(store, "NEW-1")
    assert got is not None and got.fields["title"] == "after"
    assert got.first_seen == "2026-11-29T10:00:00Z"
    assert rows(store, "SELECT key FROM pins") == [("NEW-1",)]
    assert rows(store, "SELECT key FROM skips") == [("NEW-1",)]
    assert rows(store, "SELECT key, claimed_key FROM claims") == [("NEW-1", "OLD-1")]
    assert rows(store, "SELECT key, board FROM board_members") == [("NEW-1", "b1")]
    assert rows(store, "SELECT alias_key, key FROM aliases") == [("OLD-1", "NEW-1")]
    with store.read() as conn:
        assert ticketstore.resolve_key(conn, "main", "OLD-1") == "NEW-1"
        assert ticketstore.resolve_key(conn, "main", "NEW-1") == "NEW-1"
        assert ticketstore.resolve_key(conn, "main", "ZZ-1") == "ZZ-1"
        assert ticketstore.requested_keys(conn, "main", "NEW-1") == ["OLD-1"]


def test_alias_is_recorded_even_with_no_old_row(store: Store) -> None:
    put(store, ticket("NEW-1"), requested_key="OLD-1")
    assert rows(store, "SELECT alias_key, key FROM aliases") == [("OLD-1", "NEW-1")]


def test_collision_merges_pins_skips_claims_members_and_state(store: Store) -> None:
    put(store, ticket("OLD-1"), at=T0, board="b1")
    put(store, ticket("NEW-1"), at=T0, board="b2")
    put(store, ticket("OTHER-1"), at=T0)
    with store.write() as tx:
        c = tx.conn
        c.execute("INSERT INTO pins VALUES ('main','OTHER-1',1,'2026-11-01T00:00:00Z',NULL)")
        c.execute(
            "INSERT INTO pins VALUES ('main','OLD-1',2,'2026-11-02T00:00:00Z','2026-12-01T00:00:00Z')"
        )
        c.execute(
            "INSERT INTO pins VALUES ('main','NEW-1',3,'2026-11-03T00:00:00Z','2026-12-05T00:00:00Z')"
        )
        c.execute(
            "INSERT INTO skips VALUES ('main','OLD-1','auto','r','2026-12-01T00:00:00Z','2026-11-01T00:00:00Z',NULL)"
        )
        c.execute(
            "INSERT INTO skips VALUES ('main','NEW-1','human','r','2026-12-09T00:00:00Z','2026-11-01T00:00:00Z',NULL)"
        )
        c.execute("INSERT INTO ticket_state VALUES ('main','OLD-1',4,'2026-11-20T00:00:00Z')")
        c.execute("INSERT INTO ticket_state VALUES ('main','NEW-1',2,'2026-11-25T00:00:00Z')")
        c.execute(
            "INSERT INTO board_members VALUES ('main','OLD-1','b2','2026-11-01T00:00:00Z','2026-11-05T00:00:00Z')"
        )
    res = put(store, ticket("NEW-1", title="canon"), at=T1, requested_key="OLD-1", board="b2")
    assert res.rekeyed_from is None
    assert load(store, "OLD-1") is None
    # the earlier pin position (2), the later expiry; positions renumbered 1..n
    assert rows(store, "SELECT key, pin_position, expires_at FROM pins ORDER BY pin_position") == [
        ("OTHER-1", 1, None),
        ("NEW-1", 2, "2026-12-05T00:00:00Z"),
    ]
    # auto beats human
    assert rows(store, "SELECT key, source FROM skips") == [("NEW-1", "auto")]
    assert rows(store, "SELECT key, consecutive_failures, last_failure_at FROM ticket_state") == [
        ("NEW-1", 4, "2026-11-25T00:00:00Z")
    ]
    assert rows(
        store, "SELECT key, board, first_seen, last_seen FROM board_members ORDER BY board"
    ) == [
        ("NEW-1", "b1", "2026-11-29T10:00:00Z", "2026-11-29T10:00:00Z"),
        ("NEW-1", "b2", "2026-11-01T00:00:00Z", "2026-11-29T11:00:00Z"),
    ]


def test_collision_pin_null_expiry_is_latest_and_untimed_skip_wins(store: Store) -> None:
    put(store, ticket("OLD-1"), at=T0)
    put(store, ticket("NEW-1"), at=T0)
    with store.write() as tx:
        tx.conn.execute("INSERT INTO pins VALUES ('main','OLD-1',1,'2026-11-02T00:00:00Z',NULL)")
        tx.conn.execute(
            "INSERT INTO pins VALUES ('main','NEW-1',2,'2026-11-03T00:00:00Z','2026-12-05T00:00:00Z')"
        )
        tx.conn.execute(
            "INSERT INTO skips VALUES ('main','OLD-1','human','r',NULL,'2026-11-01T00:00:00Z',NULL)"
        )
        tx.conn.execute(
            "INSERT INTO skips VALUES ('main','NEW-1','human','r','2026-12-09T00:00:00Z','2026-11-01T00:00:00Z',NULL)"
        )
    put(store, ticket("NEW-1"), at=T1, requested_key="OLD-1")
    assert rows(store, "SELECT key, pin_position, expires_at FROM pins") == [("NEW-1", 1, None)]
    assert rows(store, 'SELECT key, "until" FROM skips') == [("NEW-1", None)]


def claim_row(key: str, expires: str) -> tuple[Any, ...]:
    return (
        "main",
        key,
        key,
        "h-" + key,
        "[]",
        "2026-11-29T09:00:00Z",
        "2026-11-29T09:00:00Z",
        expires,
        3600,
        None,
    )


def test_collision_live_claim_on_canonical_wins_and_the_other_ends(store: Store) -> None:
    put(store, ticket("OLD-1"), at=T0)
    put(store, ticket("NEW-1"), at=T0)
    with store.write() as tx:
        tx.conn.execute(
            "INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?)",
            claim_row("OLD-1", "2026-12-01T00:00:00Z"),
        )
        tx.conn.execute(
            "INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?)",
            claim_row("NEW-1", "2026-12-01T00:00:00Z"),
        )
    res = put(store, ticket("NEW-1"), at=T1, requested_key="OLD-1")
    assert rows(store, "SELECT key, holder FROM claims") == [("NEW-1", "h-NEW-1")]
    assert [(e["key"], e["holder"], e["reason"]) for e in res.ended_claims] == [
        ("OLD-1", "h-OLD-1", "merged")
    ]


def test_collision_the_old_live_claim_moves_when_canonical_has_none_live(store: Store) -> None:
    put(store, ticket("OLD-1"), at=T0)
    put(store, ticket("NEW-1"), at=T0)
    with store.write() as tx:
        tx.conn.execute(
            "INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?)",
            claim_row("OLD-1", "2026-12-01T00:00:00Z"),
        )
        tx.conn.execute(
            "INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?)",
            claim_row("NEW-1", "2026-11-29T09:30:00Z"),
        )
    put(store, ticket("NEW-1"), at=T1, requested_key="OLD-1")
    assert rows(store, "SELECT key, holder FROM claims") == [("NEW-1", "h-OLD-1")]


def test_a_real_key_beats_an_alias(store: Store) -> None:
    put(store, ticket("NEW-1"), requested_key="OLD-1")
    put(store, ticket("OLD-1"))  # the key is real again (reused)
    assert rows(store, "SELECT * FROM aliases") == []
    with store.read() as conn:
        assert ticketstore.resolve_key(conn, "main", "OLD-1") == "OLD-1"


def test_aliases_are_one_hop_and_never_cycle(store: Store) -> None:
    put(store, ticket("B-1"), requested_key="A-1")
    put(store, ticket("C-1"), requested_key="B-1")
    assert sorted(rows(store, "SELECT alias_key, key FROM aliases")) == [
        ("A-1", "C-1"),
        ("B-1", "C-1"),
    ]
    put(store, ticket("A-1"), requested_key="C-1")  # moves back: no cycle, no self alias
    assert sorted(rows(store, "SELECT alias_key, key FROM aliases")) == [
        ("B-1", "A-1"),
        ("C-1", "A-1"),
    ]


def test_requested_keys_are_the_newest_20_sorted(store: Store) -> None:
    for i in range(25):
        put(store, ticket("NEW-1"), requested_key=f"OLD-{i + 1}")
    with store.read() as conn:
        got = ticketstore.requested_keys(conn, "main", "NEW-1")
    assert got == sorted(f"OLD-{i}" for i in range(6, 26))


def test_a_stale_read_still_records_its_alias(store: Store) -> None:
    put(store, ticket("NEW-1", title="new"), at=T1)
    assert not put(store, ticket("NEW-1", title="old"), at=T0, requested_key="OLD-1").applied
    assert rows(store, "SELECT alias_key FROM aliases") == [("OLD-1",)]


def test_requested_key_equal_to_key_is_not_an_alias(store: Store) -> None:
    put(store, ticket("A-1"), requested_key="a-1")
    assert rows(store, "SELECT * FROM aliases") == []


def test_aliases_are_per_site(store: Store) -> None:
    put(store, ticket("B-1", site="s1"), requested_key="A-1")
    put(store, ticket("A-1", site="s2"))
    assert rows(store, "SELECT site, alias_key FROM aliases") == [("s1", "A-1")]


# -- atomicity, structure, concurrency ------------------------------------------------------


def test_a_failure_after_the_write_rolls_the_whole_transaction_back(store: Store) -> None:
    with pytest.raises(RuntimeError), store.write() as tx:
        ticketstore.write_ticket(tx, ticket("A-1"), read_at=T0, board="b1")
        assert tx.next_seq() == 1
        raise RuntimeError("boom")
    assert rows(store, "SELECT count(*) FROM tickets") == [(0,)]
    assert rows(store, "SELECT count(*) FROM board_members") == [(0,)]
    with store.write() as tx:
        assert tx.next_seq() == 1  # the counter change rolled back with the ticket rows


def test_a_refused_read_writes_nothing(store: Store) -> None:
    with pytest.raises(TqError), store.write() as tx:
        ticketstore.write_ticket(tx, ticket("bad key"), read_at=T0)
    assert rows(store, "SELECT count(*) FROM tickets") == [(0,)]


def test_delete_members_and_rows_go_through_the_writer(store: Store) -> None:
    put(store, ticket("A-1"), board="b1")
    put(store, ticket("A-2"), board="b1")
    with store.write() as tx:
        assert ticketstore.delete_members(tx, "b1", site="main", keys=["A-1"]) == 1
        assert ticketstore.delete_members(tx, "b1") == 1
    assert rows(store, "SELECT count(*) FROM board_members") == [(0,)]
    with store.write() as tx:
        assert ticketstore.delete_tickets(tx, "main", ["A-1", "A-2", "A-3"]) == 2
    assert rows(store, "SELECT count(*) FROM tickets") == [(0,)]


SRC = Path(__file__).parent.parent / "src" / "ticket_queue"
# Only the tables this module owns are guarded. pins, skips, claims, ticket_state and
# rerank_results belong to later modules (and are merged here when a key moves), so they are not.
_MUTATION = re.compile(
    r"\b(?:(?:INSERT|UPDATE)(?:\s+OR\s+\w+)?(?:\s+INTO)?|DELETE\s+FROM|REPLACE\s+INTO)\s+"
    r"""(?:\\?["`\[]?\w+\\?["`\]]?\s*\.\s*)?\\?["`\[]?(tickets|aliases|board_members)\b""",
    re.IGNORECASE,
)
# A mutating statement whose table name is an f-string placeholder cannot be checked by name, so it
# is suspicious wherever it appears. Files that may legitimately do this go here, each with a
# reason. None does today.
_DYNAMIC_TABLE_ALLOWED: dict[str, str] = {}
_DYNAMIC_MUTATION = re.compile(
    r"\b(?:(?:INSERT|UPDATE)(?:\s+OR\s+\w+)?(?:\s+INTO)?|DELETE\s+FROM|REPLACE\s+INTO)\s+"
    r"(?:\w+\s*\.\s*)?\{",
    re.IGNORECASE,
)


def _flatten(text: str) -> str:
    flat = re.sub(r"\s+", " ", text)
    return re.sub(r"""["']\s*\\?\s*f?["']""", "", flat)  # adjacent string literals "a" f"b"


def mutations_in(text: str) -> list[str]:
    """Mutating statements on the guarded tables in ``text`` (whitespace-normalized, so SQL split
    across lines or string pieces is seen; a quoted name or a schema prefix does not hide it), and
    mutating statements whose table name is an f-string placeholder (unverifiable)."""
    flat = _flatten(text)
    return [m.group(0) for m in _MUTATION.finditer(flat)] + [
        m.group(0) for m in _DYNAMIC_MUTATION.finditer(flat)
    ]


def test_the_scanner_flags_split_quoted_and_prefixed_mutations() -> None:
    assert mutations_in('conn.execute("UPDATE\n    tickets SET x=1")')
    assert mutations_in('conn.execute("""\n  DELETE FROM\n  \\"aliases\\" WHERE 1""")')
    assert mutations_in('execute("INSERT INTO main.tickets VALUES (1)")')
    assert mutations_in('execute("INSERT OR REPLACE INTO [board_members] VALUES (1)")')
    assert mutations_in('execute("UPDATE " "tickets SET x=1")')
    assert not mutations_in('execute("UPDATE pins SET x=1")')
    assert not mutations_in('execute("SELECT * FROM tickets")')


@pytest.mark.parametrize(
    "sample",
    [
        'execute("UPDATE OR IGNORE tickets SET x=1")',
        'execute("UPDATE OR REPLACE main.tickets SET x=1")',
        'execute("UPDATE OR ABORT \\"tickets\\" SET x=1")',
        'execute("INSERT OR IGNORE INTO aliases VALUES (1)")',
        'execute("INSERT OR REPLACE INTO tickets VALUES (1)")',
        'execute("REPLACE INTO board_members VALUES (1)")',
        'execute("UPDATE " f"tickets SET x=1")',
        'execute("UPDATE " f"\\"tickets\\" SET x=1")',
        'execute(f"UPDATE {tbl} SET x=1")',
        'execute(f"UPDATE OR IGNORE {tbl} SET x=1")',
        'execute(f"INSERT INTO main.{tbl} VALUES (1)")',
        'execute(f"DELETE FROM {tbl} WHERE 1")',
        'execute(f"REPLACE INTO {tbl} VALUES (1)")',
    ],
)
def test_the_scanner_flags_or_clauses_joined_literals_and_dynamic_tables(sample: str) -> None:
    assert mutations_in(sample)


def test_the_scanner_ignores_placeholders_that_are_not_the_table() -> None:
    assert not mutations_in("execute(f\"INSERT INTO pins VALUES ('{x}')\")")
    assert not mutations_in('execute(f"UPDATE pins SET a={a}")')


def test_only_the_writer_module_mutates_the_ticket_tables() -> None:
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        if path.name == "ticketstore.py" or path.name in _DYNAMIC_TABLE_ALLOWED:
            continue
        if mutations_in(path.read_text()):
            offenders.append(path.name)
    assert offenders == []


def test_the_writer_module_is_where_the_mutations_are() -> None:
    text = (SRC / "ticketstore.py").read_text()
    assert mutations_in(text)


def test_v1_schema_is_untouched_and_no_migration_was_needed() -> None:
    from ticket_queue import store as store_module

    # the ticket tables are the v1 schema: the later migrations only alter the leases table
    later = [step for version, steps in store_module.MIGRATIONS if version > 1 for step in steps]
    assert all(isinstance(s, str) and s.startswith("ALTER TABLE leases ") for s in later)


WORKER = """
import sys
from datetime import UTC, datetime, timedelta
from ticket_queue import ticketstore
from ticket_queue.store import Store

state, pid_tag, offset = sys.argv[1], sys.argv[2], int(sys.argv[3])
now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
with Store.open(state, now=now) as s:
    for i in range(20):
        at = now - timedelta(minutes=600) + timedelta(minutes=offset + 2 * i)
        with s.write() as tx:
            ticketstore.write_ticket(
                tx,
                {"key": "A-1", "site": "main", "title": f"{pid_tag}-{i}", "labels": []},
                read_at=at,
                board="b" + pid_tag,
            )
"""


def test_two_processes_writing_one_ticket_leave_the_newest_read(tmp_path: Path) -> None:
    import subprocess
    import sys

    from .helpers import clean_env

    state = tmp_path / "state"
    Store.open(state, now=NOW).close()
    script = tmp_path / "worker.py"
    script.write_text(WORKER)
    env = clean_env(tmp_path)
    procs = [
        subprocess.Popen([sys.executable, str(script), str(state), tag, off], env=env)
        for tag, off in (("a", "0"), ("b", "1"))
    ]
    pids = [p.pid for p in procs]  # the exact children this test started
    codes: list[int] = []
    try:
        codes = [p.wait(timeout=120) for p in procs]  # waits on the recorded handles only
    finally:
        for p in procs:
            if p.poll() is None:  # on a timeout: signal exactly these handles, never a pattern
                assert p.pid in pids
                p.terminate()
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=10)
    assert codes == [0, 0]
    with Store.open(state, now=NOW) as s:
        with closing(sqlite3.connect(state / "state.db")) as raw:
            got = model.load_ticket(raw, "main", "A-1")
        assert got is not None
        # b's last read (offset 1 + 2 * 19) is the newest of all
        assert got.fields["title"] == "b-19"
        with s.read() as conn:
            assert conn.execute("SELECT count(*) FROM tickets").fetchone()[0] == 1
            assert conn.execute("SELECT count(*) FROM board_members").fetchone()[0] == 2


# -- round 1 review fixes ---------------------------------------------------------------------


def test_hidden_label_sorting_last_among_many_labels_still_tombstones(store: Store) -> None:
    labels = [f"l{i:03d}" for i in range(600)] + ["secret"]  # "secret" sorts after every l###
    res = put(store, ticket("A-1", labels=labels), hidden=HIDE_X)
    assert res.tombstoned
    got = load(store, "A-1")
    assert got is not None and got.tombstone and "secret" in got.fields["labels"]


def test_up_to_ticketctls_label_limit_is_stored_whole(store: Store) -> None:
    labels = [f"l{i:04d}" for i in range(1000)]
    put(store, ticket("A-1", labels=labels))
    got = load(store, "A-1")
    assert got is not None and got.fields["labels"] == labels and not got.degraded


class _CountingRules(HiddenRules):
    """A rules double that records every ``hides`` call and the number of labels it was given."""

    calls: ClassVar[list[int]] = []

    def hides(self, key: str, labels: Iterable[str]) -> bool:
        labels = list(labels)
        type(self).calls.append(len(labels))
        return super().hides(key, labels)


def test_over_cap_labels_with_hidden_labels_fail_closed_without_evaluating_them(
    store: Store,
) -> None:
    labels = [f"l{i:04d}" for i in range(1000)] + ["secret"]  # 1001: above ticketctl's limit
    put(store, ticket("A-1", labels=["ok"]), at=T0)
    _CountingRules.calls.clear()
    rules = _CountingRules(projects=(), labels=("secret",))
    res = put(store, ticket("A-1", labels=labels), at=T1, hidden=rules)
    assert res.tombstoned
    got = load(store, "A-1")
    assert got is not None and got.tombstone and "labels" not in got.fields  # unknown, R8
    assert all(n <= 1 for n in _CountingRules.calls)  # the over-cap list never reaches hides


def test_over_cap_labels_stay_unknown_on_a_later_incomplete_read(store: Store) -> None:
    labels = [f"l{i:04d}" for i in range(1001)]
    put(store, ticket("A-1", labels=labels), hidden=HIDE_X)
    res = put(store, ticket("A-1", labels=[], incomplete=["labels"]), at=T1, hidden=HIDE_X)
    assert res.tombstoned


def test_over_cap_labels_without_hidden_labels_are_invalid_degraded_and_not_evaluated(
    store: Store,
) -> None:
    labels = [f"l{i:04d}" for i in range(1000)] + ["secret"]
    put(store, ticket("A-1", labels=["ok"]), at=T0)
    _CountingRules.calls.clear()
    rules = _CountingRules(projects=(), labels=())
    res = put(store, ticket("A-1", labels=labels), at=T1, hidden=rules)
    got = load(store, "A-1")
    assert not res.tombstoned and got is not None and not got.tombstone
    assert got.fields["labels"] == ["ok"] and got.degraded and "labels" in got.fields["incomplete"]
    assert all(n <= 1 for n in _CountingRules.calls)  # only the stored ("ok") labels


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("blocked", {"value": True, "by": [f"B-{i}" for i in range(1, 502)]}),
        (
            "sprints",
            [
                {"id": i, "name": "s", "state": "active", "start": None, "end": None}
                for i in range(201)
            ],
        ),
    ],
)
def test_over_cap_lists_are_invalid_and_keep_the_stored_value(
    store: Store, name: str, value: Any
) -> None:
    put(store, ticket("A-1"), at=T0)
    stored = load(store, "A-1")
    assert stored is not None
    put(store, ticket("A-1", **{name: value}), at=T1)
    got = load(store, "A-1")
    assert got is not None and got.degraded and name in got.fields["incomplete"]
    assert got.fields[name] == stored.fields[name]


def test_blocked_by_at_ticketctls_limit_is_stored_whole(store: Store) -> None:
    by = [f"B-{i}" for i in range(1, 501)]
    put(store, ticket("A-1", blocked={"value": True, "by": by}))
    got = load(store, "A-1")
    assert got is not None and not got.degraded and len(got.fields["blocked"]["by"]) == 500


def test_a_stub_keeps_gone_at_and_state_since(store: Store) -> None:
    put(store, ticket("A-1"), at=T0)
    gone(store, "A-1", T1)
    before = load(store, "A-1")
    assert before is not None and before.gone_at is not None
    put(store, {"key": "A-1", "site": "main", "incomplete": ["ticket"]}, at=NOW, stub=True)
    got = load(store, "A-1")
    assert got is not None and got.degraded
    assert got.gone_at == before.gone_at and got.state_since == before.state_since


def test_a_sweep_keeps_gone_at_state_since_and_read_at(store: Store) -> None:
    put(store, ticket("A-1", labels=["secret"]), at=T0)
    gone(store, "A-1", T1)
    before = load(store, "A-1")
    assert before is not None and before.gone_at is not None
    with store.write() as tx:
        assert ticketstore.sweep_hidden(tx, HIDE_X) == [("main", "A-1")]
    got = load(store, "A-1")
    assert got is not None and got.tombstone
    assert got.gone_at == before.gone_at and got.state_since == before.state_since
    assert got.read_at == before.read_at


def test_a_read_that_hides_the_row_still_clears_gone_at(store: Store) -> None:
    put(store, ticket("A-1", labels=["secret"]), at=T0)
    gone(store, "A-1", T0 + timedelta(minutes=1))
    put(store, ticket("A-1", labels=["secret"]), at=T1, hidden=HIDE_X)
    got = load(store, "A-1")
    assert got is not None and got.tombstone and got.gone_at is None and got.state_since is None


def test_a_stub_over_a_tombstone_leaves_it_untouched(store: Store) -> None:
    put(store, ticket("A-1", labels=["secret"]), at=T0, hidden=HIDE_X)
    before = load(store, "A-1")
    res = put(store, {"key": "A-1", "site": "main"}, at=T1, stub=True)  # config no longer hides it
    got = load(store, "A-1")
    assert res.tombstoned and got is not None and got.tombstone
    assert got.fields == before.fields if before else False
    assert got.read_at == before.read_at if before else False


def test_a_read_naming_ticket_incomplete_is_a_stub_without_the_argument(store: Store) -> None:
    put(store, ticket("A-1", title="real"), at=T0)
    put(store, {"key": "A-1", "site": "main", "title": "junk", "incomplete": ["ticket"]}, at=T1)
    got = load(store, "A-1")
    assert got is not None and got.degraded and got.fields["title"] == "real"
    assert got.fields["incomplete"] == ["ticket"] and got.read_at == "2026-11-29T10:00:00Z"


def test_a_stale_read_after_a_rekey_leaves_the_new_key_in_the_json(store: Store) -> None:
    put(store, ticket("OLD-1"), at=T1)
    put(store, ticket("NEW-1"), at=T0, requested_key="OLD-1")  # older than the stored read
    got = load(store, "NEW-1")
    assert got is not None and got.fields["key"] == "NEW-1"
    assert json.loads(rows(store, "SELECT ticket_json FROM tickets")[0][0])["key"] == "NEW-1"


def test_a_stale_read_after_a_rekey_of_a_tombstone_keeps_the_new_key(store: Store) -> None:
    put(store, ticket("OLD-1", labels=["secret"]), at=T1, hidden=HIDE_X)
    put(store, ticket("NEW-1", labels=["secret"]), at=T0, requested_key="OLD-1", hidden=HIDE_X)
    got = load(store, "NEW-1")
    assert got is not None and got.tombstone and got.fields["key"] == "NEW-1"


def test_a_move_merges_the_old_keys_state_with_no_old_ticket_row(store: Store) -> None:
    put(store, ticket("NEW-1"), at=T0)
    seed_pin_skip_claim(store, "OLD-1")
    with store.write() as tx:
        tx.conn.execute("INSERT INTO ticket_state VALUES ('main','OLD-1',2,'2026-11-20T00:00:00Z')")
    res = put(store, ticket("NEW-1"), at=T1, requested_key="OLD-1")
    assert res.rekeyed_from is None
    assert rows(store, "SELECT key FROM pins") == [("NEW-1",)]
    assert rows(store, "SELECT key FROM skips") == [("NEW-1",)]
    assert rows(store, "SELECT key FROM claims") == [("NEW-1",)]
    assert rows(store, "SELECT key, consecutive_failures FROM ticket_state") == [("NEW-1", 2)]


def test_a_move_with_nothing_to_merge_is_a_no_op(store: Store) -> None:
    put(store, ticket("NEW-1"), requested_key="OLD-1")
    assert rows(store, "SELECT count(*) FROM pins") == [(0,)]


HIDE_ONLY = HiddenRules(projects=(), labels=("secret",))


def test_a_second_incomplete_labels_read_stays_tombstoned(store: Store) -> None:
    for at in (T0, T1):
        res = put(store, ticket("A-1", labels=[], incomplete=["labels"]), at=at, hidden=HIDE_ONLY)
        assert res.tombstoned
    got = load(store, "A-1")
    assert got is not None and got.tombstone and "labels" not in got.fields


def test_the_sweep_tombstones_a_row_without_labels_and_keeps_them_unknown(store: Store) -> None:
    put(store, ticket("A-1", labels=[], incomplete=["labels"]), at=T0)
    got = load(store, "A-1")
    assert got is not None and "labels" not in got.fields and not got.tombstone
    with store.write() as tx:
        assert ticketstore.sweep_hidden(tx, HIDE_ONLY) == [("main", "A-1")]
    got = load(store, "A-1")
    assert got is not None and got.tombstone and "labels" not in got.fields
    res = put(store, ticket("A-1", labels=[], incomplete=["labels"]), at=T1, hidden=HIDE_ONLY)
    assert res.tombstoned


def test_a_known_label_list_stays_known_on_a_tombstone(store: Store) -> None:
    put(store, ticket("A-1", labels=["secret"]), at=T0, hidden=HIDE_ONLY)
    res = put(store, ticket("A-1", labels=[], incomplete=["labels"]), at=T1, hidden=HIDE_ONLY)
    got = load(store, "A-1")
    assert res.tombstoned and got is not None and got.fields["labels"] == ["secret"]


def test_a_row_with_no_stored_labels_fails_closed_too(store: Store) -> None:
    put(store, ticket("A-1", labels=[], incomplete=["labels"]), at=T0)
    res = put(store, ticket("A-1", labels=[], incomplete=["labels"]), at=T1, hidden=HIDE_ONLY)
    assert res.tombstoned


def test_an_orphan_log_line_survives_a_rollback_and_its_seq_is_not_reused(tmp_path: Path) -> None:
    from ticket_queue.logs import LogFile

    state = tmp_path / "state"
    log = LogFile(state, 10**6, 3)
    record = {
        "event": "unpin",
        "actor": "auto:ticket-queue",
        "actor_source": "system",
        "decision_ids": [],
        "key": "A-1",
        "site": "main",
        "requested_keys": [],
    }
    with Store.open(state, now=NOW) as s:
        appended: list[dict[str, Any]] = []
        with pytest.raises(RuntimeError), s.write() as tx:
            ticketstore.write_ticket(tx, ticket("A-1"), read_at=T0, board="b1")
            appended.append(tx.append_log(log, record))
            raise RuntimeError("boom")
        orphan = appended[0]
        assert rows(s, "SELECT count(*) FROM tickets") == [(0,)]
        assert rows(s, "SELECT count(*) FROM board_members") == [(0,)]
        lines = list(log.records())
        assert [r["seq"] for r in lines] == [orphan["seq"]]  # the line stays: the log is a file
        with s.write() as tx:
            assert tx.next_seq() > orphan["seq"]
