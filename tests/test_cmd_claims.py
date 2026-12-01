"""``claims`` (issue #29): live claims with their ticket state, read-only."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.cmdhelpers import run_json
from tests.golden import assert_golden
from tests.helpers import validate_against
from tests.manualhelpers import config_file, dump, fails, ok, run
from tests.readhelpers import add_claim, mark_refreshed, seed_ok, set_account, sql
from ticket_queue import statedir

EVIL = "x\x1b[31m\u202e\x00y"
SAFE = "x<U+001B>[31m<U+202E><U+0000>y"
DONE = {"name": "Done", "category": "done"}


def claims(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str) -> dict[str, Any]:
    return ok(capsys, cfg, "claims", *argv, schema="claims")


def keys(body: dict[str, Any]) -> list[str]:
    return [c["key"] for c in body["claims"]]


def set_claimed_at(key: str, at: str) -> None:
    sql("UPDATE claims SET claimed_at = ? WHERE key = ?", at, key)


def test_a_missing_store_lists_nothing_and_is_not_created(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = claims(capsys, config_file(tmp_path))
    assert body["claims"] == [] and body["count"] == 0
    assert body["stale"] is True and body["complete"] is True
    assert [b["board"] for b in body["boards"]] == ["zeta", "mid"]
    assert not (statedir.state_directory() / "state.db").exists()


def test_an_entry_has_the_documented_members_and_a_ref(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title="Fix it")
    add_claim("AB-1", labels=["run=7"])
    body = claims(capsys, config_file(tmp_path))
    (c,) = body["claims"]
    assert c["ref"] == f"{c['site']}:{c['key']}" == "main:AB-1"
    assert c["board"] == "zeta" and c["holder"] == "agent-1" and c["labels"] == ["run=7"]
    assert c["ticket_state"] == "ok" and c["requested_keys"] == []
    assert c["ticket"] == {
        "title": "Fix it",
        "status": {"name": "To Do", "category": "new"},
        "url": "https://example.invalid/browse/AB-1",
    }
    assert 0 < c["expires_in_s"] <= 7200 and c["ttl_s"] == 7200
    assert "consecutive_failures" not in c
    assert body["count"] == 1


def test_ref_is_set_on_every_entry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for k in ("AB-1", "AB-2", "AB-3"):
        seed_ok(k)
        add_claim(k)
    body = claims(capsys, config_file(tmp_path))
    assert body["count"] == 3
    assert all(c["ref"] == f"{c['site']}:{c['key']}" for c in body["claims"])


def test_claims_come_in_claimed_at_order_then_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for k in ("AB-1", "AB-2", "AB-3", "AB-4"):
        seed_ok(k)
        add_claim(k)
    set_claimed_at("AB-1", "2026-11-03T00:00:00Z")
    set_claimed_at("AB-2", "2026-11-01T00:00:00Z")
    set_claimed_at("AB-3", "2026-11-02T00:00:00Z")
    set_claimed_at("AB-4", "2026-11-01T00:00:00Z")
    assert keys(claims(capsys, config_file(tmp_path))) == ["AB-2", "AB-4", "AB-3", "AB-1"]


def test_a_lapsed_claim_is_invisible_and_nothing_is_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")
    add_claim("AB-1", ttl=timedelta(seconds=-5))
    add_claim("AB-2")
    before = dump()
    body = claims(capsys, config_file(tmp_path))
    assert keys(body) == ["AB-2"] and body["count"] == 1
    assert dump() == before


def test_every_claim_state(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    set_account("me-1")
    seed_ok("AB-1", status=DONE)
    seed_ok("AB-2", assignee={"account_id": "other", "display_name": "O"})
    seed_ok("AB-3")
    seed_ok("AB-4")
    seed_ok("AB-5")
    for k in ("AB-1", "AB-2", "AB-3", "AB-5"):
        add_claim(k)
    add_claim("AB-4", claimed_key="AB-0")
    sql("UPDATE tickets SET gone_at = '2026-01-01T00:00:00Z' WHERE key = 'AB-3'")
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'AB-0', 'AB-4')")
    body = claims(capsys, config_file(tmp_path))
    states = {c["key"]: c["ticket_state"] for c in body["claims"]}
    assert states == {
        "AB-1": "done",
        "AB-2": "reassigned",
        "AB-3": "gone",
        "AB-4": "moved",
        "AB-5": "ok",
    }
    moved = next(c for c in body["claims"] if c["key"] == "AB-4")
    assert moved["requested_keys"] == ["AB-0"]


def test_gone_beats_done_and_reassigned_is_not_reported_without_an_account(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", status=DONE, assignee={"account_id": "other", "display_name": "O"})
    seed_ok("AB-2", assignee={"account_id": "other", "display_name": "O"})
    add_claim("AB-1")
    add_claim("AB-2")
    sql("UPDATE tickets SET gone_at = '2026-01-01T00:00:00Z' WHERE key = 'AB-1'")
    states = {c["key"]: c["ticket_state"] for c in claims(capsys, config_file(tmp_path))["claims"]}
    assert states == {"AB-1": "gone", "AB-2": "ok"}


def test_a_renewal_under_the_canonical_key_ends_moved(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-4")
    add_claim("AB-4", claimed_key="AB-4")
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'AB-0', 'AB-4')")
    (c,) = claims(capsys, config_file(tmp_path))["claims"]
    assert c["ticket_state"] == "ok"


def test_a_claim_without_a_ticket_row_is_gone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_claim("AB-9")
    (c,) = claims(capsys, config_file(tmp_path))["claims"]
    assert c["ticket_state"] == "gone" and c["board"] is None
    assert c["ticket"] == {"title": None, "status": None, "url": None}
    assert c["ref"] == "main:AB-9"


def test_a_claim_on_a_ticket_in_no_pool_has_no_board(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", board=None)
    add_claim("AB-1")
    (c,) = claims(capsys, config_file(tmp_path))["claims"]
    assert c["board"] is None and c["ticket_state"] == "ok"


def test_an_unreadable_labels_column_does_not_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1")
    sql("UPDATE claims SET labels_json = 'not json' WHERE key = 'AB-1'")
    (c,) = claims(capsys, config_file(tmp_path))["claims"]
    assert c["labels"] == []


def test_a_holderless_claim_has_a_null_holder(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder=None)
    (c,) = claims(capsys, config_file(tmp_path))["claims"]
    assert c["holder"] is None


# --- hidden --------------------------------------------------------------------------------------


def hide_config(tmp_path: Path) -> Path:
    text = (
        "ticketctl:\n  default_site: main\nboards:\n  zeta:\n    source: {query: mine}\n"
        "hidden:\n  labels: [secret]\n"
    )
    return config_file(tmp_path, text)


def test_a_hidden_ticket_is_printed_by_its_keys_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title="TOP SECRET", labels=["secret"])
    seed_ok("AB-2")
    add_claim("AB-1", labels=["a=b"])
    add_claim("AB-2")
    set_claimed_at("AB-1", "2026-11-01T00:00:00Z")
    set_claimed_at("AB-2", "2026-11-02T00:00:00Z")
    body = claims(capsys, hide_config(tmp_path))
    assert body["count"] == 2 and keys(body) == ["AB-1", "AB-2"]
    assert body["claims"][0] == {
        "site": "main",
        "key": "AB-1",
        "requested_keys": [],
        "hidden": True,
    }
    code, out, _ = run(capsys, hide_config(tmp_path), "claims")
    assert code == 0 and "TOP SECRET" not in out and "main:AB-1 hidden" in out


def test_a_hidden_tombstone_claim_never_leaks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title="TOP SECRET")
    add_claim("AB-1")
    sql("UPDATE tickets SET hidden_at = '2026-01-01T00:00:00Z' WHERE key = 'AB-1'")
    body = claims(capsys, config_file(tmp_path))
    assert body["claims"] == [{"site": "main", "key": "AB-1", "requested_keys": [], "hidden": True}]


def test_hidden_entries_are_not_attributed_to_a_board(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", labels=["secret"])
    add_claim("AB-1")
    assert claims(capsys, hide_config(tmp_path), "--board", "zeta")["claims"] == []


def test_hidden_entries_follow_the_holder_and_label_filters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", labels=["secret"])
    add_claim("AB-1", holder="h1", labels=["a=b"])
    cfg = hide_config(tmp_path)
    assert keys(claims(capsys, cfg, "--holder", "h1")) == ["AB-1"]
    assert claims(capsys, cfg, "--holder", "h2")["claims"] == []
    assert claims(capsys, cfg, "--label", "a=c")["claims"] == []


def project_hide_config(tmp_path: Path) -> Path:
    text = (
        "ticketctl:\n  default_site: main\nboards:\n  zeta:\n    source: {query: mine}\n"
        "hidden:\n  projects: [HID]\n"
    )
    return config_file(tmp_path, text)


def test_a_rowless_claim_of_a_hidden_project_is_printed_hidden(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_claim("HID-1", labels=["a=b"])
    cfg = project_hide_config(tmp_path)
    body = claims(capsys, cfg)
    assert body["claims"] == [
        {"site": "main", "key": "HID-1", "requested_keys": [], "hidden": True}
    ]
    assert claims(capsys, cfg, "--board", "zeta")["claims"] == []
    assert claims(capsys, cfg, "--holder", "other")["claims"] == []


def test_a_rowless_claim_of_a_visible_project_stays_gone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_claim("AB-1")
    body = claims(capsys, project_hide_config(tmp_path))
    assert [c["ticket_state"] for c in body["claims"]] == ["gone"]


# --- filters -------------------------------------------------------------------------------------


def test_filters(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2", board="mid")
    seed_ok("AB-3", site="other", board=None)
    add_claim("AB-1", holder="h1", labels=["a=1", "b=2"])
    add_claim("AB-2", holder="h2", labels=["a=1"])
    add_claim("AB-3", site="other", holder="h1", labels=["a=1"])
    cfg = config_file(tmp_path)
    assert keys(claims(capsys, cfg, "--holder", "h1")) == ["AB-1", "AB-3"]
    assert keys(claims(capsys, cfg, "--label", "a=1", "--label", "b=2")) == ["AB-1"]
    assert keys(claims(capsys, cfg, "--label", "a=1", "--label", "c=3")) == []
    assert keys(claims(capsys, cfg, "--board", "mid")) == ["AB-2"]
    assert keys(claims(capsys, cfg, "--site", "other")) == ["AB-3"]
    assert keys(claims(capsys, cfg, "--site", "main", "--holder", "h2")) == ["AB-2"]
    assert claims(capsys, cfg, "--holder", "nobody")["count"] == 0


def test_an_unknown_or_excluded_board_is_not_found(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    fails(capsys, cfg, "claims", "--board", "nope", code=10, error="not_found")
    fails(capsys, cfg, "claims", "--board", "alpha", code=10, error="not_found")


def test_board_output_follows_the_selection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mark_refreshed("zeta")
    body = claims(capsys, config_file(tmp_path), "--board", "zeta")
    assert [b["board"] for b in body["boards"]] == ["zeta"]
    assert body["stale"] is False and body["refreshed_at"]["zeta"] is not None


# --- hostile text, scale, consistency ------------------------------------------------------------


def test_hostile_text_is_sanitized_in_json_and_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title=EVIL)
    add_claim("AB-1", labels=[f"k={EVIL}"], holder=EVIL)  # raw rows: no schema check
    cfg = config_file(tmp_path)
    code, body = run_json(capsys, cfg, "claims")
    assert code == 0
    (c,) = body["claims"]
    assert c["ticket"]["title"] == SAFE and c["holder"] == SAFE and c["labels"] == [f"k={SAFE}"]
    code, out, _ = run(capsys, cfg, "claims")
    assert code == 0 and not any(ch in out for ch in "\x1b\x00\u202e")
    assert SAFE in out and len(out.splitlines()) == 1


def test_a_large_claim_set_is_complete_and_ordered(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for n in range(1, 301):
        seed_ok(f"AB-{n}")
        add_claim(f"AB-{n}")
        set_claimed_at(f"AB-{n}", f"2026-11-01T00:{(n // 60):02d}:{(n % 60):02d}Z")
    body = claims(capsys, config_file(tmp_path))
    assert body["count"] == 300 and len(body["claims"]) == 300
    assert keys(body) == [f"AB-{n}" for n in range(1, 301)]


def test_one_read_snapshot_serves_the_whole_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A claim or release committing while ``claims`` runs changes nothing already read."""
    from ticket_queue import readview

    seed_ok("AB-1")
    seed_ok("AB-2")
    add_claim("AB-1")
    real = readview.load

    def load_then_commit(*args: Any, **kwargs: Any) -> Any:
        view = real(*args, **kwargs)
        add_claim("AB-2")
        sql("DELETE FROM claims WHERE key = 'AB-1'")
        return view

    monkeypatch.setattr(readview, "load", load_then_commit)
    body = claims(capsys, config_file(tmp_path))
    assert keys(body) == ["AB-1"] and body["claims"][0]["ticket_state"] == "ok"


def test_it_agrees_with_list_claimed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    set_account("me-1")
    seed_ok("AB-1", status=DONE)
    seed_ok("AB-2")
    add_claim("AB-1")
    add_claim("AB-2")
    cfg = config_file(tmp_path)
    listed = ok(capsys, cfg, "list", "--claimed", schema="list")
    mine = claims(capsys, cfg)
    assert {t["key"]: t["claim"]["ticket_state"] for t in listed["tickets"]} == {
        c["key"]: c["ticket_state"] for c in mine["claims"]
    }


def test_text_output_and_empty(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = config_file(tmp_path)
    code, out, _ = run(capsys, cfg, "claims")
    assert (code, out) == (0, "no claims\n")
    seed_ok("AB-1", title="Fix it")
    add_claim("AB-1")
    code, out, _ = run(capsys, cfg, "claims")
    assert code == 0 and out.startswith("main:AB-1 agent-1 ok ") and out.endswith("Fix it\n")


def test_quiet_prints_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, config_file(tmp_path), "claims", "--quiet")
    assert (code, out) == (0, "")


def test_goldens(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from ticket_queue import cmd_claims

    frozen = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return frozen

    monkeypatch.setattr(cmd_claims, "datetime", Clock)
    set_account("me-1")
    seed_ok("AB-1", title="Fix it")
    seed_ok("AB-2", status=DONE, labels=["secret"])
    for k, h in (("AB-1", "agent-1"), ("AB-2", "agent-2")):
        add_claim(k, holder=h, labels=["run=7"])
    sql("UPDATE claims SET claimed_at='2026-11-01T10:00:00Z', renewed_at='2026-11-01T10:30:00Z'")
    sql("UPDATE claims SET expires_at='2026-11-01T14:00:00Z', ttl_s = 14400")
    sql(
        "INSERT INTO boards(name, last_refresh_at, last_full_at, status) "
        "VALUES ('zeta', '2026-11-01T11:59:00Z', '2026-11-01T11:59:00Z', 'ok')"
    )
    cfg = hide_config(tmp_path)
    code, out, _ = run(capsys, cfg, "claims", "--json")
    assert code == 0
    validate_against("cli/claims.json", json.loads(out))
    assert_golden("claims.json", out)
    code, out, _ = run(capsys, cfg, "claims")
    assert_golden("claims.txt", out)
