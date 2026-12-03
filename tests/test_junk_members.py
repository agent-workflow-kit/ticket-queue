"""A board_members row that cannot be decoded never crashes a command and never leaks (#123, D-35).

The damaged row has a ``site``, ``key`` or ``board`` that is not UTF-8 (no supported writer
produces one; the tests inject it with ``CAST(x'..' AS TEXT)``). It is an unreadable member: it
is counted in its board's ``pool`` (D-34), never shown, never ranked, claimed or pinned, and it
changes no other output. A key that would be hidden and one that would not give the same output.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.cmdhelpers import run, write_config
from tests.fakes import FakeBins, ticket
from tests.manualhelpers import CONFIG, sql
from tests.prunehelpers import prune
from tests.readhelpers import add_claim, add_pin, add_skip, mark_refreshed, seed_ok, set_account
from tests.test_junk_rows import (
    ACCOUNT,
    HIDDEN_CONFIG,
    READ_COMMANDS,
    REFRESH_CONFIG,
    TS,
    build,
    drop_pool,
    outputs,
    pools,
    sanitize,
)
from tests.tuihelpers import make_ctx
from ticket_queue import model
from ticket_queue.tui import detail, snapshot
from ticket_queue.tui.snapshot import Request

# a key whose project is hidden by HIDDEN_CONFIG (SECRET) and one that is not (AB), each damaged
DAMAGED = {"visible": "x'4142ff2d31'", "hidden": "x'534543524554ff2d31'"}


def add_damaged(column: str, raw: str, board: str = "zeta") -> None:
    """A member row of ``board`` whose ``column`` holds the invalid text ``raw`` (a hex blob)."""
    cols = {"site": "'main'", "key": "'AB-1'", "board": f"'{board}'"}
    cols[column] = f"CAST({raw} AS TEXT)"
    sql(
        "INSERT INTO board_members(site, key, board, first_seen, last_seen) VALUES "
        f"({cols['site']}, {cols['key']}, {cols['board']}, '2026-12-01T00:00:00Z', "
        "'2026-12-01T00:00:00Z')"
    )


EXTRA: list[tuple[str, ...]] = [("rerank", "--dry-run"), ("claims", "--board", "zeta"), ("next",)]


@pytest.mark.parametrize("config_text", [CONFIG, HIDDEN_CONFIG], ids=["no-hidden", "hidden-rules"])
@pytest.mark.parametrize("column", ["site", "key"])
@pytest.mark.parametrize("kind", ["visible", "hidden"])
def test_a_damaged_member_changes_no_output_but_the_pool(
    kind: str,
    column: str,
    config_text: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    commands = READ_COMMANDS + EXTRA
    clean = outputs(
        build(tmp_path / "a", monkeypatch, None, config_text=config_text), capsys, commands
    )
    cfg = build(tmp_path / "b", monkeypatch, None, config_text=config_text)
    add_damaged(column, DAMAGED[kind])
    dirty = outputs(cfg, capsys, commands)
    for argv, got in dirty.items():
        want = clean[argv]
        assert got["code"] == want["code"], argv
        assert got["err"] == want["err"], argv  # no note, no key, nothing
        assert drop_pool(got["out"]) == drop_pool(want["out"]), argv
    zeta = pools(clean["boards"])["zeta"]
    assert zeta is not None and pools(dirty["boards"])["zeta"] == zeta + 1
    assert pools(dirty["boards"])["mid"] == pools(clean["boards"])["mid"]


@pytest.mark.parametrize("column", ["site", "key", "board"])
def test_the_pool_delta_is_the_same_for_a_hidden_and_a_visible_damaged_key(
    column: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: dict[str, Any] = {}
    for kind, raw in DAMAGED.items():
        cfg = build(tmp_path / kind, monkeypatch, None, config_text=HIDDEN_CONFIG)
        add_damaged(column, raw)
        seen[kind] = outputs(cfg, capsys, READ_COMMANDS + EXTRA)
    assert seen["hidden"] == seen["visible"]


def test_a_member_with_a_damaged_board_belongs_to_no_board(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    commands = READ_COMMANDS + EXTRA
    clean = outputs(build(tmp_path / "a", monkeypatch, None), capsys, commands)
    cfg = build(tmp_path / "b", monkeypatch, None)
    add_damaged("board", DAMAGED["visible"])
    assert outputs(cfg, capsys, commands) == clean


@pytest.mark.parametrize("column", ["site", "key", "board"])
def test_the_tui_view_models_skip_a_damaged_member(
    column: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build(tmp_path, monkeypatch, None)
    add_damaged(column, DAMAGED["visible"])
    ctx = make_ctx(tmp_path)
    snap = snapshot.load(ctx, Request(show_all=True))
    assert sorted(r.key for r in snap.rows) == ["AB-1", "AB-2", "AB-3", "AB-4", "AB-5"]
    assert detail.load(ctx, "main:AB-1") is not None


def test_a_damaged_member_never_reaches_a_claim_or_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = build(tmp_path, monkeypatch, None)
    add_damaged("key", DAMAGED["visible"])
    for argv in (("claim", "AB-1ff"), ("pin", "AB-\\xff-1"), ("show", "AB-\\xff-1")):
        code, out, err = run(capsys, cfg, *argv, "--json")
        assert "internal" not in out + err and code in (2, 10, 20), (argv, code, out, err)


# --- refresh heals ------------------------------------------------------------------------------


def refresh_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str | None) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    set_account("acct-me")
    for key in ("APP-1", "APP-2", "APP-3"):
        seed_ok(key, board="main")
    add_claim("APP-2")
    add_pin("APP-1", 1)
    add_skip("APP-3")
    mark_refreshed("main")
    if raw is not None:
        add_damaged("key", raw, board="main")
    return write_config(tmp_path, REFRESH_CONFIG)


def members() -> list[tuple[str, str]]:
    rows = sql("SELECT CAST(site AS BLOB), CAST(key AS BLOB) FROM board_members ORDER BY 1, 2")
    return [(model.ident_text(s), model.ident_text(k)) for s, k in rows]


def scrub(text: str) -> str:
    return TS.sub("<ts>", text)


@pytest.mark.parametrize("argv", [("refresh",), ("refresh", "--full"), ("refresh", "--dry-run")])
def test_refresh_over_a_damaged_member_prints_what_it_prints_without_one(
    argv: tuple[str, ...],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    tickets = [ticket("APP-1"), ticket("APP-2"), ticket("APP-5")]
    got: dict[str, tuple[int, str, str]] = {}
    for name, raw in (
        ("clean", None),
        ("visible", DAMAGED["visible"]),
        ("hidden", DAMAGED["hidden"]),
    ):
        cfg = refresh_world(tmp_path / name, monkeypatch, raw)
        fakebin.scenario("ticketctl", tickets=tickets, account=ACCOUNT)
        code, out, err = run(capsys, cfg, *argv, "--json")
        assert "internal" not in out + err, (name, out, err)
        body = json.loads(out)
        got[name] = (code, json.dumps(sanitize(body), sort_keys=True), scrub(err))
    assert got["hidden"] == got["visible"]  # nothing tells a hidden key from a visible one
    if argv == ("refresh", "--dry-run"):  # reports the stored pools, the damaged member counted
        assert json.loads(got["visible"][1])["boards"][0]["pool"] == 4
        assert json.loads(got["clean"][1])["boards"][0]["pool"] == 3
        for name in ("visible", "clean"):
            code, text, err = got[name]
            got[name] = (code, json.dumps(drop_pool(json.loads(text)), sort_keys=True), err)
    assert got["visible"] == got["clean"]


def test_a_full_refresh_deletes_a_damaged_member_of_its_board(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = refresh_world(tmp_path, monkeypatch, DAMAGED["visible"])
    fakebin.scenario("ticketctl", tickets=[ticket("APP-1"), ticket("APP-2")], account=ACCOUNT)
    code, out, err = run(capsys, cfg, "refresh", "--dry-run", "--json")
    assert code == 0 and len(members()) == 4  # a dry run writes nothing
    code, out, err = run(capsys, cfg, "refresh", "--full", "--json")
    assert code == 0 and "internal" not in out + err, (out, err)
    assert members() == [("main", "APP-1"), ("main", "APP-2")]
    code, out, err = run(capsys, cfg, "list", "--all", "--json")
    assert code == 0 and err == ""


# --- prune --------------------------------------------------------------------------------------


@pytest.mark.parametrize("column", ["site", "key", "board"])
def test_prune_deletes_damaged_members_and_counts_them_like_nothing(
    column: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bodies = []
    for kind in ("clean", "visible", "hidden"):
        cfg = build(tmp_path / kind, monkeypatch, None, config_text=HIDDEN_CONFIG)
        if kind != "clean":
            add_damaged(column, DAMAGED[kind])
        body = prune(capsys, cfg)
        assert not sql("SELECT 1 FROM board_members WHERE instr(CAST(key AS BLOB), x'ff') > 0")
        assert not sql("SELECT 1 FROM board_members WHERE instr(CAST(site AS BLOB), x'ff') > 0")
        assert not sql("SELECT 1 FROM board_members WHERE instr(CAST(board AS BLOB), x'ff') > 0")
        bodies.append(json.dumps(sanitize(body), sort_keys=True))
    if column == "board":
        # a row of a board nobody can name is a row of a removed board: counted like one, when its
        # (valid) key is visible, by the rule that already exists
        assert bodies[1] == bodies[2]
        clean = json.loads(bodies[0])
        clean["removed"]["member_rows"] += 1
        assert json.dumps(clean, sort_keys=True) == bodies[1]
    else:
        assert bodies[0] == bodies[1] == bodies[2]


def test_prune_finishes_over_more_damaged_members_than_one_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = build(tmp_path, monkeypatch, None)
    sql(
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 3000) "
        "INSERT INTO board_members(site, key, board, first_seen, last_seen) "
        "SELECT 'main', CAST(x'ff' || CAST(i AS BLOB) AS TEXT), 'zeta', 'a', 'b' FROM n"
    )
    prune(capsys, cfg)
    assert sql(
        "SELECT count(*) FROM board_members WHERE substr(CAST(key AS BLOB), 1, 1) = x'ff'"
    ) == [(0,)]


# --- the text decoder ----------------------------------------------------------------------------


def test_valid_text_decodes_exactly_as_before() -> None:
    for text in ("", "AB-1", "é日本語😀", "a\x00b", "x" * 100_000):
        assert model.tolerant_text(text.encode()) == text


def test_invalid_text_is_marked_and_never_equals_a_valid_value() -> None:
    got = model.tolerant_text(b"AB-\xff1")
    assert model.is_undecodable(got) and "AB-" in got
    assert not model.is_undecodable("AB-1", "main", "a\x00b")
    assert json_fails(got)


def json_fails(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return True
    return False


@pytest.mark.parametrize("table", ["claims", "pins", "skips"])
@pytest.mark.parametrize("column", ["site", "key"])
def test_a_damaged_claim_pin_or_skip_is_a_silent_hidden_entry(
    table: str,
    column: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    commands = READ_COMMANDS + EXTRA
    clean = outputs(build(tmp_path / "a", monkeypatch, None), capsys, commands)
    cfg = build(tmp_path / "b", monkeypatch, "{}", attach=(table[:-1],))
    sql(f"UPDATE {table} SET {column} = CAST(x'ff41' AS TEXT) WHERE key = 'ZZ-9'")
    sql("DELETE FROM tickets WHERE key = 'ZZ-9'")
    sql("DELETE FROM board_members WHERE key = 'ZZ-9'")
    dirty = outputs(cfg, capsys, commands)
    for argv, got in dirty.items():
        assert "\x00" not in json.dumps(got), argv
        want = clean[argv]
        assert got["code"] == want["code"] and got["err"] == want["err"], argv
        if table == "claims" and argv in ("claims", "claims --board zeta"):
            continue
        assert got["out"] == want["out"], argv
    entries = dirty["claims"]["out"]["claims"]
    extra = [e for e in entries if e.get("hidden")]
    assert table != "claims" or extra and extra[0]["requested_keys"] == []
