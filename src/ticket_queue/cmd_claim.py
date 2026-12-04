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

``next --claim`` (``nextclaim``) shares ``claims.evaluate_named`` and ``claims.record``.
The ``post-claim`` outbox event (a new claim, or a renewal that adds a label) is enqueued in
``claims.record``, next to the ``claim`` log record.
"""

from __future__ import annotations

import copy
import dataclasses
from datetime import UTC, datetime
from typing import Any

from . import claims, liveread, manual, preclaim, readview, render, ticketout, ticketstore
from .cli import Context, Outcome, hold_signals, release_signals, signal_pending
from .exitcodes import EXIT_OK, TqError, envelope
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

    def __init__(
        self,
        data: dict[str, Any] | None,
        refusal: TqError | None,
        gate: dict[str, Any] | None = None,
    ) -> None:
        self.data = data
        self.refusal = refusal
        self.gate = gate  # an eligible NEW claim waiting for the pre-claim hook (nothing written)


def _attempt(ctx: Context, ttl_s: int | None, *, cleared: bool = False) -> _Taken:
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
                holder=holder, ttl_s=ttl_s, gate=preclaim.wanted(ctx.cfg) and not cleared,
            )  # fmt: skip

        result = manual._transact(ctx, store, work)
    return _Taken(result.get("data"), result.get("refusal"), result.get("gate"))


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
    gate: bool = False,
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
    if gate and not renewal and not ctx.dry_run:
        # An eligible new claim: commit the read, write no claim and let the caller run the
        # pre-claim hook with no transaction open; the claim is then re-validated in a new one.
        return {"gate": {"site": t_site, "key": t_key, "board": board, "ttl_s": use_ttl}}
    claims.record(
        tx, ctx, site=t_site, key=t_key, board=board, holder=holder, labels=labels, now=now,
        ttl_s=use_ttl, existing=existing, previous=previous,
    )  # fmt: skip
    if not ctx.dry_run:
        hold_signals()  # the claim commits with this transaction: print it before a signal exits
    try:
        return {"data": _output(conn, ctx, now, t_site, t_key, eligibility, renewal)}
    except BaseException:
        if not ctx.dry_run:
            release_signals()  # the transaction rolls back: a later signal may exit at once
        raise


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


def _run_one(ctx: Context) -> dict[str, Any]:
    """One key: the claim output, or the refusal or failure as a ``TqError`` (steps 1 to 5)."""
    args = ctx.args
    ttl_s = claims.requested_ttl_s(ctx, args.ttl)  # a bad --ttl exits 2 before any read
    if args.renew and args.holder is None:
        raise _refused(
            "not_held", "--renew needs a holder: a caller without one holds nothing", args.key
        )
    taken = _retrying(ctx, ttl_s, cleared=False)
    warnings: list[dict[str, Any]] = []
    if taken.gate is not None:
        gate = taken.gate
        verdict = preclaim.check(
            ctx.cfg, site=gate["site"], key=gate["key"], board=gate["board"],
            holder=ctx.args.holder, ttl_s=gate["ttl_s"], budget=preclaim.Budget(),
        )  # fmt: skip
        warnings = verdict.warnings
        if verdict.vetoed:
            raise _with_notes(_vetoed(gate["key"], verdict.reason), warnings)
        try:
            # steps 2 to 4 again: a fresh read, every rule re-checked (a moved key now resolves to
            # its new canonical key, which the hook was not asked about)
            taken = _retrying(ctx, ttl_s, cleared=True)
        except TqError as err:
            raise _with_notes(err, warnings) from err
    if taken.refusal is not None:
        raise _with_notes(taken.refusal, warnings)
    assert taken.data is not None
    taken.data["warnings"] = [*taken.data["warnings"], *warnings]
    return taken.data


def _with_notes(err: TqError, warnings: list[dict[str, Any]]) -> TqError:
    """The failed hook entries ran before the refusal: they are still told on stderr."""
    err.notes = [w["message"] for w in warnings if w.get("code") == "pre_claim_failed"]
    return err


def _retrying(ctx: Context, ttl_s: int | None, *, cleared: bool) -> _Taken:
    for attempt in (1, 2):
        try:
            return _attempt(ctx, ttl_s, cleared=cleared)
        except TqError as err:
            if attempt == 1 and err.code == "unavailable" and err.reason == "contended":
                continue  # SQLITE_BUSY after the timeout: steps 2 to 4 once more
            raise
    raise AssertionError("unreachable")


def _vetoed(key: str, reason: str | None) -> TqError:
    message = f"{key} was vetoed by the pre-claim hook"
    if reason:
        message += f": {reason}"
    return TqError(
        "vetoed",
        message,
        reason="pre_claim",
        details={"key": key, "hook": "pre-claim", "hook_reason": reason},
    )


def _line(ctx: Context, data: dict[str, Any]) -> str:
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
    return render.sanitize_line(line)


def _for_key(ctx: Context, key: str) -> Context:
    args = copy.copy(ctx.args)
    args.key = key
    return dataclasses.replace(ctx, args=args)


def _batch(ctx: Context) -> Outcome:
    """``claim KEY KEY... --renew``: each distinct key in its own transaction, in input order.

    A key fails exactly as ``claim KEY --renew`` would (the same error body); a failure neither
    undoes an earlier key nor stops a later one. Exit 0 when all succeeded, else 12 with this
    output. Once a key has committed, a held signal lets the key in flight finish and ends the
    run after it; an ``internal`` error (a ``TqError`` or any other exception) ends the run after
    that key. Either way the keys so far are printed (``complete`` false).
    """
    keys = list(dict.fromkeys(ctx.args.keys))
    claims.requested_ttl_s(ctx, ctx.args.ttl)  # a bad --ttl exits 2 before any read
    results: list[dict[str, Any]] = []
    lines: list[str] = []
    for key in keys:
        one = _for_key(ctx, key)
        stop = False
        try:
            data = _run_one(one)
        except Exception as exc:  # a late failure must not drop the keys already committed
            err = exc if isinstance(exc, TqError) else TqError("internal", _internal_message(exc))
            body = envelope(err)["error"]
            results.append({"key": key, "ok": False, "error": body})
            lines.append(render.sanitize_line(f"failed {key}: {_describe(body)}"))
            stop = err.code == "internal"
        else:
            results.append({"key": key, "ok": True, "result": data})
            lines.append(_line(one, data))
            if not ctx.dry_run:
                # the key committed: no later failure may raise a signal held meanwhile
                hold_signals(sticky=True)
        if stop or signal_pending():
            break
    failed = [r["key"] for r in results if not r["ok"]]
    complete = len(results) == len(keys)
    errors: list[dict[str, Any]] = []
    if failed:
        errors.append(
            {
                "code": "partial_results",
                "message": f"{len(failed)} of {len(keys)} renewals failed",
                "reason": None,
                "details": {"failed": failed},
            }
        )
    data = {
        "results": results,
        "succeeded": len(results) - len(failed),
        "failed": len(failed),
        "warnings": [],
        "complete": complete,
        "errors": errors,
        "dry_run": ctx.dry_run,
    }
    code = EXIT_OK if complete and not failed else 12
    return Outcome(exit_code=code, data=data, text="\n".join(lines) + "\n")


def _internal_message(exc: Exception) -> str:
    return f"internal error ({type(exc).__name__})"


def _describe(body: dict[str, Any]) -> str:
    code = body["code"] if body["reason"] is None else f"{body['code']}/{body['reason']}"
    return f"{code}: {body['message']}"


def claim(ctx: Context) -> Outcome:
    if len(ctx.args.keys) > 1:
        return _batch(ctx)
    data = _run_one(ctx)
    notes = [w["message"] for w in data["warnings"] if w.get("code") == "pre_claim_failed"]
    return Outcome(data=data, text=_line(ctx, data) + "\n", notes=notes)
