"""What a hidden ticket changes in the ``refresh`` fetch numbers (#97, D-31).

ticketctl returns hidden tickets too, and neither a page count nor "more pages follow" is
something ticket-queue can compute without them: ``fetch.pages`` is the number of ticketctl calls
made and ``truncated`` is a fact about the cursor. The decision (design.md D-31) keeps that known
limit and states it exactly. These differential tests document the exact observable difference:
the same visible world refreshed with and without one hidden ticket that straddles a page
boundary and the ``refresh.max_pages`` scan limit.

Everything except ``pages`` and the fetch outcome it drives (``fetch``, ``status``, the top-level
``complete`` and the exit code) is identical, and no hidden key or label reaches the output.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeBins, ticket
from tests.refreshhelpers import CONFIG, Clock, board, config, refresh

# page_cap 2: two visible tickets fill exactly one page, so one hidden ticket opens page two.
VISIBLE = [ticket("APP-1"), ticket("APP-2")]
HIDDEN_BY_PROJECT = ticket("SECRET-1")
HIDDEN_BY_LABEL = ticket("APP-3", labels=["classified"])

TEXT = (
    CONFIG.replace("source: {projects: [APP]}", "source: {projects: [APP, SECRET]}", 1)
    + "hidden:\n  projects: [SECRET]\n  labels: [classified]\n"
)


def run(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    extra: list[dict[str, Any]],
    *,
    max_pages: int,
    monkeypatch: pytest.MonkeyPatch,
    cap: int = 2,
    tickets: list[dict[str, Any]] | None = None,
) -> tuple[int, dict[str, Any], str]:
    Clock(monkeypatch)  # a fixed refresh clock: the two worlds share every timestamp
    text = TEXT + f"refresh: {{max_pages: {max_pages}}}\n"
    fakebin.scenario(
        "ticketctl",
        tickets=tickets if tickets is not None else [*VISIBLE, *extra],
        account={"account_id": "acct-me", "display_name": "Me"},
        page_cap=cap,
    )
    code, body, err = refresh(capsys, config(tmp_path, text), "--board", "main")
    return code, body, err


def stable(entry: dict[str, Any], *, drop: tuple[str, ...] = ()) -> dict[str, Any]:
    """A board entry without the per-run timing and without the numbers that follow the fetch.

    ``warnings`` stay in the comparison unless a truncated case names them in ``drop``.
    """
    return {
        k: v
        for k, v in entry.items()
        if k not in ("duration_ms", "pages", "fetch", "status", *drop)
    }


def assert_no_leak(body: dict[str, Any], hidden: dict[str, Any]) -> None:
    dump = json.dumps(body)
    # the project name SECRET is in the echoed source config, so check the key, title and label
    assert hidden["key"] not in dump
    assert hidden["title"] not in dump
    assert "classified" not in dump


def other(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.mkdir()
    return path


@pytest.mark.parametrize("hidden", [HIDDEN_BY_PROJECT, HIDDEN_BY_LABEL], ids=["project", "label"])
def test_a_hidden_ticket_past_a_page_boundary_adds_one_page_and_changes_nothing_else(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hidden: dict[str, Any],
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(other(tmp_path, "s1")))
    _, without, _ = run(
        other(tmp_path, "c1"), fakebin, capsys, [], max_pages=5, monkeypatch=monkeypatch
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(other(tmp_path, "s2")))
    _, with_hidden, _ = run(
        other(tmp_path, "c2"), fakebin, capsys, [hidden], max_pages=5, monkeypatch=monkeypatch
    )
    a, b = board(without, "main"), board(with_hidden, "main")
    assert (a["pages"], b["pages"]) == (1, 2)  # the one documented difference
    assert a["fetch"] == b["fetch"] == "complete"
    assert a["status"] == b["status"]
    assert stable(a) == stable(b)  # counts, pool, eligible, mode: identical
    assert (without["complete"], with_hidden["complete"]) == (True, True)
    assert_no_leak(with_hidden, hidden)


@pytest.mark.parametrize("hidden", [HIDDEN_BY_PROJECT, HIDDEN_BY_LABEL], ids=["project", "label"])
def test_a_hidden_ticket_straddling_the_scan_limit_turns_complete_into_truncated(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hidden: dict[str, Any],
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(other(tmp_path, "s1")))
    code_a, without, _ = run(
        other(tmp_path, "c1"), fakebin, capsys, [], max_pages=1, monkeypatch=monkeypatch
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(other(tmp_path, "s2")))
    code_b, with_hidden, _ = run(
        other(tmp_path, "c2"), fakebin, capsys, [hidden], max_pages=1, monkeypatch=monkeypatch
    )
    a, b = board(without, "main"), board(with_hidden, "main")
    # the exact observable difference of the known limit: the fetch outcome and what it drives
    assert (code_a, a["fetch"], a["status"], without["complete"]) == (0, "complete", "ok", True)
    assert (code_b, b["fetch"], b["status"], with_hidden["complete"]) == (
        12,
        "truncated",
        "truncated",
        False,
    )
    assert (a["pages"], b["pages"]) == (1, 1)
    # nothing else moves: the same stored visible tickets, none of the hidden one
    for key in ("counts", "pool", "eligible", "mode"):
        assert key in a and key in b, key  # present, so the comparison is not vacuous
        assert a[key] == b[key], key
    assert a["warnings"] == b["warnings"] == []  # the exact warning set, in both worlds
    # ``last_full_at`` follows the fetch outcome (a truncated rebuild does not set it)
    assert (a["last_full_at"] is None) != (b["last_full_at"] is None)
    assert stable(a, drop=("last_full_at",)) == stable(b, drop=("last_full_at",))
    assert_no_leak(with_hidden, hidden)


def test_a_hidden_ticket_inside_a_page_changes_no_fetch_number(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Away from a boundary the output is identical, ``pages`` included."""
    monkeypatch.setenv("XDG_STATE_HOME", str(other(tmp_path, "s1")))
    _, without, _ = run(
        other(tmp_path, "c1"), fakebin, capsys, [], max_pages=5, cap=500, monkeypatch=monkeypatch
    )
    monkeypatch.setenv("XDG_STATE_HOME", str(other(tmp_path, "s2")))
    _, with_hidden, _ = run(
        other(tmp_path, "c2"),
        fakebin,
        capsys,
        [HIDDEN_BY_PROJECT],
        max_pages=5,
        cap=500,
        monkeypatch=monkeypatch,
    )
    assert stable(board(without, "main")) == stable(board(with_hidden, "main"))
    for key in ("pages", "fetch", "status"):
        assert board(without, "main")[key] == board(with_hidden, "main")[key]


@pytest.mark.parametrize("h", [0, 1, 2])
def test_a_truncated_fetch_counts_only_the_visible_tickets_that_fit_the_window(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    h: int,
) -> None:
    """Hidden tickets listed first take window slots: each one lowers the visible counts by one.

    Four visible tickets, one 4-ticket page and ``max_pages: 1``: with no hidden ticket the fetch
    is complete; with ``h`` hidden ones ahead of them it is truncated and shows ``4 - h`` of the
    visible tickets (D-31). The store starts empty, so ``pool`` is lowered too (a truncated fetch
    removes no stored member). Only a complete fetch prints numbers identical to the no-hidden case.
    """
    visible = [ticket(f"APP-{i}") for i in range(1, 5)]
    hidden = [ticket(f"SECRET-{i}") for i in range(1, h + 1)]
    monkeypatch.setenv("XDG_STATE_HOME", str(other(tmp_path, "s")))
    code, body, _ = run(
        other(tmp_path, "c"),
        fakebin,
        capsys,
        [],
        max_pages=1,
        monkeypatch=monkeypatch,
        cap=4,
        tickets=[*hidden, *visible],
    )
    b = board(body, "main")
    seen = 4 - h
    assert (code, b["fetch"], b["status"], body["complete"]) == (
        (0, "complete", "ok", True) if h == 0 else (12, "truncated", "truncated", False)
    )
    assert b["pages"] == 1
    for name in ("fetched", "upserted", "departures_checked"):
        assert b["counts"][name] == seen, name
    assert b["pool"] == seen
    for h_ in hidden:
        assert_no_leak(body, h_)
