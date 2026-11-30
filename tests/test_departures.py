"""Departure re-reads: the set, the batches, the per-key mapping and the commit (issue #19)."""
# ruff: noqa: E501

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ticket_queue import departures, gateway
from ticket_queue.config_model import Board, Ticketctl
from ticket_queue.exitcodes import TqError
from ticket_queue.gateway import ToolResult
from ticket_queue.hiddenrules import HiddenRules
from ticket_queue.store import Store, format_ts

from .fakes import FakeBins, ticket
from .test_refresh_commit import (
    NOW,
    START,
    board_row,
    commit,
    fr,
    tickets,
)

READ = NOW - timedelta(seconds=5)
BOARD = Board.model_validate({"source": {"projects": ["APP"]}, "rules": {"sprint": False}})
NO_HIDDEN = HiddenRules()


def clock() -> datetime:
    return NOW


def reread(keys: Sequence[str], **kw: Any) -> departures.DepartureResult:
    return departures.reread("main", keys, ticketctl=Ticketctl(), now=clock, **kw)


# --- a scripted gateway for hostile answers --------------------------------------------------


def env(code: str, key: str | None = None, details: Any = None, **extra: Any) -> dict[str, Any]:
    return {"code": code, "message": "m", "reason": None, "key": key, "details": details, **extra}


def answer(exit_: int, data: Any) -> ToolResult:
    return ToolResult("ticketctl", [], exit_, json.dumps(data), "", data)


class Script:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *results: Any) -> None:
        self.results = list(results)
        self.calls: list[list[str]] = []
        monkeypatch.setattr(gateway, "ticketctl", self)

    def __call__(self, args: Sequence[str], **kw: Any) -> ToolResult:
        self.calls.append(list(args))
        item = self.results.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item  # type: ignore[no-any-return]


def got(*keys: str, **over: Any) -> list[dict[str, Any]]:
    return [ticket(k, **over) for k in keys]


def per_key(key: str, code: str) -> dict[str, Any]:
    return {"key": key, "error": env(code, key)}


# --- batches ----------------------------------------------------------------------------------


def test_keys_are_read_in_batches_of_fifty(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = [f"APP-{n}" for n in range(1, 121)]
    s = Script(
        monkeypatch,
        *[answer(0, {"tickets": got(*keys[i : i + 50]), "errors": []}) for i in (0, 50, 100)],
    )
    res = reread(keys)
    assert [len(c) for c in s.calls] == [50 + 4, 50 + 4, 20 + 4]  # 4 = --site S get ... --fields
    assert s.calls[0][:3] == ["--site", "main", "get"]
    assert s.calls[0][3:-1] == keys[:50]
    assert s.calls[0][-1].startswith("--fields=") and "description" in s.calls[0][-1]
    assert (res.checked, res.unchecked, res.calls) == (120, 0, 3)


def test_duplicate_and_invalid_keys_are_never_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    s = Script(monkeypatch, answer(0, {"tickets": got("APP-1"), "errors": []}))
    res = reread(["APP-1", "APP-1", "--site", "a b", "", "APP-1\n"])
    assert s.calls[0][3:-1] == ["APP-1"]
    assert (res.checked, res.unchecked) == (1, 4)


def test_no_keys_make_no_call(monkeypatch: pytest.MonkeyPatch) -> None:
    s = Script(monkeypatch)
    assert reread([]) == departures.DepartureResult()
    assert s.calls == []


# --- per-key mapping ----------------------------------------------------------------------------


def test_a_partial_batch_maps_each_key(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(
        monkeypatch,
        answer(
            0,
            {
                "tickets": got("APP-1"),
                "errors": [per_key("APP-2", "not_found"), per_key("APP-3", "forbidden")],
            },
        ),
    )
    res = reread(["APP-1", "APP-2", "APP-3", "APP-4"])  # APP-4: not mentioned at all
    assert [t.key for t in res.tickets] == ["APP-1"]
    assert [g.key for g in res.gone] == ["APP-2"]
    assert res.unchecked == 2


def test_exit_10_and_12_read_details_errors_per_key(monkeypatch: pytest.MonkeyPatch) -> None:
    for exit_ in (10, 12):
        Script(
            monkeypatch,
            answer(
                exit_,
                {
                    "error": env(
                        "not_found",
                        "APP-1",
                        {"errors": [per_key("APP-1", "not_found"), per_key("APP-2", "forbidden")]},
                    )
                },
            ),
        )
        res = reread(["APP-1", "APP-2"])
        assert [g.key for g in res.gone] == ["APP-1"] and res.unchecked == 1


def test_a_single_missing_ticket_exits_10_with_the_envelope_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Script(monkeypatch, answer(10, {"error": env("not_found", "APP-1")}))
    res = reread(["APP-1"])
    assert [g.key for g in res.gone] == ["APP-1"] and res.unchecked == 0


def test_a_single_key_forbidden_envelope_is_unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, answer(12, {"error": env("forbidden", "APP-1")}))
    res = reread(["APP-1"])
    assert (res.checked, res.unchecked) == (0, 1)


def test_an_envelope_for_another_key_is_not_this_keys_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Script(monkeypatch, answer(10, {"error": env("not_found", "APP-9")}))
    res = reread(["APP-1"])
    assert (res.checked, res.unchecked) == (0, 1)


@pytest.mark.parametrize(
    "result",
    [
        answer(12, {"error": env("unavailable")}),
        answer(12, {"error": env("not_found", None)}),  # many keys, no details.errors
        answer(1, {"error": env("internal")}),
        answer(
            22,
            {"error": env("invalid_request", "APP-1", {"errors": [per_key("APP-1", "not_found")]})},
        ),
        answer(0, {"error": env("not_found", "APP-1")}),  # an error envelope with exit 0
        answer(0, {"tickets": "x", "errors": []}),
        answer(0, {"tickets": [], "errors": 5}),
        answer(0, {}),
        ToolResult("ticketctl", [], 0, "not json", "", None),
        ToolResult("ticketctl", [], 12, "", "", None),
    ],
)
def test_any_other_failure_marks_the_whole_batch_unchecked(
    monkeypatch: pytest.MonkeyPatch, result: ToolResult
) -> None:
    Script(monkeypatch, result)
    res = reread(["APP-1", "APP-2"])
    assert (res.checked, res.unchecked, res.calls) == (0, 2, 1)


def test_a_later_batch_is_read_after_a_failed_one(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = [f"APP-{n}" for n in range(1, 61)]
    Script(
        monkeypatch,
        answer(12, {"error": env("unavailable")}),
        answer(0, {"tickets": got(*keys[50:]), "errors": []}),
    )
    res = reread(keys)
    assert (res.checked, res.unchecked) == (10, 50)


def test_a_gateway_error_leaves_the_batch_unchecked_but_tool_missing_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Script(monkeypatch, TqError("lower_failed", "x", reason="deadline"))
    assert reread(["APP-1"]).unchecked == 1
    Script(monkeypatch, TqError("tool_missing", "x"))
    with pytest.raises(TqError):
        reread(["APP-1"])


def test_a_moved_ticket_carries_its_requested_key(monkeypatch: pytest.MonkeyPatch) -> None:
    moved = ticket("NEW-7", requested_key="APP-1")
    Script(monkeypatch, answer(0, {"tickets": [moved], "errors": []}))
    res = reread(["APP-1"])
    (t,) = res.tickets
    assert (t.key, t.requested_key, t.raw["key"]) == ("APP-1", "APP-1", "NEW-7")


def test_a_moved_ticket_and_a_not_found_for_its_new_key_leave_the_new_key_unchecked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    moved = ticket("APP-2", requested_key="APP-1")
    Script(
        monkeypatch,
        answer(0, {"tickets": [moved], "errors": [per_key("APP-2", "not_found")]}),
    )
    res = reread(["APP-1", "APP-2"])
    assert [t.key for t in res.tickets] == ["APP-1"]
    assert res.gone == () and res.unchecked == 1


def test_a_single_key_not_found_envelope_counts_only_at_exit_10(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Script(monkeypatch, answer(12, {"error": env("not_found", "APP-1")}))
    res = reread(["APP-1"])
    assert (res.gone, res.unchecked) == ((), 1)


def test_not_found_at_exit_0_needs_a_read_ticket(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, answer(0, {"tickets": [], "errors": [per_key("APP-1", "not_found")]}))
    res = reread(["APP-1"])
    assert (res.gone, res.unchecked) == ((), 1)


def test_keys_are_normalised_before_they_are_de_duplicated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = Script(monkeypatch, answer(0, {"tickets": got("APP-1"), "errors": []}))
    res = reread(["app-1", "APP-1"])
    assert s.calls[0][3:-1] == ["APP-1"]
    assert (res.checked, res.unchecked) == (1, 0)


def test_an_output_too_large_call_stops_the_later_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = [f"APP-{n}" for n in range(1, 121)]
    s = Script(monkeypatch, TqError("lower_failed", "x", reason="output_too_large"))
    res = reread(keys)
    assert len(s.calls) == 1 and (res.checked, res.unchecked) == (0, 120)


def test_a_stub_is_unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = ticket("APP-1", incomplete=["ticket"])
    Script(monkeypatch, answer(0, {"tickets": [stub, *got("APP-2")], "errors": []}))
    res = reread(["APP-1", "APP-2"])
    assert [t.key for t in res.tickets] == ["APP-2"] and res.unchecked == 1


# --- hostile answers ----------------------------------------------------------------------------


def test_keys_that_were_not_asked_for_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(
        monkeypatch,
        answer(
            0,
            {
                "tickets": got("OTHER-1"),
                "errors": [per_key("OTHER-2", "not_found"), per_key("APP-1\x00", "not_found")],
            },
        ),
    )
    res = reread(["APP-1"])
    assert (res.tickets, res.gone, res.unchecked) == ((), (), 1)


def test_a_ticket_of_another_site_is_unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(monkeypatch, answer(0, {"tickets": [ticket("APP-1", site="other")], "errors": []}))
    assert reread(["APP-1"]).unchecked == 1


def test_an_unusable_ticket_is_unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    bad = {"key": "APP-1", "site": "main\x00"}
    Script(monkeypatch, answer(0, {"tickets": [bad, 5, None, "APP-1"], "errors": []}))
    assert reread(["APP-1"]).unchecked == 1


def test_a_key_answered_two_ways_is_unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(
        monkeypatch,
        answer(
            0,
            {
                "tickets": got("APP-1", "APP-2"),
                "errors": [
                    per_key("APP-1", "not_found"),
                    per_key("APP-3", "not_found"),
                    per_key("APP-3", "forbidden"),
                ],
            },
        ),
    )
    res = reread(["APP-1", "APP-2", "APP-3"])
    assert [t.key for t in res.tickets] == ["APP-2"]
    assert res.gone == () and res.unchecked == 2


def test_the_same_answer_twice_is_one_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    Script(
        monkeypatch,
        answer(
            0, {"tickets": got("APP-2", "APP-3"), "errors": [per_key("APP-1", "not_found")] * 3}
        ),
    )
    res = reread(["APP-1", "APP-2", "APP-3"])
    assert len(res.gone) == 1 and len(res.tickets) == 2 and res.unchecked == 0


@pytest.mark.parametrize(
    "errors",
    [
        [
            None,
            3,
            "x",
            [],
            {"key": 1, "error": {}},
            {"key": "APP-1"},
            {"key": "APP-1", "error": "not_found"},
            {"key": "APP-1", "error": {"code": ["not_found"]}},
        ],
        {"APP-1": "not_found"},
        "not_found",
    ],
)
def test_malformed_per_key_errors_are_unchecked_never_gone(
    monkeypatch: pytest.MonkeyPatch, errors: Any
) -> None:
    Script(monkeypatch, answer(12, {"error": env("not_found", None, {"errors": errors})}))
    res = reread(["APP-1", "APP-2"])
    assert res.gone == () and res.unchecked == 2


def test_a_list_longer_than_the_asked_keys_makes_the_batch_unchecked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a window over a long list could hide the entry that conflicts with a not_found
    junk = [{"key": f"X-{n}", "error": env("forbidden")} for n in range(50_000)]
    listed = {"errors": [per_key("APP-1", "not_found"), *junk]}
    Script(monkeypatch, answer(12, {"error": env("not_found", None, listed)}))
    res = reread(["APP-1", "APP-2"])
    assert (res.checked, res.unchecked) == (0, 2)
    Script(
        monkeypatch,
        answer(
            0, {"tickets": got("APP-1", "X-1", "X-2"), "errors": [per_key("APP-2", "not_found")]}
        ),
    )
    res = reread(["APP-1", "APP-2"])  # three tickets for two asked keys
    assert (res.checked, res.unchecked) == (0, 2)
    Script(
        monkeypatch,
        answer(0, {"tickets": got("APP-1"), "errors": [per_key("APP-2", "not_found")] + junk[:2]}),
    )
    res = reread(["APP-1", "APP-2"])  # three errors for two asked keys
    assert (res.checked, res.unchecked) == (0, 2)


def test_odd_bytes_in_the_answer_are_never_echoed(monkeypatch: pytest.MonkeyPatch) -> None:
    evil = "\x1b[2J\u202eEVIL"
    # a ticket of an unasked key whose text would be stored or echoed if it were used
    stranger = ticket("OTHER-1", title=evil, labels=[evil])
    Script(
        monkeypatch,
        answer(
            0,
            {
                "tickets": [stranger, *got("APP-2")],
                "errors": [{"key": "APP-1" + evil, "error": env("not_found", evil)}],
            },
        ),
    )
    res = reread(["APP-1", "APP-2"])
    assert res.gone == () and res.unchecked == 1 and [t.key for t in res.tickets] == ["APP-2"]
    assert "EVIL" not in repr(res) and "\x1b" not in repr(res)


def test_the_deadline_leaves_the_rest_unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = [f"APP-{n}" for n in range(1, 101)]
    ticks = iter([0.0, 1.0, 1000.0, 1000.0])
    s = Script(monkeypatch, answer(0, {"tickets": got(*keys[:50]), "errors": []}))
    res = reread(keys, monotonic=lambda: next(ticks), deadline_s=100.0)
    assert len(s.calls) == 1 and (res.checked, res.unchecked) == (50, 50)


def test_the_output_cap_over_all_batches_stops_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(departures, "MAX_TOTAL_BYTES", 10)
    keys = [f"APP-{n}" for n in range(1, 101)]
    s = Script(monkeypatch, answer(0, {"tickets": got(*keys[:50]), "errors": []}))
    res = reread(keys)
    assert len(s.calls) == 1 and (res.checked, res.unchecked) == (0, 100)


# --- through the fake ticketctl --------------------------------------------------------------------


def test_the_fake_ticketctl_answers_a_mixed_batch(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "ticketctl",
        tickets=[ticket("APP-1", description="text"), ticket("APP-2")],
        key_errors={"APP-3": {"exit": 12, "code": "forbidden", "reason": None}},
    )
    res = reread(["APP-1", "APP-2", "APP-3", "APP-4"])
    assert sorted(t.key for t in res.tickets) == ["APP-1", "APP-2"]
    assert [g.key for g in res.gone] == ["APP-4"] and res.unchecked == 1
    (argv,) = fakebin.argvs("ticketctl")
    assert argv[-1].startswith("--fields=") and "description" in argv[-1]


def test_the_fake_ticketctl_single_missing_ticket(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=[ticket("APP-1")])
    res = reread(["APP-9"])
    assert [g.key for g in res.gone] == ["APP-9"]


def test_the_fake_ticketctl_all_keys_failing_uses_details_errors(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "ticketctl",
        tickets=[],
        key_errors={"APP-2": {"exit": 12, "code": "forbidden", "reason": None}},
    )
    res = reread(["APP-1", "APP-2"])
    assert [g.key for g in res.gone] == ["APP-1"] and res.unchecked == 1


def test_the_fake_ticketctl_moved_ticket_asked_under_both_keys(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "ticketctl", tickets=[ticket("APP-2", title="moved")], aliases={"APP-1": "APP-2"}
    )
    res = reread(["APP-1", "APP-2"])
    assert sorted((t.key, t.requested_key) for t in res.tickets) == [
        ("APP-1", "APP-1"),
        ("APP-2", None),
    ]
    assert res.gone == () and res.unchecked == 0
    only_old = reread(["APP-1"])
    assert [(t.key, t.requested_key) for t in only_old.tickets] == [("APP-1", "APP-1")]


# --- the commit ----------------------------------------------------------------------------------


@pytest.fixture
def st(tmp_path: Path) -> Any:
    with Store.open(tmp_path / "state", now=NOW) as s:
        yield s


def gone_at(s: Store, key: str) -> str | None:
    with s.read() as conn:
        return conn.execute("SELECT gone_at FROM tickets WHERE key = ?", (key,)).fetchone()[0]


def stored_fields(s: Store, key: str) -> dict[str, Any]:
    with s.read() as conn:
        return json.loads(
            conn.execute("SELECT ticket_json FROM tickets WHERE key = ?", (key,)).fetchone()[0]
        )  # type: ignore[no-any-return]


def dep(**kw: Any) -> departures.DepartureResult:
    return departures.DepartureResult(**kw)


def test_a_departure_between_two_refreshes_marks_the_ticket_gone(st: Store) -> None:
    commit(st, fr(tickets("APP-1", "APP-2")))
    assert gone_at(st, "APP-2") is None
    # the second refresh's search no longer returns APP-2; the re-read finds it missing
    result = commit(
        st,
        fr(tickets("APP-1"), mode="incremental"),
        departures=dep(gone=(departures.GoneKey("main", "APP-2", READ + timedelta(seconds=10)),)),
    )
    assert gone_at(st, "APP-2") is not None
    assert (result.counts.departures_checked, result.counts.departures_unchecked) == (1, 0)
    assert result.status == "ok"


def test_a_reread_updates_the_row_and_clears_gone(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))
    commit(
        st,
        fr((), mode="incremental"),
        departures=dep(gone=(departures.GoneKey("main", "APP-1", NOW - timedelta(seconds=30)),)),
    )
    assert gone_at(st, "APP-1") is not None
    done = ticket("APP-1", status={"name": "Done", "category": "done"}, description="D" * 20000)
    result = commit(
        st,
        fr((), mode="incremental"),
        departures=dep(
            tickets=(departures.RereadTicket("main", "APP-1", done, NOW - timedelta(seconds=1)),)
        ),
    )
    assert gone_at(st, "APP-1") is None
    assert stored_fields(st, "APP-1")["status"]["category"] == "done"
    assert result.counts.departures_checked == 1
    with st.read() as conn:
        desc, when = conn.execute("SELECT description, description_read_at FROM tickets").fetchone()
    assert len(json.loads(desc).encode()) <= 8192 and when is not None


def test_a_reread_never_adds_a_member_row_or_a_ticket(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))
    stranger = ticket("APP-77")
    result = commit(
        st,
        fr((), mode="incremental"),
        departures=dep(
            tickets=(
                departures.RereadTicket("main", "APP-1", ticket("APP-1", title="new"), NOW),
                departures.RereadTicket("main", "APP-77", stranger, NOW),
            ),
            gone=(departures.GoneKey("main", "APP-88", NOW),),
        ),
    )
    with st.read() as conn:
        assert [r[0] for r in conn.execute("SELECT key FROM tickets ORDER BY key")] == ["APP-1"]
        assert [r[0] for r in conn.execute("SELECT key FROM board_members")] == ["APP-1"]
    assert (result.counts.departures_checked, result.counts.departures_unchecked) == (1, 2)


def test_a_failed_reread_counts_unchecked_and_the_commit_still_happens(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))
    before = stored_fields(st, "APP-1")
    result = commit(st, fr(tickets("APP-2"), mode="incremental"), departures=dep(unchecked=3))
    assert (result.counts.departures_checked, result.counts.departures_unchecked) == (0, 3)
    assert result.committed and result.counts.upserted == 1
    assert stored_fields(st, "APP-1") == before and gone_at(st, "APP-1") is None
    assert result.counts.to_json()["departures_unchecked"] == 3


def test_a_forbidden_per_key_error_leaves_the_row_and_counts_unchecked(
    fakebin: FakeBins, st: Store
) -> None:
    commit(st, fr(tickets("APP-1", "APP-2")))
    fakebin.scenario(
        "ticketctl",
        tickets=[ticket("APP-2", title="renamed")],
        key_errors={"APP-1": {"exit": 12, "code": "forbidden", "reason": None}},
    )
    before = stored_fields(st, "APP-1")
    res = reread(["APP-1", "APP-2"])
    result = commit(st, fr((), mode="incremental"), departures=res)
    assert gone_at(st, "APP-1") is None and stored_fields(st, "APP-1") == before
    assert stored_fields(st, "APP-2")["title"] == "renamed"
    assert (result.counts.departures_checked, result.counts.departures_unchecked) == (1, 1)


def test_an_older_reread_does_not_overwrite_a_newer_row(st: Store) -> None:
    commit(st, fr(tickets("APP-1", title="fresh")))
    stale = ticket("APP-1", title="stale")
    result = commit(
        st,
        fr((), mode="incremental"),
        departures=dep(
            tickets=(departures.RereadTicket("main", "APP-1", stale, START - timedelta(hours=1)),),
            gone=(departures.GoneKey("main", "APP-1", START - timedelta(hours=1)),),
        ),
    )
    assert stored_fields(st, "APP-1")["title"] == "fresh" and gone_at(st, "APP-1") is None
    # a write the newer read refused verified nothing
    assert (result.counts.departures_checked, result.counts.departures_unchecked) == (0, 2)


def test_a_gone_key_a_moved_reread_wrote_is_not_marked_gone(st: Store) -> None:
    commit(st, fr(tickets("APP-1", "APP-2")))
    at = NOW - timedelta(seconds=1)
    moved = ticket("APP-2", title="moved here")
    result = commit(
        st,
        fr((), mode="incremental"),
        departures=dep(
            tickets=(departures.RereadTicket("main", "APP-1", moved, at, "APP-1"),),
            gone=(departures.GoneKey("main", "APP-2", at),),
        ),
    )
    assert gone_at(st, "APP-2") is None and stored_fields(st, "APP-2")["title"] == "moved here"
    assert (result.counts.departures_checked, result.counts.departures_unchecked) == (1, 1)


def test_a_claimed_ticket_reread_as_moved_logs_a_merged_release(st: Store) -> None:
    commit(st, fr(tickets("APP-1", "APP-9")))
    seed_claim(st, "APP-1")
    seed_claim(st, "APP-9")  # both live: the old key's claim ends, merged
    moved = ticket("APP-9", title="moved")
    result = commit(
        st,
        fr((), mode="incremental"),
        departures=dep(
            tickets=(
                departures.RereadTicket(
                    "main", "APP-1", moved, NOW - timedelta(seconds=1), "APP-1"
                ),
            )
        ),
    )
    assert [c["reason"] for c in result.ended_claims] == ["merged"]
    events = [json.loads(x) for x in (st.directory / "log.jsonl").read_text().splitlines()]
    last = events[-2:]
    assert [e["event"] for e in last] == ["release", "refresh"]  # the release comes first
    assert (last[0]["reason"], last[0]["key"]) == ("merged", "APP-1")
    assert last[1]["counts"]["departures_checked"] == 1


def test_a_dry_run_counts_the_reread_and_writes_nothing(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))
    result = commit(
        st,
        fr((), mode="incremental"),
        dry_run=True,
        departures=dep(gone=(departures.GoneKey("main", "APP-1", NOW),)),
    )
    assert result.counts.departures_checked == 1
    assert gone_at(st, "APP-1") is None


def test_the_log_record_carries_the_departure_counts(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))
    commit(
        st,
        fr((), mode="incremental"),
        departures=dep(gone=(departures.GoneKey("main", "APP-1", NOW),), unchecked=2),
    )
    lines = [json.loads(x) for x in (st.directory / "log.jsonl").read_text().splitlines()]
    counts = lines[-1]["counts"]
    assert (counts["departures_checked"], counts["departures_unchecked"]) == (1, 2)
    stored = board_row(st)
    assert stored is not None and stored["status"] == "ok"


def test_a_tombstoned_or_hidden_reread_is_stored_through_the_writer(st: Store) -> None:
    commit(st, fr(tickets("APP-1")))
    hidden = HiddenRules(labels=("secret",))
    commit(
        st,
        fr((), mode="incremental"),
        hidden=hidden,
        departures=dep(
            tickets=(
                departures.RereadTicket("main", "APP-1", ticket("APP-1", labels=["secret"]), NOW),
            )
        ),
    )
    with st.read() as conn:
        assert conn.execute("SELECT hidden_at FROM tickets").fetchone()[0] is not None


# --- the set -----------------------------------------------------------------------------------------


def seed_claim(s: Store, key: str, *, expires: str | None = None) -> None:
    with s.write() as tx:
        tx.conn.execute(
            "INSERT INTO claims (site, key, claimed_key, holder, labels_json, claimed_at, renewed_at, expires_at, ttl_s) "
            "VALUES ('main', ?, ?, 'h', '[]', ?, ?, ?, 3600)",
            (
                key,
                key,
                format_ts(NOW),
                format_ts(NOW),
                expires or format_ts(NOW + timedelta(hours=1)),
            ),
        )


def seed_pin(s: Store, key: str, position: int = 1, expires: str | None = None) -> None:
    with s.write() as tx:
        tx.conn.execute(
            "INSERT INTO pins (site, key, pin_position, created_at, expires_at) VALUES ('main', ?, ?, ?, ?)",
            (key, position, format_ts(NOW), expires),
        )


def keys_for(
    s: Store, boards: dict[str, Board], fetched: Any, board: str = "main", **kw: Any
) -> list[str]:
    with s.read() as conn:
        return departures.reread_keys(
            conn, board=board, boards=boards, fetched=fetched, hidden=NO_HIDDEN, now=NOW, **kw
        )


def test_claimed_and_pinned_tickets_the_board_owns_are_read(st: Store) -> None:
    commit(st, fr(tickets("APP-1", "APP-2", "APP-3", "APP-4")))
    seed_claim(st, "APP-1")
    seed_pin(st, "APP-2")
    seed_pin(st, "APP-3", expires=format_ts(NOW - timedelta(hours=1)))  # an ended pin
    boards = {"main": BOARD}
    keys = keys_for(st, boards, fr((), mode="incremental"))
    assert "APP-1" in keys and "APP-2" in keys  # claimed and pinned (and top candidates anyway)


def _done(key: str) -> dict[str, Any]:
    return ticket(key, status={"name": "Done", "category": "done"})


def test_only_claimed_pinned_and_top_candidates_are_read(st: Store) -> None:
    commit(
        st, fr(tuple(departures_ticket(k, done=True) for k in ("APP-1", "APP-2", "APP-3", "APP-4")))
    )
    seed_claim(st, "APP-1")
    seed_pin(st, "APP-2")
    seed_pin(st, "APP-3", expires=format_ts(NOW - timedelta(hours=1)))
    assert keys_for(st, {"main": BOARD}, fr((), mode="incremental")) == [
        "APP-1",
        "APP-2",
    ]  # all done: no candidate


def departures_ticket(key: str, *, done: bool = False, **over: Any) -> Any:
    from ticket_queue.fetch import FetchedTicket

    if done:
        over["status"] = {"name": "Done", "category": "done"}
    return FetchedTicket(key, ticket(key, **over), START)


def test_a_ticket_another_board_owns_is_not_read_here(st: Store) -> None:
    boards = {"first": BOARD, "second": BOARD}
    commit(
        st, fr(tuple(departures_ticket(k, done=True) for k in ("APP-1", "APP-2")), board="first")
    )
    commit(
        st, fr(tuple(departures_ticket(k, done=True) for k in ("APP-1", "APP-2")), board="second")
    )
    seed_claim(st, "APP-1")
    seed_pin(st, "APP-2")
    assert keys_for(st, boards, fr((), board="first", mode="incremental"), board="first") == [
        "APP-1",
        "APP-2",
    ]
    assert keys_for(st, boards, fr((), board="second", mode="incremental"), board="second") == []


def test_ownership_uses_the_fetched_member_rows(st: Store) -> None:
    boards = {"first": BOARD, "second": BOARD}
    commit(st, fr((departures_ticket("APP-1", done=True),), board="second"))
    seed_claim(st, "APP-1")
    # nothing stored for "first" yet, but its fetch returns APP-1: it owns it from this commit on
    assert keys_for(
        st, boards, fr((departures_ticket("APP-1", done=True),), board="first"), board="first"
    ) == ["APP-1"]
    second = fr((), board="second", mode="incremental")
    assert keys_for(st, boards, second, board="second") == ["APP-1"]  # first stores nothing yet
    commit(st, fr((departures_ticket("APP-1", done=True),), board="first"))
    assert keys_for(st, boards, second, board="second") == []


def test_a_full_rebuild_that_drops_the_member_hands_ownership_on(st: Store) -> None:
    boards = {"first": BOARD, "second": BOARD}
    commit(st, fr((departures_ticket("APP-1", done=True),), board="first"))
    commit(st, fr((departures_ticket("APP-1", done=True),), board="second"))
    seed_claim(st, "APP-1")
    rebuild = fr((), board="first", mode="full")  # complete full rebuild without APP-1
    assert keys_for(st, boards, rebuild, board="first") == []
    incremental = fr((), board="first", mode="incremental")
    assert keys_for(st, boards, incremental, board="first") == ["APP-1"]


def test_unowned_claims_are_read_only_on_the_first_selected_board(st: Store) -> None:
    commit(st, fr((departures_ticket("APP-1", done=True), departures_ticket("APP-2", done=True))))
    seed_claim(st, "APP-1")
    seed_claim(st, "ZZZ-9")  # a ticket no enabled board owns (not even stored)
    boards = {"main": BOARD}
    assert keys_for(st, boards, fr((), mode="incremental"), unowned_claims=False) == ["APP-1"]
    assert keys_for(st, boards, fr((), mode="incremental"), unowned_claims=True) == [
        "APP-1",
        "ZZZ-9",
    ]


def test_a_disabled_boards_members_own_nothing(st: Store) -> None:
    off = Board.model_validate({"enabled": False, "source": {"projects": ["APP"]}})
    boards = {"off": off, "main": BOARD}
    commit(st, fr((departures_ticket("APP-1", done=True),), board="off"))
    seed_claim(st, "APP-1")
    assert keys_for(st, boards, fr((), mode="incremental"), unowned_claims=True) == [
        "APP-1"
    ]  # unowned: nobody enabled has it
    assert (
        keys_for(st, boards, fr((), mode="incremental"), board="off", unowned_claims=True) == []
    )  # a disabled board reads nothing
    assert keys_for(st, boards, fr((), mode="incremental"), unowned_claims=False) == []


def test_the_top_hundred_candidates_by_score_are_read(st: Store) -> None:
    high = {"name": "Highest", "rank": 1}
    low = {"name": "Lowest", "rank": 5}
    ts = tuple(
        departures_ticket(f"APP-{n}", priority=high if n <= 30 else low) for n in range(1, 131)
    )
    commit(st, fr(ts))
    keys = keys_for(st, {"main": BOARD}, fr((), mode="incremental"))
    assert len(keys) == 100
    assert all(f"APP-{n}" in keys for n in range(1, 31))  # the highest scores are all in
    assert "APP-130" not in keys and "APP-31" in keys  # ties end on the key order


def test_ineligible_tickets_are_not_candidates(st: Store) -> None:
    commit(
        st,
        fr(
            (
                departures_ticket("APP-1"),
                departures_ticket("APP-2", done=True),
                departures_ticket("APP-3"),
            )
        ),
    )
    with st.write() as tx:
        tx.conn.execute(
            "INSERT INTO skips (site, key, source, reason, \"until\", created_at, actor) VALUES ('main','APP-3','manual',NULL,NULL,?, 'a')",
            (format_ts(NOW),),
        )
    assert keys_for(st, {"main": BOARD}, fr((), mode="incremental")) == ["APP-1"]


def test_a_just_fetched_ticket_counts_with_its_fetched_fields(st: Store) -> None:
    commit(st, fr((departures_ticket("APP-1"),)))
    # the stored row is open; this fetch reads it as done, so it is no longer a candidate
    assert (
        keys_for(
            st, {"main": BOARD}, fr((departures_ticket("APP-1", done=True),), mode="incremental")
        )
        == []
    )
    assert keys_for(st, {"main": BOARD}, fr((departures_ticket("APP-1"),), mode="incremental")) == [
        "APP-1"
    ]


def test_a_new_fetched_ticket_is_a_candidate_before_it_is_stored(st: Store) -> None:
    assert keys_for(st, {"main": BOARD}, fr((departures_ticket("APP-5"),))) == ["APP-5"]


def test_an_unknown_board_reads_nothing(st: Store) -> None:
    assert keys_for(st, {"other": BOARD}, fr((), mode="incremental")) == []
