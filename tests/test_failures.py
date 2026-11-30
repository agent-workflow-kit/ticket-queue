"""The per-error failure table: board status, error code and retry (issue #19).

Every row of the table in docs/interface.md (refresh) is played through the fake ticketctl: the
real gateway, ``fetch_board``, ``failures.classify`` and ``failures.record_failure``.
"""
# ruff: noqa: E501

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ticket_queue import failures, refresh
from ticket_queue.config_model import BoardSource, Refresh, Ticketctl
from ticket_queue.fetch import FetchFailure, FetchResult, fetch_board
from ticket_queue.hiddenrules import HiddenRules
from ticket_queue.store import Store, format_ts

from .fakes import FakeBins, ticket

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
SRC = BoardSource(projects=["APP"])


def err(
    code: str,
    reason: str | None = None,
    *,
    retry: int | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": "m",
            "reason": reason,
            "retryable": retry is not None,
            "retry_after_s": retry,
            "outcome_unknown": False,
            "site": "main",
            "key": None,
            "details": details,
        }
    }


def canned(exit_: int, stdout: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return {"match": ["search"], "exit": exit_, "stdout": stdout, **kw}


def fetch_with(fakebin: FakeBins, **scenario: Any) -> FetchResult:
    fakebin.scenario("ticketctl", **scenario)
    return fetch_board(
        board="main",
        site="main",
        source=SRC,
        hidden=HiddenRules(),
        state=None,
        refresh=Refresh(),
        ticketctl=Ticketctl(),
        now=lambda: NOW,
    )


def fail(store: Store, result: FetchResult) -> failures.Transition:
    assert result.failure is not None
    with store.write() as tx:
        return failures.record_failure(tx, result.board, failures.classify(result.failure))


def row(store: Store) -> dict[str, Any]:
    with store.read() as conn:
        found = refresh.stored_state(conn, "main")
    assert found is not None
    return found


@pytest.fixture
def st(tmp_path: Path) -> Any:
    with Store.open(tmp_path / "state", now=NOW) as s:
        yield s


ROWS: list[tuple[str, int, dict[str, Any], str, str, str | None]] = [
    # id, exit, stdout, status, error.code, error.reason
    ("rate_limited", 12, err("rate_limited", retry=30), "refresh_failed", "lower_failed", None),
    ("cursor_expired_twice", 22, err("invalid_request", "cursor_expired"), "refresh_failed", "lower_failed", None),
    ("cursor_invalid_first_call", 22, err("invalid_request", "cursor_invalid"), "refresh_failed", "lower_failed", None),
    ("invalid_query", 22, err("invalid_request", "invalid_query"), "disabled", "invalid_argument", "invalid_config"),
    ("invalid_value", 22, err("invalid_request", "invalid_value"), "disabled", "invalid_argument", "invalid_config"),
    ("unknown_site", 22, err("invalid_request", "unknown_site"), "disabled", "invalid_argument", "invalid_config"),
    ("unknown_field", 22, err("invalid_request", "unknown_field"), "disabled", "invalid_argument", "invalid_config"),
    ("invalid_config", 2, err("invalid_config", "config_invalid"), "disabled", "invalid_argument", "invalid_config"),
    ("ambiguous_site", 22, err("ambiguous_site"), "disabled", "invalid_argument", "invalid_config"),
    ("auth_required", 12, err("auth_required", details={"token_env": "JIRA_TOKEN"}), "refresh_failed", "lower_failed", None),
    ("bad_credentials", 12, err("bad_credentials", details={"token_env": "JIRA_TOKEN"}), "refresh_failed", "lower_failed", None),
    ("forbidden", 12, err("forbidden"), "refresh_failed", "lower_failed", None),
    ("unavailable", 12, err("unavailable"), "refresh_failed", "lower_failed", None),
    ("timeout", 12, err("timeout"), "refresh_failed", "lower_failed", None),
    ("provider_changed", 12, err("provider_changed"), "refresh_failed", "lower_failed", None),
    ("partial", 12, err("partial"), "refresh_failed", "lower_failed", None),
    ("internal", 1, err("internal"), "refresh_failed", "lower_failed", None),
    ("rejected", 12, err("rejected"), "refresh_failed", "lower_failed", None),
]  # fmt: skip


@pytest.mark.parametrize(
    ("exit_", "stdout", "status", "code", "reason"),
    [pytest.param(*r[1:], id=r[0]) for r in ROWS],
)
def test_every_row_of_the_table_has_its_status_and_error_code(
    fakebin: FakeBins,
    st: Store,
    exit_: int,
    stdout: dict[str, Any],
    status: str,
    code: str,
    reason: str | None,
) -> None:
    result = fetch_with(fakebin, responses=[canned(exit_, stdout)])
    assert result.outcome == "failed"
    transition = fail(st, result)
    stored = row(st)
    body = json.loads(stored["error_json"])
    assert (stored["status"], body["code"], body["reason"]) == (status, code, reason)
    assert transition.status == status
    lower = body["details"]["lower_error"]
    assert lower["tool"] == "ticketctl" and lower["exit"] == exit_
    assert lower["code"] == stdout["error"]["code"]
    assert lower["reason"] == stdout["error"]["reason"]


def test_cursor_error_restarts_once_then_fails(fakebin: FakeBins, st: Store) -> None:
    result = fetch_with(
        fakebin,
        tickets=[ticket(f"APP-{n}") for n in range(1, 8)],
        page_cap=3,
        expire_cursors=True,
    )
    assert result.outcome == "failed" and result.restarts == 1
    assert result.pages == 4  # page 1, expired page 2, restart page 1, expired page 2 again
    fail(st, result)
    stored = row(st)
    assert stored["status"] == "refresh_failed"
    body = json.loads(stored["error_json"])
    assert body["code"] == "lower_failed"
    assert body["details"]["lower_error"]["reason"] == "cursor_expired"


def test_rate_limited_records_retry_after_as_a_not_before_time(
    fakebin: FakeBins, st: Store
) -> None:
    fail(st, fetch_with(fakebin, responses=[canned(12, err("rate_limited", retry=90))]))
    assert row(st)["retry_after"] == format_ts(NOW + timedelta(seconds=90))
    assert failures.retry_remaining(row(st), NOW) == 90
    assert failures.retry_remaining(row(st), NOW + timedelta(seconds=89, milliseconds=500)) == 1
    assert failures.retry_remaining(row(st), NOW + timedelta(seconds=90)) is None


def test_rate_limited_without_retry_after_holds_nothing(fakebin: FakeBins, st: Store) -> None:
    fail(st, fetch_with(fakebin, responses=[canned(12, err("rate_limited"))]))
    assert row(st)["status"] == "refresh_failed" and row(st)["retry_after"] is None
    assert failures.retry_remaining(row(st), NOW) is None


def test_another_failure_clears_a_pending_retry_after(fakebin: FakeBins, st: Store) -> None:
    fail(st, fetch_with(fakebin, responses=[canned(12, err("rate_limited", retry=900))]))
    fail(st, fetch_with(fakebin, responses=[canned(12, err("forbidden"))]))
    assert row(st)["retry_after"] is None


def test_retry_after_is_clamped_to_a_day(fakebin: FakeBins, st: Store) -> None:
    fail(st, fetch_with(fakebin, responses=[canned(12, err("rate_limited", retry=10**9))]))
    assert row(st)["retry_after"] == format_ts(NOW + timedelta(days=1))


@pytest.mark.parametrize(
    "stored",
    [
        None,
        "",
        "garbage",
        "2026-11-29 12:00:00",
        "2026-13-45T99:00:00Z",
        5,
        "2026-11-29T12:00:00+00:00",
    ],
)
def test_an_unreadable_retry_after_holds_nothing(stored: Any) -> None:
    assert (
        failures.retry_remaining({"status": "refresh_failed", "retry_after": stored}, NOW) is None
    )


def test_a_retry_after_more_than_a_day_ahead_holds_nothing(st: Store) -> None:
    # a stored retry_after is at most a day ahead of its write, so more means the clock stepped
    # back: the board is called again instead of being held for a clamped day
    day = format_ts(NOW + timedelta(days=1))
    assert failures.retry_remaining({"status": "refresh_failed", "retry_after": day}, NOW) == 86400
    over = format_ts(NOW + timedelta(days=1, seconds=1))
    assert failures.retry_remaining({"status": "refresh_failed", "retry_after": over}, NOW) is None
    far = format_ts(NOW + timedelta(days=400))
    assert failures.retry_remaining({"status": "refresh_failed", "retry_after": far}, NOW) is None


def test_the_rate_limited_message_promises_a_hold_only_with_a_retry_after() -> None:
    held = failures.classify(
        FetchFailure("ticketctl", code="rate_limited", message="m", retry_after_s=30)
    )
    assert "until retry_after" in held.message
    plain = failures.classify(FetchFailure("ticketctl", code="rate_limited", message="m"))
    assert plain.retry_after_s is None
    assert plain.message == "ticketctl is rate limited"
    bad = failures.classify(
        FetchFailure("ticketctl", code="rate_limited", message="m", retry_after_s=-5)
    )
    assert bad.message == "ticketctl is rate limited"


def test_a_failure_never_leaves_truncated_set(fakebin: FakeBins, st: Store) -> None:
    with st.write() as tx:
        tx.conn.execute(
            "INSERT INTO boards (name, status, truncated) VALUES ('main', 'truncated', 1)"
        )
    fail(st, fetch_with(fakebin, responses=[canned(12, err("forbidden"))]))
    assert (row(st)["status"], row(st)["truncated"]) == ("refresh_failed", 0)


def test_retry_after_only_holds_a_refresh_failed_board() -> None:
    held = format_ts(NOW + timedelta(seconds=60))
    assert failures.retry_remaining({"status": "ok", "retry_after": held}, NOW) is None
    assert failures.retry_remaining({"status": "disabled", "retry_after": held}, NOW) is None
    assert failures.retry_remaining(None, NOW) is None


# --- messages and untrusted text ------------------------------------------------------------


def test_an_auth_failure_names_the_token_env(fakebin: FakeBins, st: Store) -> None:
    fail(
        st,
        fetch_with(
            fakebin,
            responses=[canned(12, err("auth_required", details={"token_env": "JIRA_TOKEN"}))],
        ),
    )
    body = json.loads(row(st)["error_json"])
    assert "JIRA_TOKEN" in body["message"]
    assert body["details"]["token_env"] == "JIRA_TOKEN"


@pytest.mark.parametrize(
    "token_env",
    ["bad name", "a" * 129, "$(rm -rf)", "\x1b[31mX", "", "9LEAD", 7, None, ["X"], "X\nY"],
)
def test_a_hostile_token_env_is_never_shown(token_env: Any) -> None:
    f = FetchFailure(
        "ticketctl",
        code="auth_required",
        message="m",
        lower_error={"tool": "ticketctl", "exit": 12, "code": "auth_required", "reason": None},
        token_env=token_env if isinstance(token_env, str) else None,
    )
    out = failures.classify(f)
    assert out.status == "refresh_failed" and out.token_env is None
    body = out.error_body()
    assert "token_env" not in body.get("details", {})
    assert "\x1b" not in body["message"] and "rm -rf" not in body["message"]


def test_the_fetch_reads_token_env_only_when_it_is_a_name(fakebin: FakeBins) -> None:
    good = fetch_with(
        fakebin, responses=[canned(12, err("auth_required", details={"token_env": "JIRA_TOKEN"}))]
    )
    assert good.failure is not None and good.failure.token_env == "JIRA_TOKEN"
    bad = fetch_with(
        fakebin,
        responses=[
            canned(12, err("auth_required", details={"token_env": "not a name"}), unchecked=True)
        ],
    )
    assert bad.failure is not None and bad.failure.token_env is None
    no_details = fetch_with(fakebin, responses=[canned(12, err("auth_required"))])
    assert no_details.failure is not None and no_details.failure.token_env is None


def test_an_auth_failure_without_a_token_env_still_maps() -> None:
    f = FetchFailure("ticketctl", code="bad_credentials", message="m", lower_error=None)
    out = failures.classify(f)
    assert (out.status, out.code) == ("refresh_failed", "lower_failed")
    assert "token_env" not in out.error_body().get("details", {})


def test_error_message_never_echoes_ticketctl_text() -> None:
    f = FetchFailure(
        "ticketctl",
        code="forbidden\x1b[2J",
        reason="evil\nreason",
        message="\x1b[31mEVIL",
        lower_error={"tool": "ticketctl", "exit": 12, "code": "forbidden", "reason": None},
    )
    body = failures.classify(f).error_body()
    assert "EVIL" not in json.dumps(body) and "\x1b" not in json.dumps(body)


# --- other kinds of failure -----------------------------------------------------------------


def test_an_invalid_config_value_disables_the_board() -> None:
    out = failures.classify(FetchFailure("invalid_config", message="a source value is empty"))
    assert (out.status, out.code, out.reason) == ("disabled", "invalid_argument", "invalid_config")
    assert out.lower_error is None


def test_a_source_with_a_control_character_is_disabled_through_the_fetch(
    fakebin: FakeBins, st: Store
) -> None:
    fakebin.scenario("ticketctl")
    result = fetch_board(
        board="main", site="main", source=BoardSource(projects=["APP"], labels=["a\x00b"]),
        hidden=HiddenRules(), state=None, refresh=Refresh(), ticketctl=Ticketctl(), now=lambda: NOW,
    )  # fmt: skip
    assert fakebin.invocations("ticketctl") == []
    fail(st, result)
    assert row(st)["status"] == "disabled"


@pytest.mark.parametrize("reason", ["deadline", "output_too_large"])
def test_gateway_failures_are_lower_failed_with_their_reason(reason: str) -> None:
    f = FetchFailure("gateway", code="lower_failed", reason=reason, message="m")
    out = failures.classify(f)
    assert (out.status, out.code, out.reason) == ("refresh_failed", "lower_failed", reason)


def test_an_invalid_response_is_refresh_failed() -> None:
    f = FetchFailure("invalid_response", reason="bad_page", message="m")
    out = failures.classify(f)
    assert (out.status, out.code, out.reason) == ("refresh_failed", "lower_failed", None)


def test_an_unknown_kind_is_refresh_failed() -> None:
    out = failures.classify(FetchFailure("something_new", message="m"))
    assert (out.status, out.code) == ("refresh_failed", "lower_failed")


@pytest.mark.parametrize("retry", [-1, 10**12, True, "30", 3.5, None])
def test_a_hostile_retry_after_is_clamped_or_dropped(retry: Any) -> None:
    f = FetchFailure("ticketctl", code="rate_limited", message="m", retry_after_s=retry)
    out = failures.classify(f)
    assert out.retry_after_s is None or 0 <= out.retry_after_s <= 86400


# --- state: status_since, previous_status ---------------------------------------------------


def test_status_since_and_previous_status(fakebin: FakeBins, tmp_path: Path) -> None:
    result = fetch_with(fakebin, responses=[canned(12, err("forbidden"))])
    first = NOW
    later = NOW + timedelta(hours=1)
    with Store.open(tmp_path / "s", now=first) as s:
        t1 = fail(s, result)
        assert (t1.previous_status, t1.status, t1.status_since) == (
            None,
            "refresh_failed",
            format_ts(first),
        )
        assert t1.changed
    with Store.open(tmp_path / "s", now=later) as s:
        t2 = fail(s, result)
        assert (t2.previous_status, t2.status) == ("refresh_failed", "refresh_failed")
        assert t2.status_since == format_ts(first)  # unchanged status keeps its start
        assert not t2.changed
        assert row(s)["status_since"] == format_ts(first)
    disabled = fetch_with(fakebin, responses=[canned(22, err("ambiguous_site"))])
    with Store.open(tmp_path / "s", now=later + timedelta(hours=1)) as s:
        t3 = fail(s, disabled)
        assert (t3.previous_status, t3.status, t3.changed) == ("refresh_failed", "disabled", True)
        assert t3.status_since == format_ts(later + timedelta(hours=1))


def test_a_failure_keeps_the_boards_data_and_marks(fakebin: FakeBins, tmp_path: Path) -> None:
    from .test_refresh_commit import commit, fr, tickets  # the commit phase's own helpers

    with Store.open(tmp_path / "s", now=NOW) as s:
        commit(s, fr(tickets("APP-1", "APP-2")))
        before = row(s)
        with s.read() as conn:
            rows_before = conn.execute(
                "SELECT key, ticket_json FROM tickets ORDER BY key"
            ).fetchall()
    later = NOW + timedelta(minutes=5)
    with Store.open(tmp_path / "s", now=later) as s:
        fail(s, fetch_with(fakebin, responses=[canned(12, err("unavailable"))]))
        after = row(s)
        with s.read() as conn:
            rows_after = conn.execute(
                "SELECT key, ticket_json FROM tickets ORDER BY key"
            ).fetchall()
            members = conn.execute("SELECT count(*) FROM board_members").fetchone()[0]
    assert rows_before == rows_after and members == 2
    for column in ("watermark", "last_full_at", "last_refresh_at", "source_hash"):
        assert after[column] == before[column]
    assert (before["status"], after["status"]) == ("ok", "refresh_failed")


def test_a_disabled_board_recovers_on_the_next_successful_refresh(
    fakebin: FakeBins, tmp_path: Path
) -> None:
    from .test_refresh_commit import commit, fr, tickets

    with Store.open(tmp_path / "s", now=NOW) as s:
        fail(s, fetch_with(fakebin, responses=[canned(22, err("ambiguous_site"))]))
        assert row(s)["status"] == "disabled" and row(s)["error_json"] is not None
    later = NOW + timedelta(hours=2)
    with Store.open(tmp_path / "s", now=later) as s:
        res = commit(s, fr(tickets("APP-1")))
        assert res.previous_status == "disabled" and res.status == "ok"
        assert res.status_since == format_ts(later)
        stored = row(s)
    assert (stored["status"], stored["error_json"], stored["retry_after"]) == ("ok", None, None)
    assert stored["status_since"] == format_ts(later)


def test_a_truncated_commit_reports_its_previous_status(tmp_path: Path) -> None:
    from .test_refresh_commit import commit, fr, tickets

    with Store.open(tmp_path / "s", now=NOW) as s:
        first = commit(s, fr(tickets("APP-1")))
        assert first.previous_status is None and first.status_since == format_ts(NOW)
        second = commit(s, fr(tickets("APP-1"), outcome="truncated", mode="incremental"))
        assert (second.previous_status, second.status) == ("ok", "truncated")


# --- exit codes -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "affects"),
    [
        ("ok", False),
        ("excluded", False),
        ("refresh_failed", True),
        ("truncated", True),
        ("disabled", True),
        ("something_else", False),
        (None, False),
    ],
)
def test_which_statuses_change_the_refresh_exit_code(status: str | None, affects: bool) -> None:
    assert failures.affects_exit(status) is affects


def test_an_excluded_board_never_changes_the_exit_code() -> None:
    assert failures.refresh_exit({"a": "ok", "b": "excluded"}) == 0
    assert failures.refresh_exit({"a": "ok", "b": "excluded", "c": "disabled"}) == 12
    assert failures.refresh_exit({"a": "excluded"}) == 0
    assert failures.refresh_exit({}) == 0
