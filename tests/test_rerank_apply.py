"""Applying a stored re-rank result: the five steps of interface.md (Re-rank) as a pure function."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from ticket_queue.ordering import Candidate, rank
from ticket_queue.rerank import apply as rapply
from ticket_queue.rerank.results import Entry, Stored

from .test_ordering import cand

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)


def result(ranking: list[str], excluded: list[str] | None = None, **over: object) -> Stored:
    fields: dict[str, object] = {
        "board": "b",
        "input_hash": "a" * 64,
        "run_id": "0" * 32,
        "ranking": tuple(Entry(k, f"why {k}") for k in ranking),
        "excluded": tuple(Entry(k, f"skip {k}") for k in excluded or []),
        "validated_at": NOW - timedelta(hours=1),
        "expires_at": NOW + timedelta(hours=23),
        "sandbox_active": None,
        "duration_ms": 5,
        "cost_usd": None,
    }
    fields.update(over)
    return Stored(**fields)  # type: ignore[arg-type]


def order(cands: list[Candidate], res: Stored | None) -> list[str]:
    """The full order of ``cands`` after the result applied (the real ``ordering.rank``)."""
    applied = rapply.apply_result(res, cands, NOW) if res is not None else None
    out = [rapply.with_result(c, applied) for c in cands]
    return [r.candidate.ticket.key for r in rank(out)]


def test_the_worked_example_holds() -> None:
    """A has 50 (June), B 50 (May), C 40; the model returns A, B, C: the order is A, B, C."""
    cands = [
        cand("A-1", "50", created="2026-06-01T00:00:00Z"),
        cand("B-1", "50", created="2026-05-01T00:00:00Z"),
        cand("C-1", "40"),
    ]
    assert order(cands, None) == ["B-1", "A-1", "C-1"]  # deterministic: older first on the tie
    assert order(cands, result(["A-1", "B-1", "C-1"])) == ["A-1", "B-1", "C-1"]


def test_the_models_order_permutes_the_slots_the_covered_tickets_hold() -> None:
    cands = [cand("A-1", "50"), cand("B-1", "40"), cand("C-1", "30")]
    applied = rapply.apply_result(result(["C-1", "A-1", "B-1"]), cands, NOW)
    assert applied.effective[("main", "C-1")] == (Decimal("50"), 0)
    assert applied.effective[("main", "A-1")] == (Decimal("40"), 1)
    assert applied.effective[("main", "B-1")] == (Decimal("30"), 2)


def test_excluded_tickets_take_the_last_slots_in_deterministic_order() -> None:
    cands = [cand("A-1", "50"), cand("B-1", "40"), cand("C-1", "30"), cand("D-1", "20")]
    # the model lists the excluded ones in the wrong order; deterministic order is applied
    applied = rapply.apply_result(result(["B-1"], excluded=["D-1", "C-1", "A-1"]), cands, NOW)
    assert order(cands, result(["B-1"], excluded=["D-1", "C-1", "A-1"])) == [
        "B-1",
        "A-1",
        "C-1",
        "D-1",
    ]
    assert applied.effective[("main", "B-1")][1] == 0
    assert [applied.effective[("main", k)][1] for k in ("A-1", "C-1", "D-1")] == [1, 2, 3]


def test_an_empty_ranking_with_everything_excluded_changes_nothing() -> None:
    cands = [cand("A-1", "50"), cand("B-1", "40"), cand("C-1", "30")]
    assert order(cands, result([], excluded=["C-1", "B-1", "A-1"])) == order(cands, None)


def test_a_re_rank_that_returns_the_deterministic_order_is_a_no_op() -> None:
    cands = [cand("A-1", "50"), cand("B-1", "40"), cand("C-1", "30")]
    assert order(cands, result(["A-1", "B-1", "C-1"])) == order(cands, None)


def test_a_dropped_ticket_loses_its_slot() -> None:
    """Result names A, B, C; A is gone: B and C take the slots of B and C, nothing else moves."""
    cands = [cand("B-1", "40"), cand("C-1", "30"), cand("N-1", "35")]
    assert order(cands, result(["C-1", "A-1", "B-1"])) == ["C-1", "N-1", "B-1"]
    applied = rapply.apply_result(result(["C-1", "A-1", "B-1"]), cands, NOW)
    assert applied.effective[("main", "C-1")] == (Decimal("40"), 0)
    assert applied.effective[("main", "B-1")] == (Decimal("30"), 1)
    assert ("main", "N-1") not in applied.effective  # a new ticket keeps its deterministic score


def test_a_new_ticket_sorts_by_its_score_among_the_covered_and_after_them_on_a_tie() -> None:
    cands = [cand("A-1", "50"), cand("B-1", "40"), cand("N-1", "50")]
    out = order(cands, result(["B-1", "A-1"]))
    # slots 50, 40: B takes 50 with index 0, A takes 40; N keeps 50 and no index (last on the tie)
    assert out == ["B-1", "N-1", "A-1"]


def test_a_pinned_or_ineligible_ticket_is_not_covered_and_never_changes() -> None:
    cands = [
        cand("A-1", "50", pin=0),
        cand("B-1", "40"),
        cand("C-1", "30"),
        cand("D-1", "20", eligible=False),
    ]
    applied = rapply.apply_result(result(["C-1", "B-1", "A-1", "D-1"]), cands, NOW)
    assert set(applied.effective) == {("main", "B-1"), ("main", "C-1")}
    assert applied.effective[("main", "C-1")] == (Decimal("40"), 0)
    assert order(cands, result(["C-1", "B-1", "A-1", "D-1"]))[0] == "A-1"  # the pin tier is first


def test_a_ticket_in_no_pool_is_never_covered() -> None:
    cands = [cand("A-1", "50"), cand("B-1", "40", board=None)]
    applied = rapply.apply_result(result(["B-1", "A-1"]), cands, NOW)
    assert set(applied.effective) == {("main", "A-1")}


def test_a_key_at_two_sites_is_ambiguous_and_not_covered() -> None:
    cands = [
        cand("A-1", "50", site="one"),
        cand("A-1", "45", site="two"),
        cand("B-1", "40"),
        cand("C-1", "30"),
    ]
    applied = rapply.apply_result(result(["C-1", "B-1", "A-1"]), cands, NOW)
    assert set(applied.effective) == {("main", "B-1"), ("main", "C-1")}


def test_an_expired_result_applies_to_nobody() -> None:
    cands = [cand("A-1", "50"), cand("B-1", "40")]
    res = result(["B-1", "A-1"], expires_at=NOW)  # expired at exactly its expiry
    assert rapply.apply_result(res, cands, NOW).effective == {}
    assert rapply.apply_result(res, cands, NOW - timedelta(seconds=1)).effective != {}


def test_the_applied_effective_score_never_changes_the_deterministic_one() -> None:
    cands = [cand("A-1", "50"), cand("B-1", "40")]
    applied = rapply.apply_result(result(["B-1", "A-1"]), cands, NOW)
    out = [rapply.with_result(c, applied) for c in cands]
    assert [c.score.total for c in out] == [Decimal("50"), Decimal("40")]
    assert [c.eligibility for c in out] == [c.eligibility for c in cands]
    assert [c.pin_index for c in out] == [c.pin_index for c in cands]


@pytest.mark.parametrize("seed", range(60))
def test_property_covered_tickets_appear_in_model_order(seed: int) -> None:
    rng = random.Random(seed)
    n = rng.randint(1, 12)
    cands = [
        cand(
            f"K-{i}",
            str(rng.choice([10, 20, 20, 30, 40, 40, 40])),
            created=f"2026-0{rng.randint(1, 9)}-01T00:00:00Z",
        )
        for i in range(1, n + 1)
    ]
    keys = [c.ticket.key for c in cands]
    rng.shuffle(keys)
    cut = rng.randint(0, len(keys))
    ranking, excluded = keys[:cut], keys[cut:]
    if rng.random() < 0.3:  # the board lost a ticket the result names
        cands = cands[1:]
    res = result(ranking, excluded)
    got = order(cands, res)
    present = {c.ticket.key for c in cands}
    wanted = [k for k in ranking if k in present]
    assert [k for k in got if k in wanted] == wanted  # ranked tickets in model order
    # the multiset of effective scores is the multiset of deterministic scores of the covered
    applied = rapply.apply_result(res, cands, NOW)
    by_key = {c.ticket.key: c for c in cands}
    assert sorted(v[0] for v in applied.effective.values()) == sorted(
        by_key[k].score.total for k in present
    )


def test_references_name_every_ticket_the_result_names() -> None:
    cands = [cand("A-1", "50"), cand("B-1", "40", pin=0), cand("C-1", "30")]
    refs = rapply.references(result(["C-1", "B-1"], excluded=["A-1"]), cands, NOW)
    assert refs[("main", "C-1")] == rapply.Ref(True, 1, False, "why C-1")
    assert refs[("main", "A-1")] == rapply.Ref(True, None, True, "skip A-1")
    assert refs[("main", "B-1")].applied is False  # pinned: named but not covered
    assert refs[("main", "B-1")].position == 2
    expired = rapply.references(result(["C-1"], expires_at=NOW), cands, NOW)
    assert expired[("main", "C-1")].applied is False


def test_selection_is_top_n_by_deterministic_score_of_eligible_unpinned_tickets() -> None:
    cands = [
        cand("A-1", "10"),
        cand("B-1", "50"),
        cand("C-1", "40", pin=0),
        cand("D-1", "45", eligible=False),
        cand("E-1", "30"),
        cand("F-1", "30", created="2026-01-01T00:00:00Z"),
    ]
    got = [c.ticket.key for c in rapply.select(cands, 3)]
    assert got == ["B-1", "F-1", "E-1"]  # score, then older first
    assert [c.ticket.key for c in rapply.select(cands, 30)] == ["B-1", "F-1", "E-1", "A-1"]


def test_selection_leaves_out_a_key_held_at_two_sites() -> None:
    cands = [cand("A-1", "50", site="one"), cand("A-1", "49", site="two"), cand("B-1", "10")]
    assert [c.ticket.key for c in rapply.select(cands, 5)] == ["B-1"]
