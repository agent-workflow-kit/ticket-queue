"""``next --claim``: scan candidates in order, read each live, claim the first to pass (#27).

docs/interface.md, ``next`` and Claims. ``cmd_next`` hands over the candidate list (the order of
``ordering.rank`` after the query filter, fixed at the start of the command); this module walks it:

- the candidates are read live with ``ticketctl get``, in batches of up to ``BATCH`` consecutive
  candidates of one site, outside any write transaction; every candidate examined counts toward
  ``claim.scan_limit``, and a batch never reads past the limit;
- each candidate then gets one ``BEGIN IMMEDIATE`` transaction (the same one ``claim KEY`` uses):
  the fresh read is stored through the single writer, the rules are evaluated on it with every rule
  (``claims.evaluate_named`` with ``named_claim=False``), and the first candidate that passes gets
  its claim row (``claims.record``) in that transaction. A candidate that fails commits its read
  and is listed in ``passed_over`` with the failing rule's name, ``gone`` or ``read_failed``;
- a hidden ticket is reported as ``hidden`` before any other rule is looked at, with no aliases;
- a busy store after its timeout re-reads that candidate and retries once, then exits 12
  ``unavailable``, reason ``contended``; a ``get`` that settles nothing exits 12 ``lower_failed``.

``--dry-run`` runs the same code and rolls every transaction back.

TODO(#30): the ``post-claim`` outbox event is enqueued by ``claims.record``.
TODO(#34): a stored re-rank result changes the candidate order in ``readview``, not here.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from . import claims, departures, liveread, manual, readview, ticketout, ticketstore
from .cli import Context
from .exitcodes import TqError
from .model import load_ticket
from .rules import RULES
from .store import Store, Tx

BATCH = 10  # most candidates of one site read by one ``get``

Fetched = tuple[str, tuple[dict[str, Any], str | None] | None]


@dataclass(frozen=True)
class Candidate:
    site: str
    key: str
    requested_keys: tuple[str, ...]


@dataclass
class Scan:
    passed_over: list[dict[str, Any]] = field(default_factory=list)
    examined: int = 0
    claimed: dict[str, Any] | None = None  # {"ticket", "claim", "boards", "states"} once claimed


def _now() -> datetime:
    return datetime.now(UTC)


def _passed(cand: Candidate, key: str, requested: Sequence[str], reason: str) -> dict[str, Any]:
    return {
        "key": key,
        "site": cand.site,
        "requested_keys": list(requested),
        "outcome": "claim_skipped",
        "reason": reason,
    }


def _failing_rule(eligibility: Any) -> str:
    """The first rule, in table order, that blocks (hidden before all others)."""
    if claims.first_hard_failure(eligibility, ("hidden",)) is not None:
        return "hidden"
    for rule in RULES:
        verdict = eligibility.verdicts[rule]
        if verdict.result != "pass" and not verdict.overridden_by_pin:
            return rule
    raise AssertionError("an ineligible ticket has a blocking rule")


def _examine(
    tx: Tx,
    ctx: Context,
    cand: Candidate,
    fetched: Fetched,
    *,
    issued: datetime,
    names: list[str],
    ttl_s: int | None,
) -> dict[str, Any]:
    """One candidate's transaction: ``{"passed": entry}`` or ``{"claimed": {...}}``."""
    conn = tx.conn
    # The write lock can be waited for: every time below counts from the lock being held.
    now = tx.store.now = _now()
    if ctx.dry_run:
        manual._sweep(tx, ctx, now)
    kind, payload = fetched
    if kind == departures.UNCHECKED:  # nothing was verified, nothing is stored
        return {"passed": _passed(cand, cand.key, cand.requested_keys, "read_failed")}
    if kind == departures.GONE:
        ticketstore.mark_gone(tx, cand.site, cand.key, read_at=issued)
        found = ticketstore.requested_keys(conn, cand.site, cand.key)
        return {"passed": _passed(cand, cand.key, found, "gone")}
    assert payload is not None
    raw, requested = payload
    written = ticketstore.write_ticket(
        tx,
        raw,
        read_at=issued,
        hidden=manual._hidden(ctx),
        requested_key=requested,
    )
    site, key = written.site, written.key
    board = claims.owner_board(conn, ctx, site, key)
    if not ctx.dry_run:
        for ended in written.ended_claims:
            claims.log_release(tx, ctx, ended, board)
    ticket = load_ticket(conn, site, key)
    assert ticket is not None
    existing = claims.get(conn, site, key)
    live_existing = existing if existing is not None and existing.live(now) else None
    eligibility = claims.evaluate_named(
        conn,
        ctx,
        ticket,
        now,
        claimed=live_existing is not None,
        board=board,
        named_claim=False,
        pinned=board is not None and claims.pin_live(conn, site, key, now),
    )
    if not eligibility.eligible:
        reason = _failing_rule(eligibility)
        aliases = [] if reason == "hidden" else ticketstore.requested_keys(conn, site, key)
        return {"passed": _passed(cand, key, aliases, reason)}
    labels = claims.merge_labels([], ctx.args.label)
    ttl = ttl_s if ttl_s is not None else claims.default_ttl_s(ctx)
    claims.record(
        tx, ctx, site=site, key=key, board=board, holder=ctx.args.holder, labels=labels, now=now,
        ttl_s=ttl, existing=existing, previous=None,
    )  # fmt: skip
    view = readview.load(conn, ctx, now, names, extra=[(site, key)])
    ranked = view.find(site, key)
    assert ranked is not None
    claim = ticketout.claim_object(conn, view, ranked, view.of(ranked))
    assert claim is not None
    return {
        "claimed": {
            "ticket": ticketout.ticket_object(conn, ctx, view, ranked),
            "claim": claim,
            "states": ticketout.board_states(conn, ctx, view, names),
        }
    }


def _attempt(
    store: Store,
    ctx: Context,
    cand: Candidate,
    fetched: Fetched,
    issued: datetime,
    names: list[str],
    ttl_s: int | None,
) -> dict[str, Any]:
    def work(tx: Tx) -> dict[str, Any]:
        return _examine(tx, ctx, cand, fetched, issued=issued, names=names, ttl_s=ttl_s)

    return manual._transact(ctx, store, work)


def _read(ctx: Context, site: str, keys: Sequence[str]) -> tuple[datetime, dict[str, Fetched]]:
    issued = _now()  # ticketstore's read_at is when the read was issued
    return issued, liveread.get_batch(ctx.cfg, site, keys)


def scan(
    ctx: Context, store: Store, candidates: Sequence[Candidate], names: list[str], ttl_s: int | None
) -> Scan:
    """Examine ``candidates`` in order until one is claimed or ``claim.scan_limit`` is reached."""
    limit = ctx.cfg.claim.scan_limit
    out = Scan()
    todo = list(candidates[:limit])
    index = 0
    while index < len(todo):
        site = todo[index].site
        batch = [todo[index]]
        while (
            len(batch) < BATCH and index + len(batch) < len(todo)
            and todo[index + len(batch)].site == site
            and todo[index + len(batch)].key not in {c.key for c in batch}
        ):  # fmt: skip
            batch.append(todo[index + len(batch)])
        index += len(batch)
        issued, outcomes = _read(ctx, site, [c.key for c in batch])
        for cand in batch:
            fetched = outcomes.get(cand.key, (departures.UNCHECKED, None))
            out.examined += 1
            try:
                result = _attempt(store, ctx, cand, fetched, issued, names, ttl_s)
            except TqError as err:
                if err.code != "unavailable" or err.reason != "contended":
                    raise
                issued, again = _read(ctx, site, [cand.key])  # steps 2 to 4 once more
                result = _attempt(
                    store, ctx, cand, again.get(cand.key, (departures.UNCHECKED, None)), issued,
                    names, ttl_s,
                )  # fmt: skip
            if "claimed" in result:
                out.claimed = result["claimed"]
                return out
            out.passed_over.append(result["passed"])
    return out
