"""Review fixes of ``list`` and ``show`` (issue #23): R3 to R10."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.cmdhelpers import run_json
from tests.manualhelpers import CONFIG, config_file, fails, ok, run
from tests.readhelpers import add_claim, add_pin, seed_ok, sql
from ticket_queue import gateway, ticketstore
from ticket_queue.store import Store

EVIL = "x\x1b[31m‮\x00y"
SAFE = "x<U+001B>[31m<U+202E><U+0000>y"
BAD_CHARS = "\x1b\x00‮"


def lst(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str) -> dict[str, Any]:
    return ok(capsys, cfg, "list", *argv, schema="list")


def show(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str) -> dict[str, Any]:
    return ok(capsys, cfg, "show", *argv, schema="show")


def _stub(key: str, *, board: str | None = "zeta", site: str = "main") -> None:
    at = datetime.now(UTC) - timedelta(hours=1)
    with Store.open() as store, store.write() as tx:
        stub = {"key": key, "site": site, "incomplete": ["ticket"]}
        ticketstore.write_ticket(tx, stub, read_at=at, board=board, stub=True)


# R3: neither command calls ticketctl


def test_list_and_show_never_call_the_gateway(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real_run, real_ticketctl = gateway.run, gateway.ticketctl

    def count_run(*a: Any, **k: Any) -> Any:
        calls.append("run")
        return real_run(*a, **k)

    def count_ticketctl(*a: Any, **k: Any) -> Any:
        calls.append("ticketctl")
        return real_ticketctl(*a, **k)

    monkeypatch.setattr(gateway, "run", count_run)
    monkeypatch.setattr(gateway, "ticketctl", count_ticketctl)
    seed_ok("AB-1")
    cfg = config_file(tmp_path)
    lst(capsys, cfg, "--all")
    show(capsys, cfg, "AB-1")
    assert calls == []


# R4: hostile text in claim holder, labels, assignee and the query echo


def test_hostile_claim_assignee_and_query_text_is_sanitized(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", assignee={"account_id": "a1", "display_name": EVIL})
    add_claim("AB-1", holder=EVIL, labels=[f"k={EVIL}"])
    cfg = config_file(tmp_path)
    # stored labels are shaped by the claim writer (#25); here they are raw, so no schema check
    code, body = run_json(capsys, cfg, "list", "--claimed", "--query", "title != 'q'")
    assert code == 0
    claim = body["tickets"][0]["claim"]
    assert claim["holder"] == SAFE and claim["labels"] == [f"k={SAFE}"]
    assert not any(ch in (body["query"] or "") for ch in BAD_CHARS)
    code, full = run_json(capsys, cfg, "show", "AB-1")
    assert code == 0
    shown = full["ticket"]
    assert shown["claim"]["holder"] == SAFE
    assert shown["assignee"]["display_name"] == SAFE
    for argv in (("list", "--claimed"), ("show", "AB-1")):
        code, out, _ = run(capsys, cfg, *argv)
        assert code == 0 and not any(ch in out for ch in BAD_CHARS)
    _, out, _ = run(capsys, cfg, "show", "AB-1")
    assert f"assignee: {SAFE}" in out and f"claimed: {SAFE}" in out


# R5: the query echo is the effective text


def _with_browse(query: str) -> str:
    return CONFIG + f'browse:\n  query: "{query}"\n'


def test_the_query_echo_joins_default_and_user_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title="keep")
    cfg = config_file(tmp_path, _with_browse("title = 'keep'"))
    body = lst(capsys, cfg, "--default-query", "--query", "key = 'AB-1' ORDER BY key")
    assert body["query"] == "(title = 'keep') AND (key = 'AB-1') ORDER BY key"
    assert lst(capsys, cfg, "--default-query")["query"] == "title = 'keep'"
    assert lst(capsys, cfg)["query"] is None


def test_the_query_echo_drops_trailing_whitespace(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    qf = tmp_path / "q.txt"
    qf.write_text("key = 'AB-1'\n\n", encoding="utf-8")
    body = lst(capsys, config_file(tmp_path), "--query-file", str(qf))
    assert body["query"] == "key = 'AB-1'"


# R7: degraded stub rows


def test_a_stub_row_validates_and_prints_without_trailing_space(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    _stub("AB-2")
    cfg = config_file(tmp_path)
    row = next(t for t in lst(capsys, cfg, "--all")["tickets"] if t["key"] == "AB-2")
    assert row["degraded"] is True and row["ref"] == "main:AB-2"
    assert row["title"] is None and row["url"] is None
    full = show(capsys, cfg, "AB-2")["ticket"]
    assert full["degraded"] is True and full["status"] is None
    for argv in (("list", "--all"), ("show", "AB-2")):
        code, out, _ = run(capsys, cfg, *argv)
        assert code == 0
        assert not any(line != line.rstrip() for line in out.splitlines()), out
    _, out, _ = run(capsys, cfg, "list", "--all")
    assert re.search(r"main:AB-2 .* -$", out, re.M)


# R8: pin rank among live pins


def test_pin_position_is_the_rank_among_live_pins(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for k in ("AB-3", "AB-4"):
        seed_ok(k)
    add_pin("AB-3", 1, expires=timedelta(seconds=-5))
    add_pin("AB-4", 2)
    cfg = config_file(tmp_path)
    t = lst(capsys, cfg)["tickets"][0]
    assert t["key"] == "AB-4" and t["pinned"]["pin_position"] == 1
    assert show(capsys, cfg, "AB-4")["ticket"]["pinned"]["pin_position"] == 1


# R9: ambiguous keys never leak hidden candidates


def _two_sites(hidden_main: bool, hidden_other: bool) -> None:
    seed_ok("AB-1", labels=["secret"] if hidden_main else [])
    seed_ok("AB-1", site="other", board=None, labels=["secret"] if hidden_other else [])


HIDE = CONFIG + "hidden:\n  labels: [secret]\n"


def test_an_ambiguous_key_leaves_out_hidden_candidates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _two_sites(hidden_main=False, hidden_other=True)
    cfg = config_file(tmp_path, HIDE)
    assert show(capsys, cfg, "AB-1")["ticket"]["site"] == "main"


def test_an_ambiguous_key_with_every_candidate_hidden_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _two_sites(hidden_main=True, hidden_other=True)
    body = fails(
        capsys, config_file(tmp_path, HIDE), "show", "AB-1", code=20, error="refused",
        reason="hidden",
    )  # fmt: skip
    assert "other" not in str(body["error"])


# R10: a ticket in no pool takes freshness from the boards of its site


def test_a_ticket_in_no_pool_ignores_failed_boards_of_other_sites(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", board=None)
    cfg = config_file(tmp_path, CONFIG.replace("enabled: false\n    site: other", "site: other"))
    sql(
        "INSERT INTO boards(name, last_refresh_at, last_full_at, status) "
        "VALUES ('alpha', NULL, NULL, 'refresh_failed')"
    )
    body = show(capsys, cfg, "AB-1")
    assert set(body["refreshed_at"]) == {"zeta", "mid"}
    assert body["complete"] is True
