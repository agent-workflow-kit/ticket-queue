"""The order of a candidate set (docs/interface.md, Ordering), as a pure function.

``rank(candidates)`` returns every candidate once, in the full order of the set it was given
(all selected boards' tickets), with the 1-based ``position`` of the ones that have one:

1. the **pin tier**: tickets with a live pin (``pin_index``, the place in the pin list) that an
   enabled board owns and that are eligible (a pin overrides the soft rules, so ``Eligibility``
   already says whether the hard rules pass), in pin order;
2. every other eligible ticket by **effective score** descending, then ``rerank_index`` ascending
   (a re-rank result's order, uncovered tickets last),
   then ``created`` ascending (older first; null or unreadable last), then (site, key);
3. the rest (ineligible, ``pinned_blocked``, in no pool), by the **deterministic score**
   descending, then ``created``, then (site, key). They get no position. This tail is what
   ``list --all``, ``--skipped`` and ``--claimed`` print after the candidates.

(site, key) is ``query.ident_key``: the site as text, then the key by project (ASCII) and number
(numeric), so ``A-2`` sorts before ``A-10``. Scores compare after rounding to two decimals
(``Score.total``). The order is a total order of distinct (site, key) pairs and never depends on
the input order (a duplicated pair, a caller bug, still ends on the board name and then the stored
timestamps, so the result stays deterministic).

"Pinned tickets that an enabled board owns": a ticket in no enabled board's pool has
``board=None``; it gets no position and a dormant pin on it is ignored.

``position`` is relative to the set given: pass the selected boards' candidates (one board for
``--board B``) before any query filter; a query filters and re-sorts afterwards (``sort_ranked``).

No clock, no store, no config: scores and verdicts are computed by the caller or ``make_candidate``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from .model import StoredTicket
from .query import Query, TicketFields, ident_key, sort_tickets
from .rules import Eligibility, RuleInputs, StoreFacts
from .rules import evaluate as evaluate_rules
from .scoring import FieldsView, LazyScore, Score, ScoreSettings, parse_ts, score_ticket

_LAST = (1, "")
_CENT = Decimal("0.01")


@dataclass(frozen=True)
class Candidate:
    """One ticket with everything the order reads."""

    ticket: StoredTicket
    board: str | None  # the owner board; None for a ticket in no enabled board's pool
    eligibility: Eligibility
    score: Score  # the deterministic score under the owner board's weights
    pin_index: int | None = None  # place in the pin list (0 first) of a live pin, else None
    # Set from an applied re-rank result (``rerank.apply``): its slot score and its result index.
    effective_score: Decimal | None = None  # None: the deterministic score is the effective one
    rerank_index: int | None = None

    @property
    def effective(self) -> Decimal:
        if self.effective_score is None:
            return self.score.total
        return self.effective_score.quantize(_CENT, rounding=ROUND_HALF_UP)

    @property
    def positioned(self) -> bool:
        """Whether the ticket takes a place in the order (eligible and in a pool)."""
        return self.board is not None and self.eligibility.eligible


@dataclass(frozen=True)
class Ranked:
    candidate: Candidate
    # 0-based index in the full order, the ineligible tail included, for the entries ``rank``,
    # ``rank_head`` and ``rank_tail`` make. The entries a view builds for one unpositioned ticket
    # (a find or lookup by ident) carry a placeholder, the size of the head. Only ``sort_ranked``
    # reads it, and it never receives those entries.
    order: int
    position: int | None  # 1-based among the eligible, None for the tail


def _created(ticket: StoredTicket) -> tuple[int, str]:
    """(0, timestamp) for a readable ``created`` (the strict form sorts as text), else last."""
    view = FieldsView(ticket)
    raw = view.get("created")
    if not view.known("created") or parse_ts(raw) is None:
        return _LAST
    return (0, str(raw))


def _tail(c: Candidate) -> tuple[object, ...]:
    t = c.ticket
    return (_created(t), ident_key((t.site, t.key)), c.board or "", t.read_at, t.first_seen)


def deterministic_key(c: Candidate) -> tuple[object, ...]:
    """The deterministic order of tickets: score descending, then the Ordering tie-breaks.

    The re-rank selects its candidates and its slots by this key (never by the effective score).
    """
    return (-c.score.total, _tail(c))


def _sort_key(c: Candidate) -> tuple[object, ...]:
    if c.positioned and c.pin_index is not None:
        return (0, c.pin_index, 0, 0, _tail(c))
    if c.positioned:
        rerank = (1, 0) if c.rerank_index is None else (0, c.rerank_index)
        return (1, 0, -c.effective, rerank, _tail(c))
    return (2, 0, -c.score.total, (0, 0), _tail(c))


def rank_head(candidates: Sequence[Candidate]) -> tuple[list[Ranked], list[Candidate]]:
    """The positioned candidates in order (with their positions) and the rest, unsorted.

    The head of the full order of ``rank`` is exactly the positioned candidates (the sort key
    puts every one of them before the tail), so a reader that wants only the candidates never
    needs the deterministic score of a ticket that has no position. ``rank_tail`` finishes it.
    """
    head = sorted((c for c in candidates if c.positioned), key=_sort_key)
    rest = [c for c in candidates if not c.positioned]
    return [Ranked(c, i, i + 1) for i, c in enumerate(head)], rest


def rank_tail(start: int, rest: Iterable[Candidate]) -> list[Ranked]:
    """The tail of the full order (no position), by deterministic score; ``start`` is the index of
    its first place (the size of the head)."""
    return [Ranked(c, start + i, None) for i, c in enumerate(sorted(rest, key=_sort_key))]


def rank(candidates: Iterable[Candidate]) -> list[Ranked]:
    """Every candidate in the full order, with positions 1..n over the positioned ones."""
    items = list(candidates)
    head, rest = rank_head(items)
    return head + rank_tail(len(head), rest)


def sort_ranked(
    items: Iterable[Ranked], query: Query, *, fields: Callable[[Ranked], TicketFields]
) -> list[Ranked]:
    """The (already filtered) ``items`` in the order a query asks for.

    No ``ORDER BY``: the named order ``position``, which is the full order of ``rank`` including
    the ineligible tail by deterministic score (the ``--all`` rule). With ``ORDER BY``: the user's
    keys, ending on (site, key), as ``query.sort_tickets`` defines (the user's order wins, so the
    ineligible are not forced last).
    """
    if not query.order_by:
        return sorted(items, key=lambda r: r.order)
    return sort_tickets(
        items,
        query,
        fields=fields,
        ident=lambda r: (r.candidate.ticket.site, r.candidate.ticket.key),
    )


def make_candidate(
    ticket: StoredTicket,
    *,
    board: str | None,
    inputs: RuleInputs,
    facts: StoreFacts,
    settings: ScoreSettings,
    account_id: str | None,
    now: datetime,
    pin_index: int | None = None,
    effective_score: Decimal | None = None,
    rerank_index: int | None = None,
    defer_score: bool = False,
) -> Candidate:
    """Verdicts and score of ``ticket`` at ``now`` as a ``Candidate``.

    ``inputs`` and ``settings`` are the owner board's (the defaults for a ticket in no pool);
    ``pin_index`` counts only when ``facts.pinned`` (a live pin). ``defer_score`` computes the
    score only when something reads it (the value is the same; ordering a set reads the scores
    of its candidates, its tail reads the rest, a count reads none).
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    eligibility = evaluate_rules(ticket, inputs, facts)
    score: Score
    if defer_score:
        score = LazyScore(lambda: score_ticket(ticket, settings, account_id=account_id, now=now))
    else:
        score = score_ticket(ticket, settings, account_id=account_id, now=now)
    return Candidate(
        ticket=ticket,
        board=board,
        eligibility=eligibility,
        score=score,
        pin_index=pin_index if facts.pinned else None,
        effective_score=effective_score,
        rerank_index=rerank_index,
    )
