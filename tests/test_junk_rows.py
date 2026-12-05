"""A ticket row that cannot be read never crashes a command and never leaks (issue #120, D-34).

Every shape in ``junkhelpers.JUNK`` is injected into a private store beside a few good tickets.
The differential tests build the same world with and without the junk row in two state directories
and compare what every command prints; the hidden-safety tests compare a junk row of a hidden
project with one of a visible project.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from tests.claimhelpers import good, live
from tests.cmdhelpers import run, write_config
from tests.fakes import FakeBins, ticket
from tests.junkhelpers import JUNK, TOLERATED, UNREADABLE, inject
from tests.manualhelpers import CONFIG, config_file, dump, sql
from tests.readhelpers import add_claim, add_pin, add_skip, mark_refreshed, seed_ok, set_account
from tests.rerankhelpers import REVERSE, seed_three
from tests.rerankhelpers import config as rerank_config
from tests.tuihelpers import make_ctx
from ticket_queue import model
from ticket_queue.store import Store
from ticket_queue.tui import detail, snapshot
from ticket_queue.tui.snapshot import Request

JUNK_KEY = "ZZ-9"
HIDDEN_CONFIG = CONFIG + "hidden:\n  projects: [SECRET]\n  labels: [secret]\n"
TS = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")

READ_COMMANDS: list[tuple[str, ...]] = [
    ("list",),
    ("list", "--all"),
    ("list", "--all", "--query", "status = 'To Do'"),
    ("list", "--board", "zeta"),
    ("list", "--claimed"),
    ("list", "--skipped"),
    ("list", "--claimed", "--skipped"),
    ("boards",),
    ("claims",),
    ("claims", "--board", "zeta"),
    ("next",),
    ("next", "--query", "status = 'To Do'"),
    ("show", "AB-1"),
    ("why", "AB-1"),
    ("why", "AB-2"),
]
KEYED = [("show", JUNK_KEY), ("why", JUNK_KEY)]


def build(
    world: Path,
    monkeypatch: pytest.MonkeyPatch,
    junk: str | bytes | None,
    *,
    key: str = JUNK_KEY,
    config_text: str = CONFIG,
    attach: tuple[str, ...] = (),
) -> Path:
    """A world of good tickets, plus (when ``junk``) one junk row for ``key`` in board zeta."""
    world.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(world / "state"))
    set_account("acct-me")
    for k in ("AB-1", "AB-2", "AB-3", "AB-4"):
        seed_ok(k)
    seed_ok("AB-5", board="mid", incomplete=["estimate"])
    add_claim("AB-2")
    add_skip("AB-3")
    add_pin("AB-4", 1)
    if junk is not None:
        inject(key, junk)
        if "claim" in attach:
            add_claim(key)
        if "pin" in attach:
            add_pin(key, 2)
        if "skip" in attach:
            add_skip(key)
    mark_refreshed("zeta")
    mark_refreshed("mid")
    return config_file(world, config_text)


def sanitize(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: sanitize(v) for k, v in value.items() if not k.endswith(("_s", "_ms"))}
    if isinstance(value, list):
        return [sanitize(v) for v in value]
    if isinstance(value, str):
        return TS.sub("<ts>", value)
    return value


def drop_pool(value: Any) -> Any:
    """``value`` without the board ``pool`` counts and the ``unreadable_rows`` warning (D-40):
    the two places a junk row is counted in."""
    if isinstance(value, dict):
        return {
            k: drop_pool(_without_unreadable(v) if k == "warnings" else v)
            for k, v in value.items()
            if k != "pool"
        }
    if isinstance(value, list):
        return [drop_pool(v) for v in value]
    return value


def _without_unreadable(warnings: Any) -> Any:
    if not isinstance(warnings, list):
        return warnings
    return [w for w in warnings if not (isinstance(w, dict) and w.get("code") == "unreadable_rows")]


def outputs(
    cfg: Path,
    capsys: pytest.CaptureFixture[str],
    commands: list[tuple[str, ...]],
    *,
    rename: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for argv in commands:
        code, text, err = run(capsys, cfg, *argv, "--json")
        for old, new in (rename or {}).items():
            text, err = text.replace(old, new), err.replace(old, new)
        assert "internal" not in text + err, (argv, err[:300])
        label = " ".join(argv)
        for old, new in (rename or {}).items():
            label = label.replace(old, new)
        out[label] = {
            "code": code,
            "out": sanitize(json.loads(text)) if text.strip() else None,
            "err": TS.sub("<ts>", err),
        }
    return out


def pools(entry: dict[str, Any]) -> dict[str, int | None]:
    return {b["board"]: b.get("pool") for b in entry["out"]["boards"]}


# --- every shape, every read command ----------------------------------------------------------


@pytest.mark.parametrize("name", UNREADABLE)
def test_an_unreadable_row_changes_no_other_output(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clean = outputs(build(tmp_path / "a", monkeypatch, None), capsys, READ_COMMANDS + KEYED)
    dirty = outputs(build(tmp_path / "b", monkeypatch, JUNK[name]), capsys, READ_COMMANDS + KEYED)
    assert dirty.keys() == clean.keys()
    for argv, got in dirty.items():
        want = clean[argv]
        assert got["code"] == want["code"], argv
        assert drop_pool(got["out"]) == drop_pool(want["out"]), argv
        if argv.startswith(("show ", "why ")) and JUNK_KEY in argv:
            assert got["code"] == 10, argv  # as a key nothing stores
            assert got["err"] == want["err"], argv
            continue
        # a note, once, generic: only how many rows
        notes = [line for line in got["err"].splitlines() if line.startswith("note:")]
        assert len(notes) <= 1, argv
        if notes:
            assert notes == [
                "note: 1 stored ticket row cannot be read and is ignored; a refresh rewrites a "
                "row when its ticket is read again"
            ]
        assert JUNK_KEY not in got["err"], argv
    # the pool counts the row (as the existing unreadable-member design says), nothing else moves
    zeta = pools(clean["boards"])["zeta"]
    assert zeta is not None and pools(dirty["boards"])["zeta"] == zeta + 1
    assert pools(dirty["boards"])["mid"] == pools(clean["boards"])["mid"]


@pytest.mark.parametrize("name", UNREADABLE)
def test_commands_print_the_note_once_and_exit_as_documented(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = build(tmp_path, monkeypatch, JUNK[name])
    for argv in (
        ("list",),
        ("list", "--all"),
        ("boards",),
        ("claims",),
        ("next",),
        ("why", "AB-1"),
    ):
        code, out, err = run(capsys, cfg, *argv, "--json")
        assert code == 0, (argv, err)
        assert len([x for x in err.splitlines() if x.startswith("note:")]) == 1, argv
        assert JUNK_KEY not in out + err, argv
        for needle in ("Ticket ZZ", "OTHER-1", "backend"):
            assert needle not in err
    code, out, err = run(capsys, cfg, "--quiet", "list", "--json")
    assert code == 0 and err == ""  # --quiet drops the note like every note
    for argv in KEYED:
        code, out, err = run(capsys, cfg, *argv, "--json")
        assert code == 10, (argv, out)  # not found, as the interface says for a key in no pool
        assert json.loads(out)["error"]["code"] == "not_found"


@pytest.mark.parametrize("name", sorted(TOLERATED))
def test_a_readable_oddity_never_crashes_a_command(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = build(tmp_path, monkeypatch, JUNK[name])
    got = outputs(cfg, capsys, READ_COMMANDS + KEYED)
    assert all(v["code"] in (0, 22) for k, v in got.items() if not k.endswith(JUNK_KEY)), got


# --- claims, pins and skips of an unreadable row ----------------------------------------------


@pytest.mark.parametrize("name", ["invalid_json", "list", "missing_key", "invalid_utf8_blob"])
def test_a_claim_pin_or_skip_on_an_unreadable_row_is_never_described(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = build(tmp_path, monkeypatch, JUNK[name], attach=("claim", "pin", "skip"))
    got = outputs(cfg, capsys, READ_COMMANDS)
    entries = got["claims"]["out"]["claims"]
    junk = [e for e in entries if e["key"] == JUNK_KEY]
    assert junk == [{"site": "main", "key": JUNK_KEY, "requested_keys": [], "hidden": True}]
    listed = json.dumps(got["list --all"]["out"])
    assert JUNK_KEY not in listed
    # the pin of the unreadable row takes no place in the numbering of the live pins
    (pinned,) = [t for t in got["list --all"]["out"]["tickets"] if t["key"] == "AB-4"]
    assert pinned["pinned"]["pin_position"] == 1


@pytest.mark.parametrize("verb", ["pin", "skip", "unpin", "unskip", "claim", "release", "move"])
def test_writing_commands_refuse_an_unreadable_row_like_a_hidden_one(
    verb: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    live(fakebin, good(JUNK_KEY))
    cfg = build(tmp_path, monkeypatch, "{not json", attach=("claim", "pin", "skip"))
    args = {"move": ["--top"], "release": ["--holder", "agent-1"]}.get(verb, [])
    argv = [verb, JUNK_KEY, *args] if verb != "move" else ["move", JUNK_KEY, "--top"]
    code, out, err = run(capsys, cfg, *argv, "--json")
    assert "internal" not in out + err, (argv, out, err)
    assert code == (0 if verb == "release" else 20), (argv, code, out)
    assert "{not json" not in out + err


# --- hidden safety ----------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["invalid_json", "list", "missing_key", "labels_not_list"])
def test_a_junk_row_of_a_hidden_ticket_prints_the_same_as_one_of_a_visible_ticket(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    commands = READ_COMMANDS + [("show", "K-9"), ("why", "K-9")]
    worlds = {}
    for label, key, cfg_text in [
        ("visible", "ZZ-9", HIDDEN_CONFIG),  # a visible project, the rules on
        ("hidden", "SECRET-9", HIDDEN_CONFIG),  # a project the rules hide
        ("visible_norules", "ZZ-9", CONFIG),
        ("hidden_norules", "SECRET-9", CONFIG),
    ]:
        cfg = build(
            tmp_path / label,
            monkeypatch,
            JUNK[name],
            key=key,
            config_text=cfg_text,
            attach=("claim", "pin", "skip"),
        )
        worlds[label] = outputs(
            cfg,
            capsys,
            [c if "K-9" not in c else (c[0], key) for c in commands],
            rename={key: "K-9"},
        )
    reference = worlds["visible"]
    for label, got in worlds.items():
        assert got == reference, label


def test_the_junk_note_is_the_same_with_and_without_hidden_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = []
    for label, cfg_text in (("on", HIDDEN_CONFIG), ("off", CONFIG)):
        cfg = build(tmp_path / label, monkeypatch, "{not json", config_text=cfg_text)
        _, _, err = run(capsys, cfg, "list", "--json")
        notes.append(err)
    assert notes[0] == notes[1] != ""


def test_the_sweep_tombstones_an_unreadable_row_when_the_hidden_lists_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for label, value in (("text", "{not json"), ("blob", b"\xff\xfe"), ("deep", "[" * 200_000)):
        world = tmp_path / label
        build(world, monkeypatch, value)
        cfg = write_config(world, HIDDEN_CONFIG, name="hidden.yaml")
        code, out, err = run(capsys, cfg, "pin", "AB-1", "--json")
        assert code == 0 and "internal" not in out + err, (label, out, err)
        ((text, hidden_at),) = sql(
            "SELECT ticket_json, hidden_at FROM tickets WHERE key = ?", JUNK_KEY
        )
        assert hidden_at is not None
        assert json.loads(text) == {"key": JUNK_KEY, "site": "main"}
        _, listed, _ = run(capsys, cfg, "boards", "--json")
        zeta = next(b for b in json.loads(listed)["boards"] if b["board"] == "zeta")
        assert zeta["pool"] == 4  # a tombstone is hidden: no longer counted


# --- re-rank ----------------------------------------------------------------------------------


@pytest.mark.parametrize("dry", [True, False])
@pytest.mark.parametrize("name", UNREADABLE)
def test_rerank_ignores_an_unreadable_row(
    name: str, dry: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_three()
    inject("AB-9", JUNK[name])
    cfg = rerank_config(tmp_path, REVERSE)
    argv = ["rerank", *(["--dry-run"] if dry else []), "--json"]
    code, out, err = run(capsys, cfg, *argv)
    assert code == 0 and "internal" not in out + err, (code, err[:300])
    body = json.loads(out)
    (res,) = [r for r in body["results"] if r["board"] == "zeta"]
    assert res["candidates"] == 3
    assert "AB-9" not in out
    assert len([x for x in err.splitlines() if x.startswith("note:")]) == 1
    if not dry:
        code, listed, _ = run(capsys, cfg, "list", "--json")
        assert [t["key"] for t in json.loads(listed)["tickets"]] == ["AB-3", "AB-2", "AB-1"]


def test_rerank_never_hands_the_model_a_row_it_cannot_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = tmp_path / "stdin.json"
    body = f"""
        import json, sys
        raw = sys.stdin.read()
        open({str(seen)!r}, "w").write(raw)
        doc = json.loads(raw)
        keys = [c["key"] for c in doc["candidates"]]
        print(json.dumps({{"schema_version": 1, "run_id": doc["run_id"],
                          "ranking": [{{"key": k, "reason": "r"}} for k in keys]}}))
    """
    seed_three()
    inject("AB-9", '{"key": "AB-9", "title": "SENTINEL-TITLE"}')
    inject("AB-8", '{"key": "AB-8", "site": "main", "title": "SENTINEL-TITLE", "labels": "x"}')
    cfg = rerank_config(tmp_path, body)
    code, out, err = run(capsys, cfg, "rerank", "--json")
    assert code == 0, err
    raw = seen.read_text()
    assert "SENTINEL-TITLE" not in raw and "AB-9" not in raw and "AB-8" not in raw


def test_rerank_applies_a_stored_result_after_a_covered_row_became_unreadable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_three()
    seed_ok("AB-4")
    cfg = rerank_config(tmp_path, REVERSE)
    assert run(capsys, cfg, "rerank", "--json")[0] == 0
    sql("UPDATE tickets SET ticket_json = '{broken' WHERE key = 'AB-4'")
    for argv in (
        ("list", "--all"),
        ("next",),
        ("why", "AB-1"),
        ("rerank",),
        ("rerank", "--dry-run"),
    ):
        code, out, err = run(capsys, cfg, *argv, "--json")
        assert code in (0, 22) and "internal" not in out + err, (argv, err[:300])
    code, out, _ = run(capsys, cfg, "list", "--json")
    assert "AB-4" not in out


# --- refresh ----------------------------------------------------------------------------------

REFRESH_CONFIG = """\
ticketctl:
  default_site: main
boards:
  main:
    source: {projects: [APP]}
    rules: {sprint: false}
"""
ACCOUNT = {"account_id": "acct-me", "display_name": "Me"}


def refresh_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | bytes) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    Store.open().close()
    inject("APP-2", value, board="main")
    inject("APP-7", value, board="main")
    return write_config(tmp_path, REFRESH_CONFIG)


@pytest.mark.parametrize(
    "name", ["invalid_json", "list", "missing_key", "invalid_utf8_blob", "deep_nesting"]
)
def test_refresh_dry_run_over_unreadable_rows(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = refresh_world(tmp_path, monkeypatch, JUNK[name])
    fakebin.scenario("ticketctl", tickets=[ticket("APP-1"), ticket("APP-2")], account=ACCOUNT)
    before = dump()
    code, out, err = run(capsys, cfg, "refresh", "--dry-run", "--json")
    assert code == 0 and "internal" not in out + err, (out, err)
    assert dump() == before  # nothing written


@pytest.mark.parametrize(
    "name", ["invalid_json", "list", "missing_key", "invalid_utf8_blob", "deep_nesting"]
)
def test_refresh_heals_a_row_when_its_ticket_is_read_again_and_drops_departed_ones(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = refresh_world(tmp_path, monkeypatch, JUNK[name])
    # APP-2 is fetched again (healed); APP-7 left the pool and is never fetched (stays dropped)
    fakebin.scenario("ticketctl", tickets=[ticket("APP-1"), ticket("APP-2")], account=ACCOUNT)
    for argv in (("refresh", "--json"), ("refresh", "--full", "--json")):
        code, out, err = run(capsys, cfg, *argv)
        assert code == 0 and "internal" not in out + err, (argv, out, err)
    code, out, err = run(capsys, cfg, "list", "--all", "--json")
    assert code == 0
    assert sorted(t["key"] for t in json.loads(out)["tickets"]) == ["APP-1", "APP-2"]
    assert [x for x in err.splitlines() if x.startswith("note:")] == []
    (row,) = sql("SELECT ticket_json FROM tickets WHERE key = 'APP-2'")
    assert json.loads(row[0])["key"] == "APP-2"
    # a refresh never writes a row it cannot itself read back
    for site, key, text in sql("SELECT site, key, CAST(ticket_json AS BLOB) FROM tickets"):
        if key != "APP-7":
            model.decode_fields(text, site, key)


def test_a_moved_ticket_whose_old_row_is_unreadable_still_refreshes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = refresh_world(tmp_path, monkeypatch, "{not json")
    moved = ticket("APP-70", requested_key="APP-7")
    fakebin.scenario("ticketctl", tickets=[moved, ticket("APP-1")], account=ACCOUNT)
    code, out, err = run(capsys, cfg, "refresh", "--full", "--json")
    assert code == 0 and "internal" not in out + err, (out, err)


# --- the other read paths ---------------------------------------------------------------------


@pytest.mark.parametrize("name", UNREADABLE)
def test_validate_and_next_claim_with_an_unreadable_row(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = build(tmp_path, monkeypatch, JUNK[name])
    live(fakebin, good("AB-1"), good("AB-3"))
    code, out, err = run(capsys, cfg, "validate", "--json")
    assert "internal" not in out + err, err[:300]
    assert code == 12, out  # the tickets check fails with the count (D-40)
    assert [c["count"] for c in json.loads(out)["checks"] if c["name"] == "tickets"] == [1]
    code, out, err = run(capsys, cfg, "next", "--claim", "--json", "--holder", "h1")
    assert code == 0 and "internal" not in out + err, (out, err)
    assert json.loads(out)["ticket"]["key"] == "AB-1"
    assert len([x for x in err.splitlines() if x.startswith("note:")]) == 1


@pytest.mark.parametrize("name", UNREADABLE)
def test_the_tui_snapshot_and_detail_skip_an_unreadable_row(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build(tmp_path, monkeypatch, JUNK[name], attach=("claim", "pin"))
    ctx = make_ctx(tmp_path)
    snap = snapshot.load(ctx, Request(show_all=True))
    keys = [r.key for r in snap.rows]
    assert JUNK_KEY not in keys and "AB-1" in keys
    assert detail.load(ctx, f"main:{JUNK_KEY}") is None
    assert detail.load(ctx, "main:AB-1") is not None


# --- the store layer --------------------------------------------------------------------------


@pytest.mark.parametrize("name", UNREADABLE)
def test_from_row_raises_a_generic_error_that_carries_no_content(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    Store.open().close()
    inject(JUNK_KEY, JUNK[name])
    with Store.open() as store, store.read() as conn:
        with pytest.raises(model.UnreadableRow) as caught:
            model.load_ticket(conn, "main", JUNK_KEY)
        assert JUNK_KEY not in str(caught.value)
        found: list[tuple[str, str]] = []
        assert list(model.load_all(conn, found)) == []
        assert found == [("main", JUNK_KEY)]
        assert model.load_readable(conn, "main", JUNK_KEY) is None
        assert model.has_row(conn, "main", JUNK_KEY)


def test_a_text_value_that_is_not_utf8_is_one_unreadable_row_not_a_broken_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    Store.open().close()
    seed_ok("AB-1")
    inject("AB-2", "x")
    sql("UPDATE tickets SET ticket_json = CAST(x'fffe' AS TEXT) WHERE key = 'AB-2'")
    seed_ok("AB-3")
    with Store.open() as store, store.read() as conn:
        found: list[tuple[str, str]] = []
        assert [t.key for t in model.load_all(conn, found)] == ["AB-1", "AB-3"]
        assert found == [("main", "AB-2")]


def test_a_readable_row_round_trips_and_a_tombstone_is_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    seed_ok("AB-1", labels=["a"])
    inject("AB-2", json.dumps({"site": "main", "key": "AB-2"}))  # a tombstone's shape
    inject("AB-3", json.dumps({"site": "main", "key": "AB-3", "labels": None, "title": None}))
    with Store.open() as store, store.read() as conn:
        assert [t.key for t in model.load_all(conn)] == ["AB-1", "AB-2", "AB-3"]


# --- text columns that are not UTF-8, hidden junk rows and hostile JSON in side tables ---------

BAD_TEXT = "CAST(x'fffe' AS TEXT)"
DEEP = "[" * 100_000


@pytest.mark.parametrize("column", ["ticket_json", "description"])
def test_refresh_heals_a_row_whose_text_column_is_not_utf8(
    column: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = refresh_world(tmp_path, monkeypatch, json.dumps({"site": "main", "key": "APP-2"}))
    sql(f"UPDATE tickets SET {column} = {BAD_TEXT} WHERE key = 'APP-2'")
    fakebin.scenario("ticketctl", tickets=[ticket("APP-1"), ticket("APP-2")], account=ACCOUNT)
    for argv in (("refresh", "--json"), ("refresh", "--full", "--json")):
        code, out, err = run(capsys, cfg, *argv)
        assert code == 0 and "internal" not in out + err, (argv, out, err)
    code, out, err = run(capsys, cfg, "list", "--all", "--json")
    assert sorted(t["key"] for t in json.loads(out)["tickets"]) == ["APP-1", "APP-2"]
    with Store.open() as store, store.read() as conn:
        assert model.load_ticket(conn, "main", "APP-2") is not None


def test_a_description_that_is_not_utf8_is_one_unreadable_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    Store.open().close()
    seed_ok("AB-1")
    seed_ok("AB-2")
    seed_ok("AB-3")
    sql(f"UPDATE tickets SET description = {BAD_TEXT} WHERE key = 'AB-2'")
    with Store.open() as store, store.read() as conn:
        found: list[tuple[str, str]] = []
        assert [t.key for t in model.load_all(conn, found)] == ["AB-1", "AB-3"]
        assert found == [("main", "AB-2")]


def corrupt_ident(column: str, key: str = JUNK_KEY) -> None:
    """Make the ``site`` or ``key`` of a ticket row non-UTF-8 text (a row no board lists)."""
    sql(f"UPDATE tickets SET {column} = CAST(x'ff41' AS TEXT) WHERE key = ?", key)
    sql("DELETE FROM board_members WHERE key = ?", key)


@pytest.mark.parametrize("column", ["key", "site"])
def test_a_site_or_key_that_is_not_utf8_changes_no_other_output(
    column: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clean = outputs(build(tmp_path / "a", monkeypatch, None), capsys, READ_COMMANDS)
    cfg = build(tmp_path / "b", monkeypatch, "{}")
    corrupt_ident(column)
    assert outputs(cfg, capsys, READ_COMMANDS) == clean  # no board lists it: nothing moves


@pytest.mark.parametrize("column", ["key", "site"])
def test_refresh_and_the_sweep_survive_a_site_or_key_that_is_not_utf8(
    column: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = refresh_world(tmp_path, monkeypatch, "{}")
    corrupt_ident(column, "APP-7")
    fakebin.scenario("ticketctl", tickets=[ticket("APP-1"), ticket("APP-2")], account=ACCOUNT)
    code, out, err = run(capsys, cfg, "refresh", "--json")
    assert code == 0 and "internal" not in out + err, (out, err)
    hidden = write_config(tmp_path, HIDDEN_CONFIG, name="hidden.yaml")
    code, out, err = run(capsys, hidden, "list", "--json")
    assert code == 0 and "internal" not in out + err, (out, err)


def test_the_sweep_survives_a_key_that_is_not_utf8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    build(tmp_path, monkeypatch, "{not json")
    corrupt_ident("key")
    cfg = write_config(tmp_path, HIDDEN_CONFIG, name="hidden.yaml")
    code, out, err = run(capsys, cfg, "pin", "AB-1", "--json")
    assert code == 0 and "internal" not in out + err, (out, err)


@pytest.mark.parametrize("name", ["invalid_json", "list", "missing_key", "invalid_utf8_blob"])
def test_a_junk_row_that_is_already_hidden_is_silent_like_a_healthy_hidden_row(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clean = outputs(build(tmp_path / "a", monkeypatch, None), capsys, READ_COMMANDS)
    cfg = build(tmp_path / "b", monkeypatch, JUNK[name])
    sql("UPDATE tickets SET hidden_at = '2026-12-01T00:00:00Z' WHERE key = ?", JUNK_KEY)
    assert outputs(cfg, capsys, READ_COMMANDS) == clean  # no pool count and no note either
    for argv in KEYED:  # a hidden key is refused like any tombstone, never described
        code, out, err = run(capsys, cfg, *argv, "--json")
        assert code == 20 and json.loads(out)["error"]["reason"] == "hidden", (argv, out)


def test_the_sweep_leaves_a_hidden_junk_row_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    build(tmp_path, monkeypatch, "{not json")
    sql("UPDATE tickets SET hidden_at = '2026-12-01T00:00:00Z' WHERE key = ?", JUNK_KEY)
    cfg = write_config(tmp_path, HIDDEN_CONFIG, name="hidden.yaml")
    code, out, err = run(capsys, cfg, "boards", "--json")
    assert code == 0 and not [x for x in err.splitlines() if x.startswith("note:")], err
    zeta = next(b for b in json.loads(out)["boards"] if b["board"] == "zeta")
    assert zeta["pool"] == 4


def test_hostile_claim_labels_never_crash_a_read_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = build(tmp_path, monkeypatch, None)
    for value in (f"'{DEEP}'", BAD_TEXT, "'[1, null]'", "'{}'"):
        sql(f"UPDATE claims SET labels_json = {value} WHERE key = 'AB-2'")
        for argv in (("list", "--all"), ("list", "--claimed"), ("claims",), ("next",)):
            code, out, err = run(capsys, cfg, *argv, "--json")
            assert code == 0 and "internal" not in out + err, (value, argv, err[:300])


def test_hostile_claim_labels_never_crash_a_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = refresh_world(tmp_path, monkeypatch, "{}")
    fakebin.scenario("ticketctl", tickets=[ticket("APP-1"), ticket("APP-2")], account=ACCOUNT)
    assert run(capsys, cfg, "refresh", "--json")[0] == 0
    add_claim("APP-1")
    for value in (f"'{DEEP}'", BAD_TEXT, "'[1]'"):
        sql(f"UPDATE claims SET labels_json = {value}, last_state = NULL WHERE key = 'APP-1'")
        code, out, err = run(capsys, cfg, "refresh", "--json")
        assert code == 0 and "internal" not in out + err, (value, out, err)


@pytest.mark.parametrize("value", [f"'{DEEP}'", BAD_TEXT])
def test_a_hostile_stored_rerank_result_is_ignored(
    value: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_three()
    cfg = rerank_config(tmp_path, REVERSE)
    assert run(capsys, cfg, "rerank", "--json")[0] == 0
    sql(f"UPDATE rerank_results SET result_json = {value}")
    for argv in (("list",), ("next",), ("why", "AB-1"), ("rerank", "--dry-run")):
        code, out, err = run(capsys, cfg, *argv, "--json")
        assert code == 0 and "internal" not in out + err, (argv, err[:300])
    code, out, _ = run(capsys, cfg, "list", "--json")
    assert [t["key"] for t in json.loads(out)["tickets"]] == ["AB-1", "AB-2", "AB-3"]


@pytest.mark.parametrize("value", [f"'{DEEP}'", BAD_TEXT])
def test_the_sweep_and_refresh_survive_a_hostile_stored_rerank_result(
    value: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = build(tmp_path, monkeypatch, "{not json")
    sql(
        f"INSERT INTO rerank_results(board, input_hash, result_json) VALUES ('zeta', 'h1', {value})"
    )
    assert cfg.exists()
    hidden = write_config(tmp_path, HIDDEN_CONFIG, name="hidden.yaml")
    code, out, err = run(capsys, hidden, "pin", "AB-1", "--json")  # the sweep tombstones ZZ-9
    assert code == 0 and "internal" not in out + err, (out, err)
    assert sql("SELECT count(*) FROM rerank_results") == [(1,)]  # it names nothing: kept


def test_a_hostile_rerank_state_never_crashes_a_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_three()
    cfg = rerank_config(tmp_path, REVERSE)
    sql("INSERT INTO meta(key, value) VALUES ('rerank_state:zeta', ?)", DEEP)
    for argv in (("rerank", "--dry-run"), ("list",)):
        code, out, err = run(capsys, cfg, *argv, "--json")
        assert "internal" not in out + err, (argv, err[:300])


def test_an_oversized_ticket_is_never_read_past_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    Store.open().close()
    inject("AB-1", JUNK["oversized"])
    with Store.open() as store, store.read() as conn:
        (row,) = conn.execute(f"SELECT {model.TICKET_BLOB_SQL} FROM tickets").fetchall()
        assert len(row[0]) == model.MAX_ROW_BYTES + 1  # only the cap and one byte are read
        with pytest.raises(model.UnreadableRow, match="too large"):
            model.load_ticket(conn, "main", "AB-1")


@pytest.mark.parametrize("column", ["key", "site"])
@pytest.mark.parametrize("command", ["show", "why"])
def test_show_and_why_answer_not_found_for_a_site_or_key_that_is_not_utf8(
    command: str,
    column: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = build(tmp_path, monkeypatch, "{}")
    corrupt_ident(column)
    code, out, err = run(capsys, cfg, command, JUNK_KEY, "--json")
    assert "internal" not in out + err, (out, err)
    assert code == 10 and "not_found" in out + err, (code, out, err)


@pytest.mark.parametrize("column", ["key", "site"])
def test_load_member_rows_survives_a_member_and_ticket_that_are_not_utf8(
    column: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build(tmp_path, monkeypatch, "{}")
    sql(f"UPDATE board_members SET {column} = CAST(x'ff41' AS TEXT) WHERE key = ?", JUNK_KEY)
    sql(f"UPDATE tickets SET {column} = CAST(x'ff41' AS TEXT) WHERE key = ?", JUNK_KEY)
    with Store.open() as store, store.read() as conn:
        rows = model.load_member_rows(conn, "zeta")
    assert any("\\xff" in (site + key) for site, key, _row in rows), rows
