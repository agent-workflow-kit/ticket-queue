"""Ordering of a candidate set: pins first, effective score, tie-breaks, positions, --all rule."""
# ruff: noqa: E501

from __future__ import annotations

import dataclasses
import random
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Any

import pytest

from ticket_queue.config_model import Board
from ticket_queue.hiddenrules import HiddenRules
from ticket_queue.ordering import Candidate, Ranked, make_candidate, rank, sort_ranked
from ticket_queue.query import parse
from ticket_queue.rules import Eligibility, RuleInputs, StoreFacts
from ticket_queue.scoring import Score, ScoreSettings

from .storedhelpers import ACTIVE, stored, tombstone

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)


def elig(eligible: bool = True, pinned_blocked: bool = False) -> Eligibility:
    return Eligibility({}, eligible, None if eligible else "status", pinned_blocked, ())


def score(total: str) -> Score:
    d = Decimal(total)
    return Score((), Fraction(d), d)


def cand(
    key: str,
    total: str = "50",
    *,
    site: str = "main",
    created: str | None = "2026-11-01T10:00:00Z",
    eligible: bool = True,
    board: str | None = "b",
    pin: int | None = None,
    rerank: int | None = None,
    effective: str | None = None,
    pinned_blocked: bool = False,
    **raw: Any,
) -> Candidate:
    t = stored(key, site=site, created=created, **raw)
    return Candidate(
        ticket=t,
        board=board,
        eligibility=elig(eligible, pinned_blocked),
        score=score(total),
        pin_index=pin,
        effective_score=None if effective is None else Decimal(effective),
        rerank_index=rerank,
    )


def keys(ranked: list[Ranked]) -> list[str]:
    return [f"{r.candidate.ticket.site}:{r.candidate.ticket.key}" for r in ranked]


def positions(ranked: list[Ranked]) -> list[int | None]:
    return [r.position for r in ranked]


def test_eligible_tickets_order_by_score_descending_with_positions_from_one() -> None:
    out = rank([cand("A-1", "10"), cand("A-2", "30"), cand("A-3", "20")])
    assert keys(out) == ["main:A-2", "main:A-3", "main:A-1"]
    assert positions(out) == [1, 2, 3]
    assert [r.order for r in out] == [0, 1, 2]


def test_empty_set() -> None:
    assert rank([]) == []


def test_ineligible_tickets_follow_with_no_position_by_deterministic_score() -> None:
    out = rank(
        [
            cand("A-1", "99", eligible=False),
            cand("A-2", "1"),
            cand("A-3", "50", eligible=False),
            cand("A-4", "2"),
        ]
    )
    assert keys(out) == ["main:A-4", "main:A-2", "main:A-1", "main:A-3"]
    assert positions(out) == [1, 2, None, None]


def test_ineligible_ties_end_on_created_site_and_key() -> None:
    out = rank(
        [
            cand("A-10", "5", eligible=False),
            cand("A-2", "5", eligible=False),
            cand("A-1", "5", eligible=False, created="2026-10-01T00:00:00Z"),
            cand("A-9", "5", eligible=False, site="alpha"),
        ]
    )
    assert keys(out) == ["main:A-1", "alpha:A-9", "main:A-2", "main:A-10"]


def test_a_ticket_in_no_pool_has_no_position_even_when_eligible() -> None:
    out = rank([cand("A-1", "90", board=None), cand("A-2", "1")])
    assert keys(out) == ["main:A-2", "main:A-1"]
    assert positions(out) == [1, None]


def test_the_effective_score_orders_eligible_tickets_the_deterministic_one_the_rest() -> None:
    out = rank(
        [
            cand("A-1", "10", effective="80"),
            cand("A-2", "60"),
            cand("A-3", "90", eligible=False, effective="1"),
            cand("A-4", "20", eligible=False),
        ]
    )
    assert keys(out) == ["main:A-1", "main:A-2", "main:A-3", "main:A-4"]


def test_equal_scores_break_on_created_oldest_first_null_last() -> None:
    out = rank(
        [
            cand("A-1", created=None),
            cand("A-2", created="2026-11-05T00:00:00Z"),
            cand("A-3", created="2026-10-05T00:00:00Z"),
            cand("A-4", created="not a timestamp"),
            cand("A-5", created="2026-13-45T00:00:00Z"),
        ]
    )
    assert keys(out)[:2] == ["main:A-3", "main:A-2"]
    assert sorted(keys(out)[2:]) == ["main:A-1", "main:A-4", "main:A-5"]
    assert keys(out)[2:] == ["main:A-1", "main:A-4", "main:A-5"]  # then site, key


def test_equal_scores_and_created_break_on_site_then_project_then_number() -> None:
    out = rank(
        [
            cand("B-1", site="zeta"),
            cand("A-10"),
            cand("A-2"),
            cand("B-1", site="alpha"),
            cand("AA-1"),
        ]
    )
    assert keys(out) == ["alpha:B-1", "main:A-2", "main:A-10", "main:AA-1", "zeta:B-1"]


def test_scores_compare_after_rounding_to_two_decimals() -> None:
    # the exact scores differ but both round to 10.01; created decides
    a = Candidate(cand("A-1").ticket, "b", elig(), Score((), Fraction(1001, 100), Decimal("10.01")))
    b = Candidate(
        cand("A-2", created="2026-10-01T00:00:00Z").ticket,
        "b",
        elig(),
        Score((), Fraction(100149, 10000), Decimal("10.01")),
    )
    assert keys(rank([a, b])) == ["main:A-2", "main:A-1"]


def test_pinned_tickets_come_first_in_pin_order_whatever_their_score() -> None:
    out = rank(
        [
            cand("A-1", "99"),
            cand("A-2", "1", pin=1),
            cand("A-3", "5", pin=0),
            cand("A-4", "98"),
        ]
    )
    assert keys(out) == ["main:A-3", "main:A-2", "main:A-1", "main:A-4"]
    assert positions(out) == [1, 2, 3, 4]


def test_a_pinned_blocked_ticket_is_not_in_the_pin_tier_and_has_no_position() -> None:
    out = rank(
        [
            cand("A-1", "10"),
            cand("A-2", "99", pin=0, eligible=False, pinned_blocked=True),
        ]
    )
    assert keys(out) == ["main:A-1", "main:A-2"]
    assert positions(out) == [1, None]


def test_a_pin_on_a_ticket_in_no_pool_is_dormant() -> None:
    out = rank([cand("A-1", "10"), cand("A-2", "99", pin=0, board=None)])
    assert keys(out) == ["main:A-1", "main:A-2"]
    assert positions(out) == [1, None]


def test_equal_pin_indexes_still_give_a_total_order() -> None:
    out = rank([cand("A-3", pin=0), cand("A-1", pin=0), cand("A-2", pin=0)])
    assert keys(out) == ["main:A-1", "main:A-2", "main:A-3"]


def test_rerank_index_orders_equal_effective_scores_uncovered_last() -> None:
    out = rank(
        [
            cand("A-1", "50", rerank=None, created="2026-01-01T00:00:00Z"),
            cand("A-2", "50", rerank=1, created="2026-02-01T00:00:00Z"),
            cand("A-3", "50", rerank=0, created="2026-03-01T00:00:00Z"),
        ]
    )
    assert keys(out) == ["main:A-3", "main:A-2", "main:A-1"]


def test_a_caller_effective_score_compares_rounded_to_two_decimals() -> None:
    # 50.004 and 50.000 are the same score; created decides
    a = cand("A-1", effective="50.004", created="2026-11-02T00:00:00Z")
    b = cand("A-2", effective="50.000", created="2026-11-01T00:00:00Z")
    assert keys(rank([a, b])) == ["main:A-2", "main:A-1"]
    c = cand("A-3", effective="50.005", created="2026-12-01T00:00:00Z")
    assert keys(rank([b, c])) == ["main:A-3", "main:A-2"]


def test_created_named_in_incomplete_sorts_last() -> None:
    a = cand("A-1", created="2026-10-01T00:00:00Z", incomplete=["created"])
    b = cand("A-2", created="2026-11-01T00:00:00Z")
    assert keys(rank([a, b])) == ["main:A-2", "main:A-1"]


def test_a_duplicated_site_key_pair_orders_the_same_for_every_shuffle() -> None:
    def seen(c: Candidate, read_at: str, first_seen: str) -> Candidate:
        t = dataclasses.replace(c.ticket, read_at=read_at, first_seen=first_seen)
        return dataclasses.replace(c, ticket=t)

    dup = [
        seen(cand("A-1"), "2026-11-01T00:00:00Z", "2026-10-01T00:00:00Z"),
        seen(cand("A-1"), "2026-11-02T00:00:00Z", "2026-10-02T00:00:00Z"),
        cand("A-1", board="c"),
        cand("A-2", site="alt"),
        cand("A-2"),
    ]
    rng = random.Random(7)

    def view(items: list[Candidate]) -> list[tuple[str, str, str | None, str, str]]:
        return [
            (c.ticket.site, c.ticket.key, c.board, c.ticket.read_at, c.ticket.first_seen)
            for c in (r.candidate for r in rank(items))
        ]

    want = view(dup)
    for _ in range(25):
        shuffled = dup[:]
        rng.shuffle(shuffled)
        assert view(shuffled) == want


def test_order_never_depends_on_the_input_order() -> None:
    rng = random.Random(22)
    base = [
        cand(
            f"{rng.choice('AB')}-{rng.randrange(8)}",
            str(rng.choice((10, 20, 20, 30))),
            site=rng.choice(("main", "alt")),
            created=rng.choice((None, "2026-10-01T00:00:00Z", "2026-11-01T00:00:00Z")),
            eligible=(kind := rng.choice(("ok", "ok", "no", "nopool"))) != "no",
            board=None if kind == "nopool" else "b",
            rerank=rng.choice((None, 0, 1)),
        )
        for i in range(60)
    ]
    base.extend(
        [
            cand("P-1", pin=2),
            cand("P-2", pin=0),
            cand("P-3", pin=1, eligible=False, pinned_blocked=True),
        ]
    )

    def view(items: list[Candidate]) -> list[tuple[str, str, int | None]]:
        return [(r.candidate.ticket.site, r.candidate.ticket.key, r.position) for r in rank(items)]

    want = view(base)
    assert len({k for _, k, _ in want}) < len(base)  # keys repeat across sites
    for _ in range(25):
        shuffled = base[:]
        rng.shuffle(shuffled)
        assert view(shuffled) == want
    placed = [p for *_, p in want if p is not None]
    assert placed == list(range(1, len(placed) + 1))
    first_none = next(i for i, (*_, p) in enumerate(want) if p is None)
    assert all(p is None for *_, p in want[first_none:])
    assert [k for _, k, _ in want[:2]] == ["P-2", "P-1"]


def test_a_tombstone_candidate_ranks_last_without_raising() -> None:
    c = Candidate(tombstone("A-9"), "b", elig(False), score("0"))
    out = rank([c, cand("A-1", "0")])
    assert keys(out) == ["main:A-1", "main:A-9"]


# -- sort_ranked (the caller's --all rule with a query) ----------------------------------------


class _Fields:
    """The adapter-free accessor: ``score`` and ``position`` only (enough for ORDER BY)."""

    def __init__(self, r: Ranked) -> None:
        self.r = r

    def get(self, field: str) -> object:
        if field == "position":
            return self.r.position
        if field == "score":
            return self.r.candidate.score.total
        return None

    def is_me(self, field: str) -> bool | None:
        return False


def test_sort_ranked_default_keeps_the_ranked_order_including_the_ineligible_tail() -> None:
    ranked = rank(
        [cand("A-1", "1", eligible=False), cand("A-2", "50", eligible=False), cand("A-3", "9")]
    )
    subset = [ranked[2], ranked[0]]  # a filtered, scrambled subset
    out = sort_ranked(subset, parse(""), fields=_Fields)
    assert keys(out) == ["main:A-3", "main:A-1"]


def test_sort_ranked_order_by_wins_and_ends_on_ident() -> None:
    ranked = rank([cand("A-1", "5"), cand("A-2", "7"), cand("A-3", "5", eligible=False)])
    out = sort_ranked(ranked, parse("ORDER BY score ASC"), fields=_Fields)
    assert keys(out) == ["main:A-1", "main:A-3", "main:A-2"]


# -- make_candidate ---------------------------------------------------------------------------


def _inputs() -> RuleInputs:
    return RuleInputs.default(HiddenRules(), "acct-me")


def test_make_candidate_composes_rules_and_score() -> None:
    t = stored("AB-1", sprints=[ACTIVE], priority={"name": "Highest", "rank": 0})
    c = make_candidate(
        t,
        board="b",
        inputs=_inputs(),
        facts=StoreFacts(),
        settings=ScoreSettings.default(),
        account_id="acct-me",
        now=NOW,
    )
    assert c.eligibility.eligible and c.board == "b"
    assert c.score.total > 0 and c.pin_index is None and c.effective_score is None
    assert c.effective == c.score.total


def test_make_candidate_pin_index_counts_only_for_a_live_pin() -> None:
    t = stored("AB-1", sprints=[ACTIVE])
    kw: dict[str, Any] = dict(
        board="b", inputs=_inputs(), settings=ScoreSettings.default(), account_id=None, now=NOW
    )
    assert make_candidate(t, facts=StoreFacts(pinned=True), pin_index=3, **kw).pin_index == 3
    assert make_candidate(t, facts=StoreFacts(), pin_index=3, **kw).pin_index is None


def test_cross_board_order_follows_each_owner_boards_weights() -> None:
    heavy = ScoreSettings.from_board(
        Board.model_validate({"source": {"projects": ["AB"]}, "weights": {"priority": 100}})
    )
    light = ScoreSettings.default()
    t1 = stored("AB-1", sprints=[ACTIVE], priority={"name": "High", "rank": 1})
    t2 = stored("AB-2", sprints=[ACTIVE], priority={"name": "High", "rank": 1})
    kw: dict[str, Any] = dict(inputs=_inputs(), facts=StoreFacts(), account_id=None, now=NOW)
    a = make_candidate(t1, board="light", settings=light, **kw)
    b = make_candidate(t2, board="heavy", settings=heavy, **kw)
    assert [r.candidate.board for r in rank([a, b])] == ["heavy", "light"]


def test_a_naive_now_is_refused_by_make_candidate() -> None:
    with pytest.raises(ValueError, match="timezone"):
        make_candidate(
            stored(),
            board="b",
            inputs=_inputs(),
            facts=StoreFacts(),
            settings=ScoreSettings.default(),
            account_id=None,
            now=datetime(2026, 1, 1),
        )
