"""``claim KEY``: a live read, one write transaction, a TTL and renewal (issue #25).

docs/interface.md, Claims. The steps are the ones listed under "Taking a claim":

1. resolve the site and the key (an alias resolves; a key stored on several sites is exit 21; a
   stored ticket the current config hides is never named: exit 20 ``hidden``);
2. read the ticket live with ``ticketctl get`` (``liveread``), outside any write transaction;
3. canonicalize a moved key (the single writer, ``ticketstore.write_ticket``, does it);
4. in one ``BEGIN IMMEDIATE`` transaction: store the fresh ticket, evaluate the rules at ``now``
   with the live claim, skip and hidden state, let the claim row (unique per ticket) decide, write
   or renew it and log it;
5. a busy store after its timeout retries steps 2 to 4 once, then exits 12 ``unavailable``,
   reason ``contended``.

A refusal after step 4 began still commits the fresh read (a hidden read leaves its tombstone, a
``get`` that found nothing sets ``gone_at``), then exits 20; a claim row is written only by a
success. ``--dry-run`` runs the same code and rolls the transaction back.

TODO(#30): the ``post-claim`` outbox event (a new claim, or a renewal that adds a label) is
enqueued in this transaction, next to the ``claim`` log record.
TODO(#27): ``next --claim`` calls the same ``claims`` functions with the full rule set.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from . import claims, liveread, logs, manual, readview, render, ticketout, ticketstore
from .cli import Context, Outcome
from .exitcodes import TqError
from .model import load_ticket
from .store import DEFAULT_BUSY_TIMEOUT_MS, Store, Tx

BUSY_TIMEOUT_MS = DEFAULT_BUSY_TIMEOUT_MS
TITLE_CHARS = 80


def _now() -> datetime:
    return datetime.now(UTC)


def _refused(reason: str, message: str, key: str) -> TqError:
    return TqError("refused", message, reason=reason, details={"key": key})


def _hidden(key: str) -> TqError:
    return _refused("hidden", f"{key} is hidden", key)


def _is_stub(fetched: dict[str, Any]) -> bool:
    incomplete = fetched.get("incomplete")
    return fetched.get("stub") is True or (isinstance(incomplete, list) and "ticket" in incomplete)


def _locate(conn: Any, ctx: Context, site: str | None, key: str) -> tuple[str, str] | None:
    """The one stored ticket the argument names, or None when the store holds none.

    A candidate the current config hides is dropped before anything is said about it; when no
    candidate is left the ticket is hidden.
    """
    found = manual._find_ticket(conn, site, key)
    if not found:
        return None
    visible = [f for f in found if not claims.is_hidden(conn, ctx, *f)]
    if not visible:
        raise _hidden(key)
    return manual._one(key, visible)


class _Taken:
    """What one attempt produced: the output, or the refusal to raise once the commit is done."""

    def __init__(self, data: dict[str, Any] | None, refusal: TqError | None) -> None:
        self.data = data
        self.refusal = refusal


def _attempt(ctx: Context, ttl_s: int | None) -> _Taken:
    args = ctx.args
    holder: str | None = args.holder
    with Store.open(now=_now(), busy_timeout_ms=BUSY_TIMEOUT_MS) as store:
        manual._sweep_first(ctx, store, store.now)
        site, key = manual._split(args.key, ctx)
        with store.read() as conn:
            found = _locate(conn, ctx, site, key)
        if found is not None:
            live_site, live_key = found
        else:
            live_site, live_key = manual._live_site(ctx, site), key
        issued = _now()  # ticketstore's read_at is when the read was issued
        fetched: dict[str, Any] | None
        try:
            fetched = liveread.get_ticket(ctx.cfg, live_site, live_key)
        except TqError as err:
            if err.code != "not_found" or found is None:
                raise  # a key nothing stores: exit 10; any other failure: exit 12
            fetched = None  # a stored ticket the ticket system no longer has: gone
        else:
            manual._check_fetched(fetched, live_site, live_key)
            if found is None and _is_stub(fetched):
                # a stub verified nothing: no claim on a ticket whose state was never read
                raise TqError(
                    "lower_failed",
                    f"ticketctl could not read {live_key}: nothing is stored for it, so it "
                    "cannot be claimed",
                    details={"key": live_key},
                )
        store.now = _now()  # the read can take minutes; the transaction takes its own reading

        def work(tx: Tx) -> dict[str, Any]:
            return _transaction(
                tx, ctx, issued=issued, fetched=fetched, site=live_site, key=live_key,
                holder=holder, ttl_s=ttl_s,
            )  # fmt: skip

        result = manual._transact(ctx, store, work)
    return _Taken(result.get("data"), result.get("refusal"))


def _transaction(
    tx: Tx,
    ctx: Context,
    *,
    issued: datetime,
    fetched: dict[str, Any] | None,
    site: str,
    key: str,
    holder: str | None,
    ttl_s: int | None,
) -> dict[str, Any]:
    args = ctx.args
    conn = tx.conn
    # The write lock can be waited for: every time below counts from the lock being held (the
    # TTL is never shortened by the wait). ``issued`` stays the time the read was issued.
    now = tx.store.now = _now()
    if ctx.dry_run:
        manual._sweep(tx, ctx, now)
    if fetched is None:
        ticketstore.mark_gone(tx, site, key, read_at=issued)
        return {"refusal": _refused("gone", f"{key} no longer exists", key)}
    written = ticketstore.write_ticket(
        tx,
        fetched,
        read_at=issued,
        hidden=manual._hidden(ctx),
        requested_key=fetched.get("requested_key"),
    )
    t_site, t_key = written.site, written.key
    board = claims.owner_board(conn, ctx, t_site, t_key)
    ticket = load_ticket(conn, t_site, t_key)
    assert ticket is not None
    existing = claims.get(conn, t_site, t_key)
    live_existing = existing if existing is not None and existing.live(now) else None
    eligibility = claims.evaluate_named(
        conn, ctx, ticket, now, claimed=live_existing is not None, board=board
    )
    renewal = live_existing is not None and live_existing.held_by(holder)
    refusal = _refusal(eligibility, live_existing, renewal, key, t_key, bool(args.renew))
    labels: list[str] = []
    use_ttl = 0
    previous: claims.ClaimRecord | None = None
    if refusal is None:  # everything that can raise comes before any log line is written
        if renewal:
            assert live_existing is not None
            claims.require_readable_labels(live_existing)
            labels = claims.merge_labels(live_existing.labels, args.label)
            use_ttl = ttl_s if ttl_s is not None else live_existing.ttl_s
            previous = live_existing
        else:
            labels = claims.merge_labels([], args.label)
            use_ttl = ttl_s if ttl_s is not None else claims.default_ttl_s(ctx)
    if not ctx.dry_run:
        for ended in written.ended_claims:
            claims.log_release(tx, ctx, ended, board)
    if refusal is not None:
        return {"refusal": refusal}
    if not renewal and existing is not None and not ctx.dry_run:
        claims.end_lapsed(tx, ctx, existing, board)  # a lapsed claim ends, then a new one starts
    row = claims.write(
        tx, site=t_site, key=t_key, holder=holder, labels=labels, now=now, ttl_s=use_ttl,
        previous=previous,
    )  # fmt: skip
    if not ctx.dry_run:
        tx.append_log(
            logs.LogFile.from_config(ctx.cfg),
            {
                "event": "claim",
                "actor": ctx.actor,
                "actor_source": ctx.actor_source,
                "decision_ids": list(ctx.decision_ids),
                "key": t_key,
                "site": t_site,
                "requested_keys": ticketstore.requested_keys(conn, t_site, t_key),
                "labels": list(row.labels),
                "board": board,
                "holder": holder,
                "renewed": renewal,
                "expires_at": row.expires_at,
            },
        )
    return {"data": _output(conn, ctx, now, t_site, t_key, eligibility, renewal)}


def _refusal(
    eligibility: Any,
    live_existing: claims.ClaimRecord | None,
    renewal: bool,
    key: str,
    t_key: str,
    renew_only: bool,
) -> TqError | None:
    """The refusal of a claim on the fresh ticket, or None (a hidden ticket first of all)."""
    if claims.first_hard_failure(eligibility, ("hidden",)) is not None:
        return _hidden(key)  # before anything else is decided or described
    if renew_only and not renewal:
        reason = "claimed" if live_existing is not None else "not_held"
        message = (
            f"{t_key} is claimed by another holder"
            if reason == "claimed"
            else f"{t_key} is not held by this holder"
        )
        return _refused(reason, message, t_key)
    failing = claims.first_hard_failure(
        eligibility, ("gone", "hidden") if renewal else tuple(claims.HARD)
    )
    if failing is not None:
        return _refused(failing, f"{t_key} cannot be claimed: it is {failing}", t_key)
    return None


def _warnings(ctx: Context, eligibility: Any, key: str, renewal: bool) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [
        {
            "code": "soft_rule_overridden",
            "rule": rule,
            "key": key,
            "message": f"the {rule} rule does not pass; naming the ticket overrides it",
        }
        for rule in eligibility.overridden
    ]
    if renewal:  # a holder's renewal survives these, with a warning
        for rule, code in (("done", "ticket_done"), ("skipped", "ticket_skipped")):
            if eligibility.verdicts[rule].result != "pass":
                out.append({"code": code, "key": key, "message": f"the ticket is {rule}"})
    return out


def _output(
    conn: Any,
    ctx: Context,
    now: datetime,
    site: str,
    key: str,
    eligibility: Any,
    renewal: bool,
) -> dict[str, Any]:
    view = readview.load(conn, ctx, now, [], extra=[(site, key)])
    ranked = view.find(site, key)
    assert ranked is not None
    joined = view.of(ranked)
    claim = ticketout.claim_object(conn, view, ranked, joined)
    assert claim is not None
    warnings = _warnings(ctx, eligibility, key, renewal)
    if renewal and claim["ticket_state"] == "reassigned":
        warnings.append(
            {"code": "reassigned", "key": key, "message": "the ticket is assigned to someone else"}
        )
    ticket = ticketout.ticket_object(conn, ctx, view, ranked)
    # the overridden rules are reported once, at the top level (the named claim's own wording)
    inner = [w for w in ticket.get("warnings", []) if w.get("code") != "soft_rule_overridden"]
    if "warnings" in ticket:
        ticket["warnings"] = inner  # an empty list stays: the schema requires the key
    return {
        "ticket": ticket,
        "claim": claim,
        "renewed": renewal,
        "warnings": warnings,
        "complete": True,
        "errors": [],
        "dry_run": ctx.dry_run,
    }


def claim(ctx: Context) -> Outcome:
    args = ctx.args
    ttl_s = claims.requested_ttl_s(ctx, args.ttl)  # a bad --ttl exits 2 before any read
    if args.renew and args.holder is None:
        raise _refused(
            "not_held", "--renew needs a holder: a caller without one holds nothing", args.key
        )
    taken: _Taken | None = None
    for attempt in (1, 2):
        try:
            taken = _attempt(ctx, ttl_s)
            break
        except TqError as err:
            if attempt == 1 and err.code == "unavailable" and err.reason == "contended":
                continue  # SQLITE_BUSY after the timeout: steps 2 to 4 once more
            raise
    assert taken is not None
    if taken.refusal is not None:
        raise taken.refusal
    data = taken.data
    assert data is not None
    c = data["claim"]
    title = data["ticket"].get("title")
    verb = "renew" if data["renewed"] else "claim"
    if not ctx.dry_run:
        verb = "renewed" if data["renewed"] else "claimed"
    line = f"{verb} {c['key']}"
    if isinstance(title, str) and title:
        line += f" {render.sanitize_line(title, max_chars=TITLE_CHARS)}"
    line += f" until {c['expires_at']}"
    if ctx.dry_run:
        line = f"dry run: would {line}"
    return Outcome(data=data, text=render.sanitize_line(line) + "\n")
