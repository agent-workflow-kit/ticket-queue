"""Refresh fetch phase: sources, paging, caps, completeness (issue #17)."""

from __future__ import annotations

import ast
import inspect
import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ticket_queue import fetch, gateway
from ticket_queue.config_model import BoardSource, Refresh, Ticketctl
from ticket_queue.exitcodes import TqError
from ticket_queue.gateway import ToolResult
from ticket_queue.hiddenrules import HiddenRules
from ticket_queue.store import Store, format_ts

from .fakes import FakeBins, ticket

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
SRC = BoardSource(projects=["APP"])


def clock() -> datetime:
    return NOW


def go(**kw: Any) -> fetch.FetchResult:
    kw.setdefault("board", "main")
    kw.setdefault("site", "main")
    kw.setdefault("source", SRC)
    kw.setdefault("hidden", HiddenRules())
    kw.setdefault("state", None)
    kw.setdefault("refresh", Refresh())
    kw.setdefault("ticketctl", Ticketctl())
    kw.setdefault("now", clock)
    return fetch.fetch_board(**kw)


# --- scripted gateway ---------------------------------------------------------------------------


def page(
    keys: Sequence[str] | None = None,
    *,
    next: str | None = None,
    truncated: bool | None = None,
    tickets: Any = None,
    **over: Any,
) -> ToolResult:
    items = tickets if tickets is not None else [ticket(k) for k in keys or ()]
    data = {"tickets": items, "truncated": (next is not None) if truncated is None else truncated}
    data["next"] = next
    data.update(over)
    return ToolResult("ticketctl", [], 0, "x" * 10, "", data)


def error(code: str, reason: str | None = None, exit_: int = 22, **extra: Any) -> ToolResult:
    err = {"code": code, "reason": reason, "message": "m", **extra}
    return ToolResult("ticketctl", [], exit_, "{}", "", {"error": err})


class Script:
    """Replaces ``gateway.ticketctl``: plays the queued results (or raises) and logs the calls."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *results: Any) -> None:
        self.results = list(results)
        self.calls: list[dict[str, Any]] = []
        monkeypatch.setattr(gateway, "ticketctl", self)

    def __call__(self, args: Sequence[str], **kw: Any) -> ToolResult:
        self.calls.append({"args": list(args), **kw})
        item = self.results.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item  # type: ignore[no-any-return]


C1, C2, C3 = "AAAA", "BBBB", "CCCC"


# --- source_hash --------------------------------------------------------------------------------


def test_source_hash_ignores_list_order_and_duplicates() -> None:
    a = BoardSource(projects=["B", "A"], labels=["x", "y"])
    b = BoardSource(projects=["A", "B"], labels=["y", "x"])
    assert fetch.source_hash("main", a, HiddenRules()) == fetch.source_hash(
        "main", b, HiddenRules()
    )


def test_source_hash_changes_with_site_source_and_hidden() -> None:
    base = fetch.source_hash("main", SRC, HiddenRules())
    assert re.fullmatch(r"[0-9a-f]{64}", base)
    assert fetch.source_hash("other", SRC, HiddenRules()) != base
    assert fetch.source_hash("main", BoardSource(projects=["APP", "WEB"]), HiddenRules()) != base
    assert fetch.source_hash("main", BoardSource(query="app"), HiddenRules()) != base
    assert fetch.source_hash("main", SRC, HiddenRules(projects=["SEC*"])) != base
    assert fetch.source_hash("main", SRC, HiddenRules(labels=["secret"])) != base


def test_source_hash_hidden_is_normalized() -> None:
    a = HiddenRules(projects=["SEC*", "sec*"], labels=["Secret"])
    b = HiddenRules(projects=["sec*"], labels=["secret"])
    assert fetch.source_hash("main", SRC, a) == fetch.source_hash("main", SRC, b)


def test_source_hash_does_not_confuse_fields() -> None:
    a = BoardSource(types=["x"])
    b = BoardSource(labels=["x"])
    assert fetch.source_hash("main", a, HiddenRules()) != fetch.source_hash(
        "main", b, HiddenRules()
    )


def test_changed_hidden_list_makes_every_board_full() -> None:
    boards = {
        "one": BoardSource(projects=["APP"]),
        "two": BoardSource(query="daily"),
    }
    old = HiddenRules(projects=["SEC*"])
    new = HiddenRules(projects=["SEC*", "HR*"])
    for name, src in boards.items():
        state = fetch.BoardState(
            fetch.source_hash("main", src, old), format_ts(NOW), format_ts(NOW)
        )
        before = fetch.choose_mode(
            state, fetch.source_hash("main", src, old), NOW, full_every="24h"
        )
        after = fetch.choose_mode(state, fetch.source_hash("main", src, new), NOW, full_every="24h")
        assert before.kind == "incremental", name
        assert (after.kind, after.reason, after.source_changed) == ("full", "source_changed", True)


# --- mode ---------------------------------------------------------------------------------------


def state_of(**over: Any) -> fetch.BoardState:
    base: dict[str, Any] = {
        "source_hash": "h",
        "watermark": format_ts(NOW - timedelta(minutes=10)),
        "last_full_at": format_ts(NOW - timedelta(hours=1)),
    }
    base.update(over)
    return fetch.BoardState(**base)


@pytest.mark.parametrize(
    ("state", "full", "kind", "reason"),
    [
        (None, False, "full", "first"),
        (state_of(), True, "full", "requested"),
        (state_of(source_hash="old"), False, "full", "source_changed"),
        (state_of(source_hash=None), False, "full", "first"),
        (state_of(last_full_at=None), False, "full", "first"),
        (state_of(watermark=None), False, "full", "first"),
        (state_of(last_full_at=format_ts(NOW - timedelta(hours=24))), False, "full", "full_every"),
        (state_of(last_full_at=format_ts(NOW - timedelta(hours=25))), False, "full", "full_every"),
        (state_of(last_full_at=format_ts(NOW + timedelta(seconds=1))), False, "full", "clock"),
        (state_of(last_full_at="garbage"), False, "full", "first"),
        (state_of(watermark="0001-01-01T00:00:00Z"), False, "full", "first"),
        (state_of(), False, "incremental", "incremental"),
        (state_of(last_full_at=format_ts(NOW - timedelta(hours=23))), False, "incremental", "incremental"),  # noqa: E501
    ],
)  # fmt: skip
def test_choose_mode(state: fetch.BoardState | None, full: bool, kind: str, reason: str) -> None:
    mode = fetch.choose_mode(state, "h", NOW, full=full, full_every="24h")
    assert (mode.kind, mode.reason) == (kind, reason)


def test_source_changed_is_reported_even_when_full_was_requested() -> None:
    mode = fetch.choose_mode(state_of(source_hash="old"), "h", NOW, full=True, full_every="24h")
    assert (mode.kind, mode.source_changed) == ("full", True)


def test_first_refresh_is_not_a_source_change() -> None:
    assert fetch.choose_mode(None, "h", NOW, full_every="24h").source_changed is False


# --- argv ---------------------------------------------------------------------------------------

FIELDS = (
    "key,title,type,status,assignee,reporter,priority,estimate,sprints,parent,epic,labels,"
    "due_date,created,updated,blocked,url,incomplete"
)


def test_structured_argv_is_exact() -> None:
    src = BoardSource(
        projects=["APP", "WEB"],
        types=["Bug", "Task"],
        labels=["a", "b"],
        assignee=["none", "me"],
        sprint=["open", "future"],
    )
    assert fetch.search_args("main", src) == [
        "--site", "main", "search",
        "--project=APP", "--project=WEB",
        "--type=Bug", "--type=Task",
        "--label=a", "--label=b",
        "--assignee=none", "--assignee=me",
        "--sprint=open", "--sprint=future",
        "--status-category", "new", "--status-category", "indeterminate",
        "--limit", "500", "--fields", FIELDS,
    ]  # fmt: skip


def test_named_query_argv_has_no_status_category() -> None:
    args = fetch.search_args("main", BoardSource(query="daily"))
    assert args == [
        "--site",
        "main",
        "search",
        "--query=daily",
        "--limit",
        "500",
        "--fields",
        FIELDS,
    ]


def test_incremental_and_cursor_arguments() -> None:
    since = datetime(2026, 11, 29, 11, 55, 0, tzinfo=UTC)
    args = fetch.search_args("main", SRC, since=since, cursor="AbC-_=")
    assert "--order-by" in args
    assert args[args.index("--order-by") + 1] == "updated:asc"
    assert "--updated-since=2026-11-29T11:55:00Z" in args
    assert args[-1] == "--cursor=AbC-_="


def test_fields_never_name_description_and_are_valid_names() -> None:
    names = fetch.FIELDS.split(",")
    assert "description" not in names
    assert "incomplete" in names and "reporter" in names
    defs = json.loads((Path(__file__).parent / "pinned/ticketctl/defs.json").read_text())
    assert set(names) - {"key"} <= set(defs["$defs"]["ticket"]["properties"])
    assert "description" not in fetch.search_args("main", SRC)[-1].split(",")


def test_hostile_values_are_single_argv_elements() -> None:
    nasty = "-x; rm -rf / $(id) `id` \"'"
    args = fetch.search_args("main", BoardSource(query=nasty))
    assert f"--query={nasty}" in args
    assert nasty not in args
    args = fetch.search_args("main", BoardSource(labels=["--cursor", "--json"]))
    assert "--label=--cursor" in args and "--label=--json" in args
    assert "--cursor" not in args and "--json" not in args


@pytest.mark.parametrize("bad", ["a\nb", "a\x00b", "a\x1bb", "a b", "a\udc80b", "\x7f"])
def test_control_characters_in_config_values_are_refused(
    bad: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = Script(monkeypatch)
    for src in (
        BoardSource.model_construct(query=bad),
        BoardSource.model_construct(labels=[bad]),
        BoardSource.model_construct(types=[bad]),
    ):
        res = go(source=src)
        assert res.outcome == "failed"
        assert res.failure is not None and res.failure.kind == "invalid_config"
    assert script.calls == []


# --- paging, completeness -----------------------------------------------------------------------


def test_complete_single_page(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(monkeypatch, page(["APP-1", "APP-2"]))
    res = go()
    assert res.outcome == "complete" and res.failure is None
    assert [t.key for t in res.tickets] == ["APP-1", "APP-2"]
    assert (res.pages, res.mode, res.mode_reason) == (1, "full", "first")
    assert res.started_at == NOW
    assert all(t.read_at == NOW for t in res.tickets)
    assert len(script.calls) == 1
    assert script.calls[0]["pass_env"] == [] and script.calls[0]["config"] is None
    assert script.calls[0]["timeout"] == gateway.DEFAULT_TIMEOUT


def test_config_and_pass_env_reach_the_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(monkeypatch, page(["APP-1"]))
    go(ticketctl=Ticketctl(config="/etc/tc.yaml", pass_env=["TC_TOKEN"]))
    assert script.calls[0]["config"] == "/etc/tc.yaml"
    assert script.calls[0]["pass_env"] == ["TC_TOKEN"]


def test_paging_follows_cursors_and_dedupes(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(
        monkeypatch,
        page(["APP-1", "APP-2"], next=C1),
        page(["APP-2", "APP-3"], next=C2),
        page(["APP-4"]),
    )
    res = go()
    assert res.outcome == "complete" and res.pages == 3
    assert [t.key for t in res.tickets] == ["APP-1", "APP-2", "APP-3", "APP-4"]
    assert res.duplicates == 1
    assert "--cursor" not in " ".join(script.calls[0]["args"])
    assert script.calls[1]["args"][-1] == f"--cursor={C1}"
    assert script.calls[2]["args"][-1] == f"--cursor={C2}"


def test_a_duplicate_keeps_the_latest_read(monkeypatch: pytest.MonkeyPatch) -> None:
    times = iter([NOW, NOW, NOW + timedelta(seconds=5)])
    Script(
        monkeypatch,
        page(tickets=[ticket("APP-1", title="old")], next=C1),
        page(tickets=[ticket("APP-1", title="new")]),
    )
    res = go(now=lambda: next(times))
    (only,) = res.tickets
    assert only.raw["title"] == "new" and only.read_at == NOW + timedelta(seconds=5)


def test_each_page_has_its_own_read_at(monkeypatch: pytest.MonkeyPatch) -> None:
    times = iter([NOW, NOW + timedelta(seconds=1), NOW + timedelta(seconds=2)])
    Script(monkeypatch, page(["APP-1"], next=C1), page(["APP-2"]))
    res = go(now=lambda: next(times))
    assert res.started_at == NOW
    assert [t.read_at for t in res.tickets] == [
        NOW + timedelta(seconds=1),
        NOW + timedelta(seconds=2),
    ]


def test_truncated_at_max_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(monkeypatch, page(["APP-1"], next=C1), page(["APP-2"], next=C2))
    res = go(refresh=Refresh(max_pages=2))
    assert res.outcome == "truncated" and res.pages == 2 and res.failure is None
    assert [t.key for t in res.tickets] == ["APP-1", "APP-2"]
    assert len(script.calls) == 2


def test_truncated_full_has_no_watermark(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, page(["APP-1"], next=C1))
    res = go(refresh=Refresh(max_pages=1))
    assert (res.mode, res.outcome) == ("full", "truncated")
    assert res.watermark is None and res.completes_full_rebuild is False


def test_complete_full_sets_watermark_to_the_first_call_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Script(monkeypatch, page(["APP-1"]))
    res = go()
    assert res.watermark == NOW and res.completes_full_rebuild is True


def test_truncated_incremental_watermark_is_the_largest_updated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Script(
        monkeypatch,
        page(
            tickets=[
                ticket("APP-1", updated="2026-11-29T10:00:00Z"),
                ticket("APP-2", updated="2026-11-29T11:00:00Z"),
                ticket("APP-3", updated="2026-11-29T10:30:00Z"),
                ticket("APP-4", updated="not a time"),
            ],
            next=C1,
        ),
    )
    res = go(
        state=state_of(source_hash=fetch.source_hash("main", SRC, HiddenRules())),
        refresh=Refresh(max_pages=1),
    )
    assert (res.mode, res.outcome) == ("incremental", "truncated")
    assert res.watermark == datetime(2026, 11, 29, 11, 0, 0, tzinfo=UTC)
    assert res.completes_full_rebuild is False


def test_truncated_incremental_watermark_never_exceeds_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Script(
        monkeypatch,
        page(tickets=[ticket("APP-1", updated=format_ts(NOW + timedelta(days=3)))], next=C1),
    )
    res = go(
        state=state_of(source_hash=fetch.source_hash("main", SRC, HiddenRules())),
        refresh=Refresh(max_pages=1),
    )
    assert (res.mode, res.outcome) == ("incremental", "truncated")
    assert res.watermark == NOW


def test_truncated_incremental_without_a_valid_updated_has_no_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Script(monkeypatch, page(tickets=[ticket("APP-1", updated=None)], next=C1))
    res = go(
        state=state_of(source_hash=fetch.source_hash("main", SRC, HiddenRules())),
        refresh=Refresh(max_pages=1),
    )
    assert res.outcome == "truncated" and res.watermark is None


def test_complete_incremental_watermark_and_since(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(monkeypatch, page(["APP-1"]))
    st = state_of(source_hash=fetch.source_hash("main", SRC, HiddenRules()))
    res = go(state=st)
    assert res.mode == "incremental" and res.watermark == NOW
    assert res.completes_full_rebuild is False
    args = script.calls[0]["args"]
    assert args[args.index("--order-by") + 1] == "updated:asc"
    assert "--updated-since=2026-11-29T11:45:00Z" in args  # watermark 11:50 minus 5m overlap
    assert res.since == "2026-11-29T11:45:00Z"


def test_a_full_fetch_passes_no_incremental_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(monkeypatch, page(["APP-1"]))
    go(state=state_of(source_hash=fetch.source_hash("main", SRC, HiddenRules())), full=True)
    joined = " ".join(script.calls[0]["args"])
    assert "--order-by" not in joined and "--updated-since" not in joined


def test_a_future_watermark_is_clamped_to_now(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(monkeypatch, page([]))
    st = state_of(
        source_hash=fetch.source_hash("main", SRC, HiddenRules()),
        watermark=format_ts(NOW + timedelta(days=30)),
    )
    go(state=st)
    assert "--updated-since=2026-11-29T11:55:00Z" in script.calls[0]["args"]


def test_since_is_never_before_the_minimum_watermark(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(monkeypatch, page([]))
    st = state_of(
        source_hash=fetch.source_hash("main", SRC, HiddenRules()),
        watermark="1970-01-01T00:00:00Z",
    )
    res = go(state=st)
    assert res.mode == "incremental" and res.since == "1970-01-01T00:00:00Z"
    assert "--updated-since=1970-01-01T00:00:00Z" in script.calls[0]["args"]


def test_the_overlap_comes_from_config(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(monkeypatch, page([]))
    st = state_of(source_hash=fetch.source_hash("main", SRC, HiddenRules()))
    go(state=st, refresh=Refresh(overlap="1h"))
    assert "--updated-since=2026-11-29T10:50:00Z" in script.calls[0]["args"]


def test_empty_pool_is_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, page([]))
    res = go()
    assert res.outcome == "complete" and res.tickets == ()


# --- failures -----------------------------------------------------------------------------------


def test_failed_mid_paging_keeps_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, page(["APP-1"], next=C1), error("unavailable", exit_=12))
    res = go()
    assert res.outcome == "failed" and res.tickets == () and res.watermark is None
    assert res.completes_full_rebuild is False
    f = res.failure
    assert f is not None and f.kind == "ticketctl"
    assert f.code == "unavailable" and f.lower_error is not None
    assert f.lower_error["exit"] == 12 and f.lower_error["tool"] == "ticketctl"


def test_failure_carries_reason_and_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, error("rate_limited", "quota", 12, retry_after_s=30))
    f = go().failure
    assert f is not None
    assert (f.code, f.reason, f.retry_after_s) == ("rate_limited", "quota", 30)


@pytest.mark.parametrize(
    ("retry", "want"),
    [
        (0, 0), (30, 30), (86400, 86400), (86401, 86400), (10**9, 86400), (10**30, 86400),
        (-1, None), (1.5, None), ("30", None), (True, None), (False, None),
        (float("inf"), None), (None, None),
    ],
)  # fmt: skip
def test_retry_after_is_clamped(
    retry: Any, want: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    Script(monkeypatch, error("rate_limited", None, 12, retry_after_s=retry))
    f = go().failure
    assert f is not None
    assert f.retry_after_s == want


@pytest.mark.parametrize("field", ["code", "reason"])
def test_untrusted_code_and_reason_are_bounded_and_printable(
    field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    hostile = "a\x1b[31m\nb" + "c" * 100
    kw = {"code": "x", "reason": "y", field: hostile}
    Script(monkeypatch, error(kw["code"], kw["reason"], 12))
    f = go().failure
    assert f is not None
    got = getattr(f, field)
    assert len(got) <= 64 and got.isprintable() and got.startswith("a[31mbccc")


def test_nonzero_exit_without_an_envelope_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, ToolResult("ticketctl", [], 1, "boom", "", None))
    f = go().failure
    assert f is not None and f.kind == "ticketctl" and f.code is None
    assert f.lower_error is not None and f.lower_error["exit"] == 1


def test_exit_zero_with_an_error_envelope_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, ToolResult("ticketctl", [], 0, "{}", "", {"error": {"code": "x"}}))
    assert go().outcome == "failed"


def test_unparseable_output_is_invalid_response(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, ToolResult("ticketctl", [], 0, "NaN", "", None))
    f = go().failure
    assert f is not None and f.kind == "invalid_response"


def test_gateway_failure_is_a_failed_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, TqError("lower_failed", "slow", reason="deadline"))
    f = go().failure
    assert f is not None and f.kind == "gateway" and f.reason == "deadline"
    assert f.tq_error is not None and f.tq_error.code == "lower_failed"


def test_output_too_large_is_a_failed_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, TqError("lower_failed", "big", reason="output_too_large"))
    f = go().failure
    assert f is not None and f.reason == "output_too_large"


def test_tool_missing_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, TqError("tool_missing", "no ticketctl"))
    with pytest.raises(TqError) as info:
        go()
    assert info.value.code == "tool_missing"


def test_cursor_expired_restarts_once(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(
        monkeypatch,
        page(["APP-1"], next=C1),
        error("invalid_request", "cursor_expired"),
        page(["APP-1", "APP-2"]),
    )
    res = go()
    assert res.outcome == "complete" and [t.key for t in res.tickets] == ["APP-1", "APP-2"]
    assert res.restarts == 1 and res.pages == 3
    assert not any(a.startswith("--cursor") for a in script.calls[2]["args"])


def test_cursor_code_in_the_code_field_also_restarts(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, page(["APP-1"], next=C1), error("cursor_invalid"), page(["APP-1"]))
    assert go().outcome == "complete"


def test_second_cursor_failure_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(
        monkeypatch,
        page(["APP-1"], next=C1),
        error("invalid_request", "cursor_expired"),
        page(["APP-1"], next=C2),
        error("invalid_request", "cursor_invalid"),
    )
    res = go()
    assert res.outcome == "failed" and res.failure is not None
    assert res.failure.reason == "cursor_invalid" and res.tickets == ()


def test_restart_counts_against_max_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(
        monkeypatch,
        page(["APP-1"], next=C1),
        error("invalid_request", "cursor_expired"),
        page(["APP-1"], next=C2),
    )
    res = go(refresh=Refresh(max_pages=3))
    assert len(script.calls) == 3 and res.outcome == "truncated"


def test_cursor_error_on_the_first_call_is_not_restarted(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(monkeypatch, error("invalid_request", "cursor_invalid"))
    assert go().outcome == "failed" and len(script.calls) == 1


# --- hostile output -----------------------------------------------------------------------------


def invalid(res: fetch.FetchResult) -> None:
    assert res.outcome == "failed" and res.tickets == ()
    assert res.failure is not None and res.failure.kind == "invalid_response"
    assert res.failure.tq_error is not None and res.failure.tq_error.code == "lower_failed"


def test_a_repeated_cursor_is_a_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    script = Script(
        monkeypatch, page(["APP-1"], next=C1), page(["APP-2"], next=C2), page(["APP-3"], next=C1)
    )
    res = go()
    invalid(res)
    assert res.failure is not None and res.failure.reason == "cursor_loop"
    assert len(script.calls) == 3


@pytest.mark.parametrize(
    "cursor",
    ["", "a b", "a\nb", "a\x00b", "é", "a=b", "a===", "x" * 4097, "a/b", "a+b", "a" * 3 + "٠"],
)
def test_a_malformed_cursor_is_refused_before_use(
    cursor: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = Script(monkeypatch, page(["APP-1"], next=cursor))
    invalid(go())
    assert len(script.calls) == 1


def test_a_cursor_that_is_not_a_string(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, page(["APP-1"], next=["x"]))  # type: ignore[arg-type]
    invalid(go())


def test_a_cursor_at_the_limit_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    long = "a" * 4096
    script = Script(monkeypatch, page(["APP-1"], next=long), page(["APP-2"]))
    assert go().outcome == "complete"
    assert script.calls[1]["args"][-1] == f"--cursor={long}"


def test_truncated_without_a_cursor_cannot_claim_completeness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Script(monkeypatch, page(["APP-1"], truncated=True))
    invalid(go())


def test_a_cursor_with_truncated_false_is_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, page(["APP-1"], next=C1, truncated=False), page(["APP-2"]))
    res = go()
    assert res.outcome == "complete" and len(res.tickets) == 2


def test_too_many_tickets_in_a_page(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, page([f"APP-{i}" for i in range(1, 502)]))
    invalid(go())


def test_a_page_of_exactly_500_is_fine(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, page([f"APP-{i}" for i in range(1, 501)]))
    assert len(go().tickets) == 500


@pytest.mark.parametrize(
    "bad",
    [
        None, "APP-1", 5, [],
        {},
        {"key": "APP-1"},
        {"key": "APP-1", "site": 3},
        {"key": "APP 1", "site": "main"},
        {"key": "APP-1\n", "site": "main"},
        {"key": "APP-\uff11", "site": "main"},
        {"key": "A" * 200 + "-1", "site": "main"},
        {"key": "APP-1", "site": "ma in"},
        {"key": ["APP-1"], "site": "main"},
    ],
)  # fmt: skip
def test_a_bad_ticket_fails_the_fetch(bad: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, page(["APP-1"], next=C1), page(tickets=[bad]))
    invalid(go())


def test_a_ticket_of_another_site_fails_the_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, page(tickets=[ticket("APP-1", site="other")]))
    res = go()
    invalid(res)
    assert res.failure is not None and res.failure.reason == "outside_set"


def test_a_ticket_outside_the_requested_projects_is_dropped_and_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Script(monkeypatch, page(["APP-1", "ZZZ-9", "app_2-3"]))
    res = go()
    assert res.outcome == "complete"
    assert [t.key for t in res.tickets] == ["APP-1"]
    assert res.outside_set == 2


def test_projects_are_not_checked_for_other_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, page(["ZZZ-9"]))
    assert len(go(source=BoardSource(labels=["x"])).tickets) == 1


@pytest.mark.parametrize(
    "extra",
    [{"tickets": "no"}, {"tickets": {}}, {"truncated": "yes"}, {"truncated": 1}],
)
def test_a_wrong_shaped_page(extra: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, page(["APP-1"], **extra))
    invalid(go())


def test_a_missing_field_in_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    for gone in ("tickets", "truncated", "next"):
        data = {"tickets": [], "truncated": False, "next": None}
        del data[gone]
        Script(monkeypatch, ToolResult("ticketctl", [], 0, "{}", "", data))
        invalid(go())


def _capped_page(stdout: str, *, more: bool) -> ToolResult:
    data = {"tickets": [], "truncated": more, "next": C1 if more else None}
    return ToolResult("ticketctl", [], 0, stdout, "", data)


def test_the_cumulative_output_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch, "MAX_TOTAL_BYTES", 25)
    Script(monkeypatch, _capped_page("x" * 20, more=True), _capped_page("x" * 20, more=False))
    res = go()
    assert res.outcome == "failed" and res.failure is not None
    assert (res.failure.kind, res.failure.reason) == ("gateway", "output_too_large")
    assert res.failure.tq_error is not None
    assert (res.failure.tq_error.code, res.failure.tq_error.reason) == (
        "lower_failed",
        "output_too_large",
    )


def test_the_cumulative_output_cap_counts_bytes_not_characters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fetch, "MAX_TOTAL_BYTES", 25)
    # 10 characters, 20 bytes per page: 20 characters in all would pass, 40 bytes must not
    Script(
        monkeypatch,
        _capped_page("\u00e9" * 10, more=True),
        _capped_page("\u00e9" * 10, more=False),
    )
    res = go()
    assert res.failure is not None and res.failure.reason == "output_too_large"


def test_undecodable_output_is_counted_without_crashing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch, "MAX_TOTAL_BYTES", 25)
    raw = "\udcff" * 10  # ten bytes the gateway decoded with surrogateescape
    Script(monkeypatch, _capped_page(raw, more=True), _capped_page(raw, more=False))
    assert go().outcome == "complete"


def test_output_below_the_cumulative_cap_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch, "MAX_TOTAL_BYTES", 40)
    Script(monkeypatch, _capped_page("x" * 20, more=True), _capped_page("x" * 20, more=False))
    assert go().outcome == "complete"


def test_the_deadline_stops_paging(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter([0.0, 0.0, 50.0, 200.0])
    script = Script(
        monkeypatch, page(["APP-1"], next=C1), page(["APP-2"], next=C2), page(["APP-3"])
    )
    res = go(monotonic=lambda: next(ticks), deadline_s=100.0)
    assert res.outcome == "failed" and res.failure is not None
    assert res.failure.reason == "deadline" and res.tickets == ()
    assert len(script.calls) == 2
    assert script.calls[1]["timeout"] == 50.0  # the remaining budget bounds the call


def test_the_call_timeout_is_bounded_by_the_gateway_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = Script(monkeypatch, page(["APP-1"]))
    go(deadline_s=10_000.0)
    assert script.calls[0]["timeout"] == gateway.DEFAULT_TIMEOUT


def test_nothing_from_a_ticket_reaches_argv_or_env(monkeypatch: pytest.MonkeyPatch) -> None:
    evil = "$(touch /x) `id` ; --cursor"
    script = Script(
        monkeypatch,
        page(tickets=[ticket("APP-1", title=evil, labels=[evil])], next=C1),
        page(["APP-2"]),
    )
    go()
    for call in script.calls:
        assert evil not in " ".join(call["args"])
        assert "env" not in call


def test_max_pages_below_one_is_a_programming_error(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch)
    with pytest.raises(ValueError):
        go(refresh=Refresh.model_construct(max_pages=0, overlap="5m", full_every="24h"))


# --- against the fake ticketctl -----------------------------------------------------------------


def fake_tickets(n: int, **over: Any) -> list[dict[str, Any]]:
    return [ticket(f"APP-{i}", **over) for i in range(1, n + 1)]


def test_fake_complete_single_page(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=fake_tickets(3))
    res = go()
    assert res.outcome == "complete"
    assert sorted(t.key for t in res.tickets) == ["APP-1", "APP-2", "APP-3"]
    (argv,) = fakebin.argvs("ticketctl")
    assert argv[:2] == ["--json", "--site"] or "--site" in argv
    assert "description" not in argv[argv.index("--fields") + 1].split(",")
    assert argv.count("--status-category") == 2


def test_fake_two_pages_then_truncated(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=fake_tickets(501))
    res = go()
    assert res.outcome == "complete" and res.pages == 2 and len(res.tickets) == 501
    res = go(refresh=Refresh(max_pages=1))
    assert res.outcome == "truncated" and res.pages == 1 and len(res.tickets) == 500


def test_fake_that_rejects_description_is_not_given_it(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=fake_tickets(1), reject_fields=["description"])
    assert go().outcome == "complete"


def test_fake_named_query_uses_one_argv_token(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "ticketctl",
        responses=[
            {
                "match": ["--query=daily"],
                "schema": "ticketctl/cli/search.json",
                "stdout": {"tickets": [ticket("APP-9")], "truncated": False, "next": None},
            }
        ],
    )
    res = go(source=BoardSource(query="daily"))
    assert [t.key for t in res.tickets] == ["APP-9"]


def test_fake_incremental_orders_and_filters(fakebin: FakeBins) -> None:
    old = ticket("APP-1", updated="2026-11-01T00:00:00Z")
    new = ticket("APP-2", updated="2026-11-29T11:58:00Z")
    fakebin.scenario("ticketctl", tickets=[new, old])
    st = state_of(source_hash=fetch.source_hash("main", SRC, HiddenRules()))
    res = go(state=st)
    assert res.mode == "incremental"
    assert [t.key for t in res.tickets] == ["APP-2"]


def _sprinted() -> list[dict[str, Any]]:
    def sp(state: str) -> list[dict[str, Any]]:
        return [{"id": 7, "name": "S7", "state": state, "start": None, "end": None}]

    return [
        ticket("APP-1", sprints=sp("active")),
        ticket("APP-2", sprints=sp("future")),
        ticket("APP-3", sprints=[]),
    ]


@pytest.mark.parametrize(
    ("sprint", "want"),
    [
        (["open"], ["APP-1"]),
        (["future"], ["APP-2"]),
        (["open", "future"], ["APP-1", "APP-2"]),
    ],
)
def test_fake_sprint_selectors_through_fetch(
    sprint: list[str], want: list[str], fakebin: FakeBins
) -> None:
    fakebin.scenario("ticketctl", tickets=_sprinted())
    res = go(source=BoardSource.model_construct(projects=["APP"], sprint=sprint))
    assert res.outcome == "complete"
    assert sorted(t.key for t in res.tickets) == want
    assert all(f"--sprint={w}" in fakebin.argvs("ticketctl")[0] for w in sprint)


@pytest.mark.parametrize("word", ["next", "s7", "S7", "7x", "", "1" * 19])
def test_fake_refuses_a_sprint_selector_the_real_one_refuses(word: str, fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=_sprinted())
    res = go(source=BoardSource.model_construct(projects=["APP"], sprint=[word]))
    assert res.outcome == "failed" and res.failure is not None
    assert (res.failure.kind, res.failure.code, res.failure.reason) == (
        "ticketctl",
        "usage",
        "invalid_argument",
    )


def test_fake_updated_since_is_floored_to_the_minute(fakebin: FakeBins) -> None:
    inside = ticket("APP-1", updated="2026-11-29T11:50:10Z")  # before 11:50:45, after 11:50:00
    outside = ticket("APP-2", updated="2026-11-29T11:49:59Z")
    fakebin.scenario("ticketctl", tickets=[inside, outside])
    st = state_of(
        source_hash=fetch.source_hash("main", SRC, HiddenRules()),
        watermark="2026-11-29T11:55:45Z",
    )
    res = go(state=st, refresh=Refresh(overlap="5m"))  # since 11:50:45
    assert res.since == "2026-11-29T11:50:45Z"
    assert [t.key for t in res.tickets] == ["APP-1"]


def test_fake_named_query_through_fetch(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "ticketctl",
        tickets=[
            ticket("APP-1", labels=["backend"]),
            ticket("APP-2", labels=["web"]),
            ticket("ZZZ-3", labels=["backend"], status={"name": "Done", "category": "done"}),
        ],
        queries={"daily": {"match": {"label": ["backend"]}}},
    )
    res = go(source=BoardSource(query="daily"))
    assert res.outcome == "complete"
    assert sorted(t.key for t in res.tickets) == ["APP-1", "ZZZ-3"]  # no status-category flags
    (argv,) = fakebin.argvs("ticketctl")
    assert "--query=daily" in argv and "--status-category" not in argv


def test_fake_unknown_named_query_fails_the_fetch(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=fake_tickets(1), queries={"daily": {"match": {}}})
    res = go(source=BoardSource(query="nope"))
    assert res.failure is not None
    assert (res.failure.kind, res.failure.code, res.failure.reason) == (
        "ticketctl",
        "invalid_request",
        "invalid_value",
    )


def test_fake_named_query_pages_and_cursors_survive(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "ticketctl", tickets=fake_tickets(501), queries={"all": {"match": {"project": ["APP"]}}}
    )
    res = go(source=BoardSource(query="all"))
    assert res.outcome == "complete" and res.pages == 2 and len(res.tickets) == 501


def test_fake_page_cap_gives_short_pages(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=fake_tickets(250), page_cap=100)
    res = go()
    assert res.outcome == "complete" and res.pages == 3 and len(res.tickets) == 250
    assert len({t.key for t in res.tickets}) == 250


def test_fake_page_cap_counts_against_max_pages(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=fake_tickets(250), page_cap=100)
    res = go(refresh=Refresh(max_pages=2))
    assert res.outcome == "truncated" and res.pages == 2 and len(res.tickets) == 200


def test_fake_expired_cursor_restarts_once_then_fails(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=fake_tickets(150), page_cap=100, expire_cursors=True)
    res = go()
    assert res.outcome == "failed" and res.restarts == 1 and res.pages == 4
    assert res.failure is not None
    assert (res.failure.code, res.failure.reason) == ("invalid_request", "cursor_expired")
    assert res.failure.lower_error is not None and res.failure.lower_error["exit"] == 22
    assert res.failure.retry_after_s is None
    argvs = fakebin.argvs("ticketctl")
    assert [any(a.startswith("--cursor=") for a in v) for v in argvs] == [False, True, False, True]


def test_fake_expired_cursors_do_not_touch_a_single_page(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=fake_tickets(5), page_cap=100, expire_cursors=True)
    res = go()
    assert res.outcome == "complete" and res.restarts == 0 and len(res.tickets) == 5


def test_fake_cursor_env_and_cwd_are_clean(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=fake_tickets(501))
    go()
    for row in fakebin.invocations("ticketctl"):
        assert set(row["env"]) <= {
            "PATH",
            "HOME",
            "LC_ALL",
            "XDG_CONFIG_HOME",
            "XDG_STATE_HOME",
            "XDG_RUNTIME_DIR",
        }


def test_a_hostile_stdout_is_not_a_crash(fakebin: FakeBins) -> None:
    deep = "[" * 100_000 + "]" * 100_000
    fakebin.scenario("ticketctl", responses=[{"match": ["search"], "stdout": deep}])
    res = go()
    assert res.outcome == "failed" and res.failure is not None
    assert res.failure.kind in {"invalid_response", "ticketctl"}


# --- board state --------------------------------------------------------------------------------


def test_load_board_state(tmp_path: Path) -> None:
    with Store.open(tmp_path / "s", now=NOW) as s:
        with s.read() as conn:
            assert fetch.load_board_state(conn, "main") is None
        with s.write() as tx:
            tx.conn.execute(
                "INSERT INTO boards (name, source_hash, last_full_at, watermark) VALUES (?,?,?,?)",
                ("main", "h", "2026-11-29T01:00:00Z", "2026-11-29T11:00:00Z"),
            )
        with s.read() as conn:
            got = fetch.load_board_state(conn, "main")
    assert got == fetch.BoardState("h", "2026-11-29T11:00:00Z", "2026-11-29T01:00:00Z")


# The unchanged-state criterion of a failed fetch is the commit phase's (#18): ``fetch_board`` has
# no store parameter, which this section checks structurally.


def import_targets(source: str) -> set[str]:
    """Every dotted name an import statement binds or names; the relative level is dropped."""
    found: set[str] = set()
    for n in ast.walk(ast.parse(source)):
        if isinstance(n, ast.Import):
            found |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            module = n.module or ""
            found.add(module)
            found |= {f"{module}.{a.name}" if module else a.name for a in n.names}
    return found - {""}


def forbidden_imports(source: str) -> list[str]:
    """Imports of a store, a process module or anything but the ``gateway`` module itself."""
    bad = []
    for target in import_targets(source):
        parts = target.split(".")
        if parts[-1] in {"store", "ticketstore", "subprocess", "run"} or "gateway" in parts[:-1]:
            bad.append(target)
    return sorted(bad)


@pytest.mark.parametrize(
    "source",
    [
        "from . import store",
        "from . import ticketstore as ts",
        "from .store import Store",
        "from .ticketstore import write_ticket",
        "from ticket_queue.store import Store",
        "import subprocess",
        "from subprocess import run",
        "from .gateway import run",
        "from . import run",
        "from ticket_queue.gateway import ticketctl",
    ],
)
def test_the_structure_check_can_fail(source: str) -> None:
    assert forbidden_imports(source)


def test_the_structure_check_accepts_the_gateway_module() -> None:
    assert (
        forbidden_imports("from . import gateway, grammars\nfrom .exitcodes import TqError") == []
    )


def test_fetch_module_has_no_store_or_process_access() -> None:
    source = Path(fetch.__file__).read_text(encoding="utf-8")
    assert forbidden_imports(source) == []
    params = inspect.signature(fetch.fetch_board).parameters
    assert not {"store", "conn", "tx", "connection"} & set(params)


def test_json_roundtrip_of_failure_is_plain() -> None:
    f = fetch.FetchFailure(kind="ticketctl", code="x", reason=None, message="m")
    assert json.dumps(f.to_json())
