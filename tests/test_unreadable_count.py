"""The count of unreadable stored ticket rows: ``validate`` and the ``--json`` warning (issue #124).

D-40: only a count is reported (never a key, title, project or byte of a row), and the
validate count covers every unreadable ticket row (a damaged tombstone too), so it is the same
whether or not the ticket would have been hidden. The read-command count excludes damaged
tombstones (D-34, silent).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.claimhelpers import good, live
from tests.cmdhelpers import run
from tests.fakes import FakeBins
from tests.helpers import validate_against
from tests.junkhelpers import JUNK, UNREADABLE, inject
from tests.manualhelpers import CONFIG, sql
from tests.test_junk_rows import HIDDEN_CONFIG, build
from ticket_queue.store import Store

SENTINEL = "SENTINEL77"
MESSAGE = "{n} stored ticket row{s} cannot be read"


def tickets_check(body: dict[str, Any]) -> dict[str, Any] | None:
    found = [c for c in body["checks"] if c["name"] == "tickets"]
    assert len(found) <= 1
    return found[0] if found else None


def validate(cfg: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any], str]:
    code, out, err = run(capsys, cfg, "validate", "--json")
    return code, json.loads(out), err


def damaged_ident(column: str) -> None:
    """A ``tickets`` row whose ``site`` or ``key`` is not valid UTF-8 (nothing can name it)."""
    site, key = ("CAST(x'ff41' AS TEXT)", "'ZZ-1'") if column == "site" else ("'main'", "x'ff42'")
    key = key if column == "site" else f"CAST({key} AS TEXT)"
    sql(
        f"INSERT INTO tickets(site, key, ticket_json, degraded, read_at, first_seen, last_seen) "
        f"VALUES ({site}, {key}, '{{}}', 0, '2036-01-01T00:00:00Z', '2036-01-01T00:00:00Z', "
        "'2036-01-01T00:00:00Z')"
    )


# --- validate ---------------------------------------------------------------------------------


def test_validate_has_no_tickets_check_when_every_row_is_readable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = build(tmp_path, monkeypatch, None)
    code, body, _ = validate(cfg, capsys)
    assert code == 0 and tickets_check(body) is None
    validate_against("cli/validate.json", body)


def test_validate_without_a_store_has_no_tickets_check_and_creates_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    from tests.manualhelpers import config_file
    from ticket_queue import statedir

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    code, body, _ = validate(config_file(tmp_path), capsys)
    assert code == 0 and tickets_check(body) is None
    assert not (statedir.state_directory() / "state.db").exists()


@pytest.mark.parametrize("name", UNREADABLE)
def test_one_unreadable_row_fails_the_tickets_check_with_a_count(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = build(tmp_path, monkeypatch, JUNK[name])
    code, body, _ = validate(cfg, capsys)
    check = tickets_check(body)
    assert code == 12 and body["ok"] is False
    assert check == {
        "name": "tickets",
        "ok": False,
        "message": "1 stored ticket row cannot be read",
        "count": 1,
    }
    validate_against("cli/validate.json", body)


def test_many_unreadable_rows_are_counted_whatever_their_damage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = build(tmp_path, monkeypatch, JUNK["invalid_json"])
    inject("ZZ-2", JUNK["list"])
    inject("ZZ-3", JUNK["status_string"], board=None)  # in no pool: still a stored row
    inject("ZZ-4", JUNK["invalid_utf8_blob"], site="other")
    damaged_ident("key")
    damaged_ident("site")
    code, body, _ = validate(cfg, capsys)
    assert code == 12
    assert tickets_check(body) == {
        "name": "tickets",
        "ok": False,
        "message": "6 stored ticket rows cannot be read",
        "count": 6,
    }
    validate_against("cli/validate.json", body)
    code, out, _ = run(capsys, cfg, "validate")
    assert code == 12
    assert "FAIL tickets: 6 stored ticket rows cannot be read\n" in out


def test_a_damaged_tombstone_is_counted_too(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = build(tmp_path, monkeypatch, JUNK["invalid_json"])
    sql("UPDATE tickets SET hidden_at = '2036-01-01T00:00:00Z' WHERE key = 'ZZ-9'")
    _, body, _ = validate(cfg, capsys)
    check = tickets_check(body)
    assert check is not None and check["count"] == 1


def test_damaged_rows_of_other_tables_are_not_counted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = build(tmp_path, monkeypatch, None)
    sql("UPDATE pins SET key = CAST(x'ff' AS TEXT)")
    sql("UPDATE claims SET site = CAST(x'ff' AS TEXT)")
    sql("UPDATE board_members SET key = CAST(x'fe' AS TEXT) WHERE key = 'AB-5'")
    sql("UPDATE skips SET key = CAST(x'fd' AS TEXT)")
    sql("INSERT INTO ticket_state(site, key) VALUES ('main', CAST(x'fc' AS TEXT))")
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', CAST(x'fb' AS TEXT), 'AB-1')")
    code, body, _ = validate(cfg, capsys)
    assert code == 0 and tickets_check(body) is None


def test_no_content_of_a_row_reaches_the_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    key = f"{SENTINEL}-1"
    cfg = build(
        tmp_path,
        monkeypatch,
        json.dumps({"key": key, "site": "main", "title": SENTINEL, "labels": SENTINEL}),
        key=key,
    )
    inject(f"{SENTINEL}-2", f"{{{SENTINEL}", board=None)
    sql(
        "INSERT INTO tickets(site, key, ticket_json, degraded, read_at, first_seen, last_seen) "
        "VALUES ('main', CAST(x'ff53454e54' AS TEXT), '{}', 0, 'x', 'x', 'x')"
    )
    for argv in (("validate",), ("validate", "--json")):
        code, out, err = run(capsys, cfg, *argv)
        assert code == 12
        for needle in (SENTINEL, "SENT", "\\xff", "\\x00", "\x00", "�", "ZZ-"):
            assert needle not in out + err, (argv, needle)
        assert "6 stored" not in out + err
        assert "3 stored ticket rows cannot be read" in out


@pytest.mark.parametrize("name", ["invalid_json", "key_mismatch", "invalid_utf8_blob"])
def test_a_hidden_ticket_gives_the_same_output_as_a_visible_one(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    seen: dict[str, str] = {}
    for label, key, text in [
        ("visible", "ZZ-9", HIDDEN_CONFIG),
        ("hidden", "SECRET-9", HIDDEN_CONFIG),
        ("visible_norules", "ZZ-9", CONFIG),
        ("hidden_norules", "SECRET-9", CONFIG),
    ]:
        cfg = build(tmp_path / label, monkeypatch, JUNK[name], key=key, config_text=text)
        code, out, err = run(capsys, cfg, "validate", "--json")
        seen[label] = out.replace(key, "K-9") + err + str(code)
        _, text_out, _ = run(capsys, cfg, "validate")
        seen[label + "_text"] = text_out
    assert len({v for k, v in seen.items() if not k.endswith("_text")}) == 1
    assert len({v for k, v in seen.items() if k.endswith("_text")}) == 1
    assert '"count": 1' in seen["hidden"]


def test_validate_never_runs_the_sweep_and_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = build(tmp_path, monkeypatch, JUNK["invalid_json"], config_text=HIDDEN_CONFIG)
    # a damaged claim and pin (the sweep deletes them by rowid) and a lapsed claim
    sql("UPDATE claims SET key = CAST(x'ff' AS TEXT)")
    sql("UPDATE pins SET key = CAST(x'fe' AS TEXT)")
    before = (
        sql("SELECT count(*) FROM claims"),
        sql("SELECT count(*) FROM pins"),
        sql("SELECT count(*) FROM tickets"),
        sql("SELECT hex(ticket_json) FROM tickets WHERE key = 'ZZ-9'"),
        sql("PRAGMA data_version"),
    )

    def refuse(self: Store, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("validate opened a write transaction")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "write", refuse)
        code, body, _ = validate(cfg, capsys)
    assert code == 12
    check = tickets_check(body)
    assert check is not None and check["count"] == 1
    after = (
        sql("SELECT count(*) FROM claims"),
        sql("SELECT count(*) FROM pins"),
        sql("SELECT count(*) FROM tickets"),
        sql("SELECT hex(ticket_json) FROM tickets WHERE key = 'ZZ-9'"),
        sql("PRAGMA data_version"),
    )
    assert after == before
    assert sql("SELECT count(*) FROM claims") != [(0,)]


def test_validate_leaves_the_database_files_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    import hashlib

    from ticket_queue import statedir

    cfg = build(tmp_path, monkeypatch, JUNK["invalid_json"])
    validate(cfg, capsys)  # opens, migrates and checkpoints once: no pending WAL after this
    base = statedir.state_directory() / "state.db"
    files = [base, base.with_name("state.db-wal"), base.with_name("state.db-shm")]

    def snapshot() -> list[str | None]:
        return [hashlib.sha256(f.read_bytes()).hexdigest() if f.exists() else None for f in files]

    before = snapshot()
    code, _, _ = validate(cfg, capsys)
    assert code == 12
    assert snapshot() == before


def test_a_sqlite_error_during_the_scan_drops_the_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    import sqlite3

    from ticket_queue import cmd_validate

    cfg = build(tmp_path, monkeypatch, JUNK["invalid_json"])

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise sqlite3.DatabaseError("disk image is malformed")

    monkeypatch.setattr(cmd_validate.model, "load_all", broken)
    code, body, err = validate(cfg, capsys)
    assert code == 0 and tickets_check(body) is None
    assert "Traceback" not in err


# --- the read commands' --json warning ---------------------------------------------------------

JSON_COMMANDS: list[tuple[str, ...]] = [
    ("list",),
    ("list", "--all"),
    ("boards",),
    ("claims",),
    ("next",),
    ("next", "--claim", "--holder", "h1"),
    ("show", "AB-1"),
    ("why", "AB-1"),
]


def unreadable_warnings(body: dict[str, Any]) -> list[dict[str, Any]]:
    return [w for w in body["warnings"] if w["code"] == "unreadable_rows"]


@pytest.mark.parametrize("argv", JSON_COMMANDS)
def test_a_read_command_carries_the_count_as_a_warning(
    argv: tuple[str, ...],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = build(tmp_path, monkeypatch, JUNK["invalid_json"])
    inject("ZZ-2", JUNK["list"])
    live(fakebin, good("AB-1"), good("AB-3"))
    code, out, err = run(capsys, cfg, *argv, "--json")
    body = json.loads(out)
    assert code == 0
    assert unreadable_warnings(body) == [
        {
            "code": "unreadable_rows",
            "count": 2,
            "message": "2 stored ticket rows cannot be read and are ignored",
        }
    ]
    assert "ZZ-" not in out + err
    assert "note: 2 stored ticket rows cannot be read and are ignored" in err
    schema = argv[0] + ".json"
    validate_against(f"cli/{schema}", body)


@pytest.mark.parametrize("argv", JSON_COMMANDS)
def test_the_warning_is_absent_when_every_row_is_readable(
    argv: tuple[str, ...],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = build(tmp_path, monkeypatch, None)
    live(fakebin, good("AB-1"), good("AB-3"))
    code, out, err = run(capsys, cfg, *argv, "--json")
    assert code == 0 and unreadable_warnings(json.loads(out)) == []
    assert "note:" not in err


def test_quiet_prints_nothing_extra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = build(tmp_path, monkeypatch, JUNK["invalid_json"])
    code, out, err = run(capsys, cfg, "--quiet", "list", "--json")
    assert code == 0 and err == ""  # --quiet drops the note as it drops every note


def test_the_text_output_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clean = run(capsys, build(tmp_path / "a", monkeypatch, None), "list")
    dirty = run(capsys, build(tmp_path / "b", monkeypatch, JUNK["invalid_json"]), "list")
    assert dirty[1] == clean[1]
    assert dirty[2].startswith("note: 1 stored ticket row cannot be read and is ignored")


def test_the_count_follows_the_board_scope_of_the_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = build(tmp_path, monkeypatch, JUNK["invalid_json"])  # the junk row is a member of zeta
    _, out, err = run(capsys, cfg, "list", "--board", "mid", "--json")
    assert unreadable_warnings(json.loads(out)) == [] and "note:" not in err
    _, out, err = run(capsys, cfg, "list", "--board", "zeta", "--json")
    assert unreadable_warnings(json.loads(out))[0]["count"] == 1


def test_the_warning_is_the_same_for_a_hidden_and_a_visible_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = set()
    for label, key, text in [
        ("visible", "ZZ-9", HIDDEN_CONFIG),
        ("hidden", "SECRET-9", HIDDEN_CONFIG),
        ("visible_norules", "ZZ-9", CONFIG),
        ("hidden_norules", "SECRET-9", CONFIG),
    ]:
        cfg = build(tmp_path / label, monkeypatch, JUNK["invalid_json"], key=key, config_text=text)
        for argv in (("list",), ("boards",), ("next",), ("claims",), ("why", "AB-1")):
            _, out, err = run(capsys, cfg, *argv, "--json")
            seen.add((argv, json.dumps(unreadable_warnings(json.loads(out))), err))
    assert len(seen) == 5


def test_next_claim_with_nothing_claimable_still_has_one_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    cfg = build(tmp_path, monkeypatch, JUNK["invalid_json"])
    live(fakebin, good("AB-1"))
    codes = []
    for _ in range(3):  # the first claims AB-1; the later ones find nothing claimable (exit 22)
        code, out, _ = run(capsys, cfg, "next", "--claim", "--holder", "h1", "--json")
        codes.append(code)
        assert len(unreadable_warnings(json.loads(out))) == 1
    assert codes[0] == 0 and codes[-1] == 22


def test_rerank_carries_the_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.rerankhelpers import REVERSE, seed_three
    from tests.rerankhelpers import config as rerank_config

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    seed_three()
    inject("ZZ-9", JUNK["invalid_json"])
    cfg = rerank_config(tmp_path, REVERSE)
    code, out, _ = run(capsys, cfg, "rerank", "--dry-run", "--json")
    body = json.loads(out)
    assert code == 0 and unreadable_warnings(body)[0]["count"] == 1
    validate_against("cli/rerank.json", body)
