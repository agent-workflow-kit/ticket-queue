"""Choosing the candidates of a re-rank and applying a stored result (docs/interface.md, Re-rank).

Pure functions over the evaluated ``ordering.Candidate`` list of ONE board (hidden tickets are not
in it: ``readview.load`` drops them first, so they can neither be given to the model nor move a
position or a count, #95).

``select`` is "Candidates given": the board's eligible, unpinned tickets by deterministic score,
the top ``top_n``. A key held at more than one site among them is ambiguous (documents carry no
site): it is left out of the selection and never covered by a result.

``apply_result`` is the five steps of "Applying a result":

1. covered tickets are the result's keys that the board still owns, that pass every rule and are
   not pinned (the selection pool, ambiguous keys removed);
2. the slots are the covered tickets' current deterministic scores, highest first;
3. the covered tickets, in result order (``ranking``, then ``excluded`` in deterministic order),
   take the slots in order: slot ``i`` is the effective score and ``i`` the result index;
4. the sort key is ``ordering``'s (effective score, result index with uncovered last, ...);
5. a dropped ticket's slot disappears (it is not covered), a new ticket keeps its score.

An expired result applies to nobody. ``references`` gives the per-ticket ``rerank`` object
(``defs.json#/rerank_ref``) for every ticket the result names, covered or not.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal

from ..ordering import Candidate, deterministic_key
from .input_doc import is_key
from .results import Stored

Ident = tuple[str, str]


@dataclass(frozen=True)
class Applied:
    # (site, key) -> (effective score, result index) of each covered ticket
    effective: dict[Ident, tuple[Decimal, int]]


@dataclass(frozen=True)
class Ref:
    """``rerank_ref``: the result's say about one ticket."""

    applied: bool
    position: int | None  # 1-based index in ``ranking``; None when excluded
    excluded: bool
    reason: str


def pool(candidates: Sequence[Candidate]) -> list[Candidate]:
    """The board's eligible, unpinned tickets with an unambiguous key, in deterministic order."""
    eligible = [
        c for c in candidates if c.positioned and c.pin_index is None and is_key(c.ticket.key)
    ]
    sites: dict[str, set[str]] = {}
    for c in eligible:
        sites.setdefault(c.ticket.key, set()).add(c.ticket.site)
    unique = [c for c in eligible if len(sites[c.ticket.key]) == 1]
    return sorted(unique, key=deterministic_key)


def select(candidates: Sequence[Candidate], top_n: int) -> list[Candidate]:
    """The candidates a re-rank is given: the first ``top_n`` of the ``pool``."""
    return pool(candidates)[:top_n]


def apply_result(result: Stored, candidates: Sequence[Candidate], now: datetime) -> Applied:
    if result.expired(now):
        return Applied({})
    by_key = {c.ticket.key: c for c in pool(candidates)}
    ranked = [by_key[e.key] for e in result.ranking if e.key in by_key]
    excluded = sorted(
        (by_key[e.key] for e in result.excluded if e.key in by_key), key=deterministic_key
    )
    covered = [*ranked, *excluded]
    slots = sorted((c.score.total for c in covered), reverse=True)
    return Applied(
        {
            (c.ticket.site, c.ticket.key): (slot, index)
            for index, (c, slot) in enumerate(zip(covered, slots, strict=True))
        }
    )


def with_result(candidate: Candidate, applied: Applied | None) -> Candidate:
    """``candidate`` with its slot score and result index, or unchanged when not covered."""
    if applied is None:
        return candidate
    found = applied.effective.get((candidate.ticket.site, candidate.ticket.key))
    if found is None:
        return candidate
    return replace(candidate, effective_score=found[0], rerank_index=found[1])


def references(result: Stored, candidates: Sequence[Candidate], now: datetime) -> dict[Ident, Ref]:
    """A ``Ref`` for each ticket of the board that the result names (``applied``: it is covered)."""
    applied = apply_result(result, candidates, now)
    names: dict[str, Ref] = {}
    for position, e in enumerate(result.ranking, start=1):
        names[e.key] = Ref(False, position, False, e.reason)
    for e in result.excluded:
        names[e.key] = Ref(False, None, True, e.reason)
    sites: dict[str, set[Ident]] = {}
    for c in candidates:
        sites.setdefault(c.ticket.key, set()).add((c.ticket.site, c.ticket.key))
    for c in pool(candidates):  # a pool ticket is the one a key names, whatever else holds it
        sites[c.ticket.key] = {(c.ticket.site, c.ticket.key)}
    out: dict[Ident, Ref] = {}
    for key, ref in names.items():
        idents = sites.get(key, set())
        if len(idents) != 1:  # not owned, or ambiguous
            continue
        ident = next(iter(idents))
        out[ident] = replace(ref, applied=ident in applied.effective)
    return out
