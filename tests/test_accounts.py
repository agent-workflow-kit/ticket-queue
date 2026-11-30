"""The whoami identity fetch and the account storage (issue #20)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ticket_queue import accounts, gateway
from ticket_queue.config_model import Ticketctl
from ticket_queue.exitcodes import TqError
from ticket_queue.store import Store

from .fakes import FakeBins

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store.open(tmp_path / "state", now=NOW)


def who(site: str = "main", **over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "site": site,
        "account_id": "acct-1",
        "display_name": "Ann",
        "source": "cache",
    }
    body.update(over)
    return body


def scripted(
    monkeypatch: pytest.MonkeyPatch,
    data: Any = None,
    *,
    code: int = 0,
    stdout: str | None = None,
    calls: list[list[str]] | None = None,
) -> None:
    def fake(args: Any, **kw: Any) -> gateway.ToolResult:
        if calls is not None:
            calls.append(list(args))
        text = stdout if stdout is not None else json.dumps(data)
        return gateway.ToolResult(
            "ticketctl", list(args), code, text, "", gateway.parse_json_object(text)
        )

    monkeypatch.setattr(gateway, "ticketctl", fake)


def fetch(site: str = "main", *, refresh: bool = False) -> accounts.WhoamiResult:
    return accounts.fetch_whoami(site, ticketctl=Ticketctl(), now=NOW, refresh=refresh)


# --- the call -------------------------------------------------------------------------------


def test_fetch_calls_whoami_with_the_site_and_no_refresh_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    scripted(monkeypatch, who(), calls=calls)
    res = fetch()
    assert calls == [["--site", "main", "whoami"]]
    assert res.failure is None and res.account is not None
    assert res.account == accounts.Account("main", "acct-1", "Ann", "2026-11-29T12:00:00Z")


def test_fetch_passes_refresh_with_a_full_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    scripted(monkeypatch, who(source="provider"), calls=calls)
    fetch(refresh=True)
    assert calls == [["--site", "main", "whoami", "--refresh"]]


def test_fetch_through_the_fake_ticketctl(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", account={"account_id": "acct-9", "display_name": "Zed"})
    res = fetch()
    assert res.account is not None and res.account.account_id == "acct-9"
    assert res.account.display_name == "Zed"


def test_a_null_display_name_is_stored_as_none(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted(monkeypatch, who(display_name=None))
    res = fetch()
    assert res.account is not None and res.account.display_name is None


# --- hostile output -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "account_id",
    [
        None,
        "",
        " acct-1",
        "acct-1 ",
        "acct-1\n",
        "acct 1",
        "acct/1",
        "a" * 129,
        "acct-é",
        "acct-1‮",
        "ACCT\x00",
        "%41",
        "*",
    ],
)
def test_a_bad_account_id_is_an_invalid_response_and_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, account_id: Any
) -> None:
    scripted(monkeypatch, who(account_id=account_id))
    res = fetch()
    assert res.account is None
    assert res.failure is not None and res.failure.kind == "invalid_response"
    assert res.failure.reason == "account_id"


def test_the_account_id_is_kept_exactly_and_case_sensitive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted(monkeypatch, who(account_id="AbC:12_x.y-z"))
    res = fetch()
    assert res.account is not None and res.account.account_id == "AbC:12_x.y-z"


def test_a_128_character_account_id_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted(monkeypatch, who(account_id="a" * 128))
    assert fetch().account is not None


@pytest.mark.parametrize("value", [5, True, ["Ann"], {"a": 1}])
def test_a_non_text_display_name_is_an_invalid_response(
    monkeypatch: pytest.MonkeyPatch, value: Any
) -> None:
    scripted(monkeypatch, who(display_name=value))
    res = fetch()
    assert res.account is None and res.failure is not None
    assert (res.failure.kind, res.failure.reason) == ("invalid_response", "display_name")


def test_a_display_name_is_sanitized_and_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted(monkeypatch, who(display_name="A\x1b[31mnn‮\x07\n" + "x" * 5000))
    res = fetch()
    assert res.account is not None
    name = res.account.display_name
    assert name is not None and len(name) <= accounts.DISPLAY_MAX
    assert "\x1b" not in name and "‮" not in name and "\n" not in name and "\x07" not in name
    assert name.startswith("A")


def test_a_blank_display_name_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted(monkeypatch, who(display_name=""))
    res = fetch()
    assert res.account is not None and res.account.display_name is None


def test_an_answer_for_another_site_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted(monkeypatch, who(site="other"))
    res = fetch("main")
    assert res.account is None and res.failure is not None
    assert (res.failure.kind, res.failure.reason) == ("invalid_response", "site")


@pytest.mark.parametrize("missing", ["site", "account_id", "display_name"])
def test_a_missing_required_key_is_an_invalid_response(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    body = who()
    del body[missing]
    scripted(monkeypatch, body)
    res = fetch()
    assert res.account is None and res.failure is not None
    assert res.failure.kind == "invalid_response"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not json",
        "[]",
        '{"site": "main", "account_id": "a", "account_id": "b", "display_name": null}',
        '{"site": "main", "account_id": NaN, "display_name": null}',
        json.dumps(who()) + "\ntrailing",
    ],
)
def test_malformed_output_is_an_invalid_response(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    scripted(monkeypatch, stdout=text)
    res = fetch()
    assert res.account is None and res.failure is not None
    assert (res.failure.kind, res.failure.reason) == ("invalid_response", "malformed")


def test_extra_keys_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted(monkeypatch, who(extra="x"))
    assert fetch().account is not None


# --- failures -------------------------------------------------------------------------------


def test_an_auth_failure_is_a_ticketctl_failure_with_the_lower_error(
    fakebin: FakeBins,
) -> None:
    fakebin.scenario(
        "ticketctl",
        responses=[
            {
                "match": ["whoami"],
                "exit": 12,
                "stdout": {
                    "error": {
                        "code": "auth_required",
                        "message": "\x1b[31mEVIL",
                        "reason": None,
                        "retryable": False,
                        "retry_after_s": None,
                        "outcome_unknown": False,
                        "site": "main",
                        "key": None,
                        "details": {"token_env": "JIRA_TOKEN"},
                    }
                },
            }
        ],
    )
    res = fetch()
    assert res.account is None and res.failure is not None
    f = res.failure
    assert (f.kind, f.code, f.reason) == ("ticketctl", "auth_required", None)
    assert f.lower_error == {
        "tool": "ticketctl",
        "exit": 12,
        "code": "auth_required",
        "reason": None,
    }
    assert "EVIL" not in f.message


def test_a_nonzero_exit_without_an_envelope_is_a_ticketctl_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripted(monkeypatch, stdout="boom", code=3)
    res = fetch()
    assert res.failure is not None and res.failure.kind == "ticketctl"
    assert res.failure.lower_error is not None and res.failure.lower_error["exit"] == 3


def test_exit_zero_with_an_error_envelope_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted(monkeypatch, {"error": {"code": "x", "reason": None}})
    res = fetch()
    assert res.account is None and res.failure is not None and res.failure.kind == "ticketctl"


HOSTILE = "a\x1b[31m\x07\u202e\nb"


def _no_control(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.isprintable())


@pytest.mark.parametrize("code", [12, 0])
def test_the_lower_error_carries_no_hostile_bytes(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    scripted(monkeypatch, {"error": {"code": HOSTILE, "reason": HOSTILE}}, code=code)
    res = fetch()
    assert res.failure is not None and res.failure.lower_error is not None
    lower = res.failure.lower_error
    assert lower["tool"] == "ticketctl" and lower["exit"] == code
    assert _no_control(lower["code"]) and _no_control(lower["reason"])
    assert lower["code"] is None and lower["reason"] is None


def test_a_valid_code_and_reason_reach_the_lower_error(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted(monkeypatch, {"error": {"code": "unavailable", "reason": "network"}}, code=12)
    res = fetch()
    assert res.failure is not None and res.failure.lower_error == {
        "tool": "ticketctl",
        "exit": 12,
        "code": "unavailable",
        "reason": "network",
    }


def test_a_timeout_is_a_gateway_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(*_a: Any, **_k: Any) -> Any:
        raise gateway.DeadlineExceeded("late", argv0="ticketctl", timeout=1.0)

    monkeypatch.setattr(gateway, "run", slow)
    res = fetch()
    assert res.account is None and res.failure is not None
    assert (res.failure.kind, res.failure.code, res.failure.reason) == (
        "gateway",
        "lower_failed",
        "deadline",
    )


def test_a_missing_ticketctl_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*_a: Any, **_k: Any) -> Any:
        raise gateway.ToolNotFound("missing", argv0="ticketctl")

    monkeypatch.setattr(gateway, "run", missing)
    with pytest.raises(TqError) as err:
        fetch()
    assert err.value.code == "tool_missing"


def test_the_call_uses_the_configured_config_and_pass_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake(args: Any, **kw: Any) -> gateway.ToolResult:
        seen.update(kw)
        return gateway.ToolResult("ticketctl", list(args), 0, "{}", "", {})

    monkeypatch.setattr(gateway, "ticketctl", fake)
    accounts.fetch_whoami("main", ticketctl=Ticketctl(config="/c.yaml", pass_env=["TOK"]), now=NOW)
    assert seen["config"] == "/c.yaml" and seen["pass_env"] == ["TOK"]
    assert seen["timeout"] == accounts.WHOAMI_TIMEOUT
    assert accounts.WHOAMI_TIMEOUT == 130.0  # above ticketctl's own 120 s command deadline


# --- storage --------------------------------------------------------------------------------


def acct(site: str = "main", account_id: str = "acct-1", name: str | None = "Ann") -> Any:
    return accounts.Account(site, account_id, name, "2026-11-29T12:00:00Z")


def test_an_empty_store_has_no_account(store: Store) -> None:
    with store.read() as conn:
        assert accounts.stored_account(conn, "main") is None
        assert accounts.account_id(conn, "main") is None
        assert accounts.account_ids(conn, ["main"]) == {}


def test_save_and_read_back(store: Store) -> None:
    with store.write() as tx:
        accounts.save_account(tx, acct())
    with store.read() as conn:
        assert accounts.stored_account(conn, "main") == acct()
        assert accounts.account_id(conn, "main") == "acct-1"


def test_a_site_change_stores_a_separate_account_per_site(store: Store) -> None:
    with store.write() as tx:
        accounts.save_account(tx, acct("a", "acct-a"))
        accounts.save_account(tx, acct("b", "acct-b"))
    with store.read() as conn:
        assert accounts.account_ids(conn, ["a", "b", "c"]) == {"a": "acct-a", "b": "acct-b"}
        assert accounts.account_id(conn, "a") == "acct-a"
        assert accounts.account_id(conn, "b") == "acct-b"
        assert accounts.account_id(conn, "c") is None


def test_a_new_account_replaces_the_old_one_of_that_site_only(store: Store) -> None:
    with store.write() as tx:
        accounts.save_account(tx, acct("a", "old"))
        accounts.save_account(tx, acct("b", "keep"))
        accounts.save_account(tx, acct("a", "new", None))
    with store.read() as conn:
        assert accounts.stored_account(conn, "a") == acct("a", "new", None)
        assert accounts.account_id(conn, "b") == "keep"
        rows = conn.execute("SELECT COUNT(*) FROM accounts WHERE site = 'a'").fetchone()[0]
        assert rows == 1


def test_save_refuses_an_invalid_account(store: Store) -> None:
    with store.write() as tx:
        with pytest.raises(ValueError):
            accounts.save_account(tx, acct(account_id="bad id"))
        with pytest.raises(ValueError):
            accounts.save_account(tx, acct(site="bad site"))


def test_two_rows_for_one_site_read_as_unknown(store: Store) -> None:
    """Never guess which of two stored ids is ``me`` (the table key allows two)."""
    with store.write() as tx:
        for ident in ("x", "y"):
            tx.conn.execute(
                "INSERT INTO accounts(site, account_id, display_name, fetched_at) "
                "VALUES ('main', ?, NULL, '2026-11-29T12:00:00Z')",
                (ident,),
            )
    with store.read() as conn:
        assert accounts.stored_account(conn, "main") is None
        assert accounts.account_id(conn, "main") is None


def test_a_stored_row_with_a_bad_id_reads_as_unknown(store: Store) -> None:
    with store.write() as tx:
        tx.conn.execute(
            "INSERT INTO accounts(site, account_id, display_name, fetched_at) "
            "VALUES ('main', 'bad id\n', NULL, '2026-11-29T12:00:00Z')"
        )
    with store.read() as conn:
        assert accounts.account_id(conn, "main") is None


def test_lookup_is_exact_not_pattern_matched(store: Store) -> None:
    with store.write() as tx:
        accounts.save_account(tx, acct("a_", "p"))
        accounts.save_account(tx, acct("ab", "q"))
    with store.read() as conn:
        assert accounts.account_id(conn, "a_") == "p"
        assert accounts.account_id(conn, "a") is None


def _raw_row(store: Store, display: Any, fetched: Any) -> None:
    with store.write() as tx:
        tx.conn.execute(
            "INSERT INTO accounts(site, account_id, display_name, fetched_at) "
            "VALUES ('main', 'acct-1', ?, ?)",
            (display, fetched),
        )


@pytest.mark.parametrize(
    ("display", "fetched"),
    [(b"blob", "2026-11-29T12:00:00Z"), ("Ann", b"blob")],  # TEXT affinity turns numbers to text
)
def test_a_stored_row_with_a_mistyped_column_reads_as_unknown(
    store: Store, display: Any, fetched: Any
) -> None:
    _raw_row(store, display, fetched)
    with store.read() as conn:
        assert accounts.stored_account(conn, "main") is None
        assert accounts.account_id(conn, "main") is None


def test_a_stored_row_with_a_null_display_name_is_read(store: Store) -> None:
    _raw_row(store, None, "2026-11-29T12:00:00Z")
    with store.read() as conn:
        assert accounts.account_id(conn, "main") == "acct-1"


# --- refresh_account (fetch + store + fallback) ----------------------------------------------


def test_a_good_whoami_is_stored(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    scripted(monkeypatch, who())
    res = accounts.refresh_account(store, "main", ticketctl=Ticketctl())
    assert res.fresh and res.failure is None and res.account_id == "acct-1"
    with store.read() as conn:
        assert accounts.account_id(conn, "main") == "acct-1"


def test_a_failing_whoami_keeps_the_stored_account(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.write() as tx:
        accounts.save_account(tx, acct())
    scripted(monkeypatch, stdout="", code=12)
    res = accounts.refresh_account(store, "main", ticketctl=Ticketctl())
    assert not res.fresh and res.failure is not None
    assert res.account_id == "acct-1" and not res.me_unknown
    with store.read() as conn:
        assert accounts.stored_account(conn, "main") == acct()


def test_a_failing_whoami_with_no_stored_account_is_me_unknown(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripted(monkeypatch, stdout="", code=12)
    res = accounts.refresh_account(store, "main", ticketctl=Ticketctl())
    assert res.me_unknown and res.account_id is None and res.failure is not None
    with store.read() as conn:
        assert accounts.stored_account(conn, "main") is None


def test_a_hostile_answer_does_not_replace_a_stored_account(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.write() as tx:
        accounts.save_account(tx, acct())
    scripted(monkeypatch, who(account_id="evil id"))
    res = accounts.refresh_account(store, "main", ticketctl=Ticketctl())
    assert res.account_id == "acct-1" and res.failure is not None
    with store.read() as conn:
        assert accounts.account_id(conn, "main") == "acct-1"


def test_dry_run_fetches_but_stores_nothing(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    scripted(monkeypatch, who())
    res = accounts.refresh_account(store, "main", ticketctl=Ticketctl(), persist=False)
    assert res.fresh and res.account_id == "acct-1"
    with store.read() as conn:
        assert accounts.stored_account(conn, "main") is None


def test_a_changed_account_is_replaced_and_stamped_when_the_call_returns(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.write() as tx:
        accounts.save_account(tx, acct(account_id="old"))
    scripted(monkeypatch, who(account_id="new"))
    res = accounts.refresh_account(store, "main", ticketctl=Ticketctl(), clock=lambda: LATER)
    with store.read() as conn:
        row = accounts.stored_account(conn, "main")
    assert row is not None and row.account_id == "new"
    assert row.fetched_at == "2026-11-29T13:00:00Z"  # LATER, not the command-start NOW
    assert res.account is not None and res.account.fetched_at == row.fetched_at


def test_a_run_that_fetched_earlier_does_not_overwrite_a_newer_account(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.write() as tx:
        accounts.save_account(tx, accounts.Account("main", "newer", None, "2026-11-29T14:00:00Z"))
    scripted(monkeypatch, who(account_id="older"))
    # 13:00, before the stored 14:00
    res = accounts.refresh_account(store, "main", ticketctl=Ticketctl(), clock=lambda: LATER)
    assert res.fresh and res.account_id == "older"
    with store.read() as conn:
        assert accounts.account_id(conn, "main") == "newer"
        assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 1


def test_a_malformed_stored_stamp_does_not_block_a_fresh_write(store: Store) -> None:
    with store.write() as tx:
        tx.conn.execute(
            "INSERT INTO accounts(site, account_id, display_name, fetched_at) "
            "VALUES ('main', 'old', NULL, 'zzz')"
        )
    with store.read() as conn:
        assert accounts.stored_account(conn, "main") is None
    with store.write() as tx:
        accounts.save_account(tx, acct(account_id="fresh"))
    with store.read() as conn:
        row = accounts.stored_account(conn, "main")
        assert row is not None and row.account_id == "fresh"
        assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 1


def test_a_far_future_well_formed_stamp_is_still_kept(store: Store) -> None:
    with store.write() as tx:
        accounts.save_account(tx, accounts.Account("main", "future", None, "2999-01-01T00:00:00Z"))
        accounts.save_account(tx, acct(account_id="now"))
    with store.read() as conn:
        assert accounts.account_id(conn, "main") == "future"


def test_save_account_keeps_one_row_when_it_skips_a_stale_write(store: Store) -> None:
    with store.write() as tx:
        for ident in ("x", "y"):  # two rows, the newer one dated 14:00
            tx.conn.execute(
                "INSERT INTO accounts(site, account_id, display_name, fetched_at) "
                "VALUES ('main', ?, NULL, '2026-11-29T14:00:00Z')",
                (ident,),
            )
        accounts.save_account(tx, acct(account_id="z"))  # fetched 12:00: older, skipped
    with store.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM accounts WHERE site='main'").fetchone()[0] == 1
        assert conn.execute("SELECT fetched_at FROM accounts").fetchone()[0] == (
            "2026-11-29T14:00:00Z"
        )


def test_a_missing_ticketctl_propagates_and_keeps_the_stored_account(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.write() as tx:
        accounts.save_account(tx, acct())

    def missing(*_a: Any, **_k: Any) -> Any:
        raise gateway.ToolNotFound("missing", argv0="ticketctl")

    monkeypatch.setattr(gateway, "run", missing)
    with pytest.raises(TqError):
        accounts.refresh_account(store, "main", ticketctl=Ticketctl())
    with store.read() as conn:
        assert accounts.account_id(conn, "main") == "acct-1"


def test_the_accounts_table_is_the_v1_table(store: Store) -> None:
    with store.read() as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(accounts)")]
    assert cols == ["site", "account_id", "display_name", "fetched_at"]
    assert sqlite3.sqlite_version  # no migration is needed: the module adds none


def test_the_schema_site_name_is_the_config_grammar() -> None:
    import re

    from .helpers import SCHEMAS

    pattern = json.loads((SCHEMAS / "defs.json").read_text(encoding="utf-8"))["$defs"]["site_name"][
        "pattern"
    ]
    assert re.fullmatch(pattern, "Other-2") and re.fullmatch(pattern, "0Site_x")
    assert re.fullmatch(pattern, "x" * 64) and not re.fullmatch(pattern, "x" * 65)
    assert not re.fullmatch(pattern, "-site") and not re.fullmatch(pattern, "bad site")
    assert pattern == "^" + accounts.SITE.pattern + "$"
