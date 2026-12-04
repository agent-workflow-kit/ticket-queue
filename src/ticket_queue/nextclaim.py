"""``next --claim``: scan candidates in order, read each live, claim the first to pass (#27).

docs/interface.md, ``next`` and Claims. ``cmd_next`` hands over the candidate list (the order of
``ordering.rank`` after the query filter, fixed at the start of the command); this module walks it:

- the candidates are read live with ``ticketctl get``, in batches of up to ``BATCH`` consecutive
  candidates of one site, outside any write transaction; every candidate examined counts toward
  ``claim.scan_limit``, and a batch never reads past the limit;
- after a pre-claim hook has run (it can take minutes) the rest of the batch is read again, so the
  hook is only asked about a ticket that passed a live read; one ``preclaim.Budget`` bounds the
  hook time of the whole command;
- each candidate then gets one ``BEGIN IMMEDIATE`` transaction (the same one ``claim KEY`` uses):
  the fresh read is stored through the single writer, the rules are evaluated on it with every rule
  (``claims.evaluate_named`` with ``named_claim=False``), and the first candidate that passes gets
  its claim row (``claims.record``) in that transaction. A candidate that fails commits its read
  and is listed in ``passed_over`` with the failing rule's name, ``gone`` or ``read_failed``;
- a hidden ticket is reported as ``hidden`` before any other rule is looked at, with no aliases;
- a busy store after its timeout re-reads that candidate and retries once, then exits 12
  ``unavailable``, reason ``contended``; a ``get`` that settles nothing exits 12 ``lower_failed``.

``--dry-run`` runs the same code and rolls every transaction back.

The ``post-claim`` outbox event is enqueued by ``claims.record``.
A stored re-rank result changes the candidate order in ``readview`` (never here): the scan takes
the list as given.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from . import claims, departures, liveread, manual, preclaim, readview, ticketout, ticketstore
from .cli import Context, hold_signals, release_signals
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
    unexamined: int = 0  # candidates left when the scan stopped (not counting duplicates)
    warnings: list[dict[str, Any]] = field(default_factory=list)  # pre_claim_failed, per entry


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
    gate: bool = False,
) -> dict[str, Any]:
    """One candidate's transaction: ``{"passed": entry}``, ``{"claimed": {...}}`` or, when the
    pre-claim hook still has to be asked, ``{"gate": {...}}`` (the read is committed, no claim)."""
    conn = tx.conn
    # The write lock can be waited for: every time below counts from the lock being held.
    now = tx.store.now = _now()
    if ctx.dry_run:
        manual._sweep(tx, ctx, now)
    kind, payload = fetched
    assert kind != departures.UNCHECKED  # ``scan`` settles an unchecked read without a lock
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
    if gate and not ctx.dry_run:
        return {
            "gate": {
                "site": site, "key": key, "board": board, "ttl_s": ttl,
                "requested_keys": ticketstore.requested_keys(conn, site, key),
            }
        }  # fmt: skip
    claims.record(
        tx, ctx, site=site, key=key, board=board, holder=ctx.args.holder, labels=labels, now=now,
        ttl_s=ttl, existing=existing, previous=None,
    )  # fmt: skip
    if not ctx.dry_run:
        hold_signals()  # the claim commits with this transaction: print it before a signal exits
    try:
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
    except BaseException:
        if not ctx.dry_run:
            release_signals()  # the transaction rolls back: a later signal may exit at once
        raise


def _attempt(
    store: Store,
    ctx: Context,
    cand: Candidate,
    fetched: Fetched,
    issued: datetime,
    names: list[str],
    ttl_s: int | None,
    gate: bool = False,
) -> dict[str, Any]:
    def work(tx: Tx) -> dict[str, Any]:
        return _examine(tx, ctx, cand, fetched, issued=issued, names=names, ttl_s=ttl_s, gate=gate)

    return manual._transact(ctx, store, work)


def _read(ctx: Context, site: str, keys: Sequence[str]) -> tuple[datetime, dict[str, Fetched]]:
    issued = _now()  # ticketstore's read_at is when the read was issued
    return issued, liveread.get_batch(ctx.cfg, site, keys)


def _passed_unread(cand: Candidate) -> dict[str, Any]:
    return _passed(cand, cand.key, cand.requested_keys, "read_failed")


def _settle(
    ctx: Context,
    store: Store,
    site: str,
    cand: Candidate,
    fetched: Fetched,
    issued: datetime,
    names: list[str],
    ttl_s: int | None,
    out: Scan,
    gate: bool,
) -> dict[str, Any] | None:
    """One candidate's transaction with the busy retry; None when the re-read settled nothing."""
    try:
        return _attempt(store, ctx, cand, fetched, issued, names, ttl_s, gate)
    except TqError as err:
        if err.code != "unavailable" or err.reason != "contended":
            raise
    issued, again = _read(ctx, site, [cand.key])  # steps 2 to 4 once more
    again_fetched = again.get(cand.key, (departures.UNCHECKED, None))
    if again_fetched[0] == departures.UNCHECKED:
        out.passed_over.append(_passed_unread(cand))
        return None
    return _attempt(store, ctx, cand, again_fetched, issued, names, ttl_s, gate)


def _ask_hook(
    ctx: Context,
    store: Store,
    site: str,
    cand: Candidate,
    fetched: Fetched,
    issued: datetime,
    gate: dict[str, Any],
    names: list[str],
    ttl_s: int | None,
    out: Scan,
    budget: preclaim.Budget,
) -> dict[str, Any] | None:
    """Run the pre-claim hook with no transaction open; a veto passes the ticket over, anything
    else re-reads it and re-validates it in a new transaction (the hook never decides alone).
    The hook's failure warnings are kept only when that transaction claims the ticket."""
    if budget.exhausted():  # no hook runs and no time passed: the read just made is still live
        verdict = preclaim.exhausted_verdict(gate["key"])
    else:
        verdict = preclaim.check(
            ctx.cfg, site=gate["site"], key=gate["key"], board=gate["board"],
            holder=ctx.args.holder, ttl_s=gate["ttl_s"], budget=budget,
        )  # fmt: skip
        if verdict.vetoed:
            return {
                "passed": _passed(cand, gate["key"], gate["requested_keys"], "pre_claim_vetoed")
            }
        issued, again = _read(ctx, site, [cand.key])
        fetched = again.get(cand.key, (departures.UNCHECKED, None))
        if fetched[0] == departures.UNCHECKED:
            out.passed_over.append(_passed_unread(cand))
            return None
    result = _settle(ctx, store, site, cand, fetched, issued, names, ttl_s, out, False)
    if result is not None and "claimed" in result:
        out.warnings.extend(verdict.warnings)
    return result


def scan(
    ctx: Context, store: Store, candidates: Sequence[Candidate], names: list[str], ttl_s: int | None
) -> Scan:
    """Examine ``candidates`` in order until one is claimed or ``claim.scan_limit`` is reached.

    A ticket that moved can be listed under its old and its new key: once a canonical
    ``(site, key)`` was examined, a later candidate resolving to it is skipped without a read (its
    own key already seen) or without an examination (its read answered with the seen ticket), and
    it is charged no scan-limit slot.
    """
    limit = ctx.cfg.claim.scan_limit
    gate = preclaim.wanted(ctx.cfg)
    out = Scan()
    budget = preclaim.Budget()
    seen: set[tuple[str, str]] = set()
    index = 0
    while index < len(candidates) and out.examined < limit:
        site = candidates[index].site
        batch: list[Candidate] = []
        room = min(BATCH, limit - out.examined)
        while index < len(candidates) and len(batch) < room and candidates[index].site == site:
            cand = candidates[index]
            if cand.key in {c.key for c in batch}:
                break
            index += 1
            if (site, cand.key) not in seen:
                batch.append(cand)
        if not batch:
            continue
        issued, outcomes = _read(ctx, site, [c.key for c in batch])
        pending = list(batch)
        while pending:
            cand = pending.pop(0)
            fetched = outcomes.get(cand.key, (departures.UNCHECKED, None))
            canonical = (site, cand.key)
            if fetched[0] == departures.TICKET and fetched[1] is not None:
                canonical = (site, str(fetched[1][0]["key"]))
            if canonical in seen:
                continue  # the same ticket under another key: examined already
            out.examined += 1
            seen.add(canonical)
            if fetched[0] == departures.UNCHECKED:  # nothing verified, nothing stored: no lock
                out.passed_over.append(_passed_unread(cand))
                continue
            result = _settle(ctx, store, site, cand, fetched, issued, names, ttl_s, out, gate)
            reread = unread = False
            if result is not None and "gate" in result:
                # the hook can run for minutes: the rest of the batch was read before it, so it is
                # read again and the hook only ever runs for a ticket that passed a live read
                ran = budget.runs
                result = _ask_hook(
                    ctx, store, site, cand, fetched, issued, result["gate"], names, ttl_s, out,
                    budget,
                )  # fmt: skip
                reread = budget.runs != ran and bool(pending)
                if reread and not (result is not None and "claimed" in result):
                    try:
                        issued, outcomes = _read(ctx, site, [c.key for c in pending])
                    except TqError:  # the vetoes and pass-overs so far stay: the rest is unread
                        unread = True
            if result is not None and "claimed" in result:
                out.claimed = result["claimed"]
                return out
            if result is not None:
                out.passed_over.append(result["passed"])
            if unread:
                for rest in pending:
                    if (site, rest.key) not in seen:
                        out.examined += 1
                        seen.add((site, rest.key))
                        out.passed_over.append(_passed_unread(rest))
                return _finish(out, candidates, index, seen)
    return _finish(out, candidates, index, seen)


def _finish(
    out: Scan, candidates: Sequence[Candidate], index: int, seen: set[tuple[str, str]]
) -> Scan:
    out.unexamined = sum(1 for c in candidates[index:] if (c.site, c.key) not in seen)
    return out
