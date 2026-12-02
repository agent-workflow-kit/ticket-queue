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
) -> tuple[int, dict[str, Any], str]:
    Clock(monkeypatch)  # a fixed refresh clock: the two worlds share every timestamp
    text = TEXT + f"refresh: {{max_pages: {max_pages}}}\n"
    fakebin.scenario(
        "ticketctl",
        tickets=[*VISIBLE, *extra],
        account={"account_id": "acct-me", "display_name": "Me"},
        page_cap=cap,
    )
    code, body, err = refresh(capsys, config(tmp_path, text), "--board", "main")
    return code, body, err


def stable(entry: dict[str, Any]) -> dict[str, Any]:
    """A board entry without the per-run timing and without the numbers that follow the fetch."""
    return {
        k: v
        for k, v in entry.items()
        if k not in ("duration_ms", "pages", "fetch", "status", "warnings")
    }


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
    assert hidden["key"] not in json.dumps(with_hidden)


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
        assert a.get(key) == b.get(key), key
    assert hidden["key"] not in json.dumps(with_hidden)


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
