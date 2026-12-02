"""``release KEY``: end a claim, count a failure, create the auto skip (issue #26).

docs/interface.md, Claims (Release) and Skips. One ``BEGIN IMMEDIATE`` transaction holds everything
a release changes: the claim row, the ticket's failure counter, the auto skip and their log records,
with ``now`` read inside the lock, so of any number of racing releases and claims exactly one ends
a given claim and a failure is counted exactly once. ``release`` makes no live read and never
writes to the ticket system. ``--dry-run`` runs the same code and rolls the transaction back.

The ``--force`` human-only test runs in ``cli._run`` before this handler; here ``forced`` is true
only when the override was needed (the claim's holder differs from ``--holder``).

The TUI's ``U`` sets ``args.expect_claim`` (the holder and labels its dialog showed) in process,
never from the command line: a different live claim in this transaction is refused
(``holder_mismatch``).

The ``post-release`` outbox event (in ``claims.log_release``), then ``post-auto-skip`` with
``caused_by`` the first, are enqueued in this transaction in ``_log``, right after the ``release``
and ``auto_skip`` log records (the last step before the commit, after every database write).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from . import claims, identity, logs, manual, outbox, render, ticketstore
from .cli import Context, Outcome
from .exitcodes import TqError
from .store import DEFAULT_BUSY_TIMEOUT_MS, Store, Tx, format_ts

BUSY_TIMEOUT_MS = DEFAULT_BUSY_TIMEOUT_MS


def _now() -> datetime:
    return datetime.now(UTC)


def _failures(conn: Any, site: str, key: str) -> int:
    row = conn.execute(
        "SELECT consecutive_failures FROM ticket_state WHERE site = ? AND key = ?", (site, key)
    ).fetchone()
    return int(row[0]) if row else 0


def _unchanged(
    conn: Any, ctx: Context, site: str | None, key: str, *, count: int = 0, named: bool = True
) -> dict[str, Any]:
    return {
        "key": key,
        "site": site,
        "requested_keys": ticketstore.requested_keys(conn, site, key) if site and named else [],
        "released": False,
        "unchanged": True,
        "failed": False,
        "forced": False,
        "consecutive_failures": count,
        "auto_skip": None,
        "warnings": [],
        "dry_run": ctx.dry_run,
    }


def _unclaimed(conn: Any, ctx: Context, site: str | None, key: str) -> dict[str, Any]:
    """The result for an argument that names no claim.

    The one visible stored ticket the argument names reports its stored failure count (and, with a
    site given, its canonical key and aliases). A hidden, missing or ambiguous one is echoed as
    given with no aliases and a count of 0, so the output is no oracle for what the config hides.
    """
    tickets = manual._find_ticket(conn, site, key)
    if len(tickets) == 1 and not claims.is_hidden(conn, ctx, *tickets[0]):
        t_site, t_key = tickets[0]
        return _unchanged(
            conn, ctx, site, t_key if site else key, count=_failures(conn, t_site, t_key)
        )
    return _unchanged(conn, ctx, site, key, named=False)


def _locate(conn: Any, ctx: Context, site: str | None, key: str) -> tuple[str, str] | None:
    """The one ``(site, key)`` holding a claim row the argument names, None when there is none.

    A hidden ticket's claim can still be released (nothing is described), but a hidden candidate
    is never counted or named: with several candidates only the visible ones count, two or more
    are ambiguous, one is released and none is a claim that is not there.
    """
    found = manual._find_row(conn, "claims", site, key)
    if len(found) > 1:
        found = [f for f in found if not claims.is_hidden(conn, ctx, *f)]
        if len(found) > 1:
            raise manual._ambiguous(key, found)
    return found[0] if found else None


def _transaction(tx: Tx, ctx: Context) -> dict[str, Any]:
    args = ctx.args
    conn = tx.conn
    now = tx.store.now = _now()  # read inside the lock: a lapse is judged at this moment
    if ctx.dry_run:
        manual._sweep(tx, ctx, now, spare=manual._split(args.key, ctx)[1])
    site, key = manual._split(args.key, ctx)
    found = _locate(conn, ctx, site, key)
    if found is None:
        return _unclaimed(conn, ctx, site, key)
    t_site, t_key = found
    record = claims.get(conn, t_site, t_key)
    assert record is not None
    board = claims.owner_board(conn, ctx, t_site, t_key)
    if not record.live(now):  # already over: the sweep's lapse, no holder to check, nothing counts
        if not ctx.dry_run:
            claims.end_lapsed(tx, ctx, record, board)
        if claims.is_hidden(conn, ctx, t_site, t_key):  # echoed as typed, like unclaimed
            return _unchanged(conn, ctx, site, key, named=False)
        return _unchanged(conn, ctx, t_site, t_key, count=_failures(conn, t_site, t_key))
    expected = getattr(args, "expect_claim", None)  # set in process only (the TUI's ``U``)
    if expected is not None and (record.holder, tuple(record.labels)) != expected:
        raise _changed(t_key)  # a claim other than the one shown: nothing is released
    mismatch = record.holder != args.holder  # a holderless claim never matches a given holder
    if mismatch and not args.force:
        raise _mismatch(t_key)
    conn.execute("DELETE FROM claims WHERE site = ? AND key = ?", (t_site, t_key))
    stamp = format_ts(now)
    if args.failed:
        conn.execute(
            "INSERT INTO ticket_state(site, key, consecutive_failures, last_failure_at) "
            "VALUES (?, ?, 1, ?) ON CONFLICT(site, key) DO UPDATE SET "
            "consecutive_failures = consecutive_failures + 1, "
            "last_failure_at = excluded.last_failure_at",
            (t_site, t_key, stamp),
        )
    else:
        conn.execute(
            "UPDATE ticket_state SET consecutive_failures = 0 WHERE site = ? AND key = ?",
            (t_site, t_key),
        )
    count = _failures(conn, t_site, t_key)
    forced = mismatch  # --force was given and was needed
    auto_skip = None
    limit = ctx.cfg.claim.max_failures  # read now: a lowered limit applies at the next failure
    if args.failed and count >= limit:
        auto_skip = _auto_skip(tx, t_site, t_key, ctx.actor, stamp, count, limit)
    if not ctx.dry_run:  # the log is the last step before the commit: no orphan on an interrupt
        _log(tx, ctx, record, board, forced, count, auto_skip is not None)
    return {
        "key": t_key,
        "site": t_site,
        "requested_keys": ticketstore.requested_keys(conn, t_site, t_key),
        "released": True,
        "unchanged": False,
        "failed": bool(args.failed),
        "forced": forced,
        "consecutive_failures": count,
        "auto_skip": auto_skip,
        "warnings": [],
        "dry_run": ctx.dry_run,
    }


def _mismatch(key: str) -> TqError:
    return TqError(
        "refused",
        f"the claim on {key} is held by another holder: release it with its --holder",
        reason="holder_mismatch",
        details={"key": key},
    )


def _changed(key: str) -> TqError:
    return TqError(
        "refused",
        f"the claim on {key} changed since it was shown",
        reason="holder_mismatch",  # in process only: the TUI maps it to "the claim changed"
        details={"key": key},
    )


def _auto_skip(
    tx: Tx, site: str, key: str, actor: str, stamp: str, count: int, limit: int
) -> dict[str, Any]:
    """The auto skip row, replacing any skip (a ticket has one); it never times out."""
    reason = f"{count} consecutive failed releases (claim.max_failures {limit})"
    tx.conn.execute(
        'INSERT INTO skips(site, key, source, reason, "until", created_at, actor) '
        "VALUES (?, ?, 'auto', ?, NULL, ?, ?) ON CONFLICT(site, key) DO UPDATE SET "
        'source = excluded.source, reason = excluded.reason, "until" = excluded."until", '
        "created_at = excluded.created_at, actor = excluded.actor",
        (site, key, reason, stamp, actor),
    )
    return manual._skip_object(tx.conn, site, key, ("auto", reason, None, stamp))


def _log(
    tx: Tx,
    ctx: Context,
    record: claims.ClaimRecord,
    board: str | None,
    forced: bool,
    count: int,
    skipped: bool,
) -> None:
    """The ``release`` record, then the ``auto_skip`` one, back to back (the transaction's last
    step: every database write is done, so an interrupt before the commit leaves no record of it).
    """
    site, key = record.site, record.key
    released_id = claims.log_release(
        tx,
        ctx,
        {
            "site": site,
            "key": key,
            "holder": record.holder,
            "labels": list(record.labels),
            "claimed_at": record.claimed_at,
            "reason": "forced" if forced else "released",
            "actor": ctx.actor,
            "actor_source": ctx.actor_source,
            "decision_ids": list(ctx.decision_ids),
            "failed": bool(ctx.args.failed),
            "forced": forced,
            "consecutive_failures": count,
            "tty": identity.stdin_is_tty(),
        },
        board,
    )
    if skipped:
        fire = outbox.wanted(ctx.cfg.hooks, "post-auto-skip") and not claims.ended_is_hidden(
            tx.conn, ctx, site, key
        )
        skip_id = outbox.new_event_id()
        requested = ticketstore.requested_keys(tx.conn, site, key)
        tx.append_log(  # the schema's auto_skip record carries no ``tty``
            logs.LogFile.from_config(ctx.cfg),
            {
                **({"event_id": skip_id} if fire else {}),
                "event": "auto_skip",
                "actor": ctx.actor,
                "actor_source": ctx.actor_source,
                "decision_ids": list(ctx.decision_ids),
                "key": key,
                "site": site,
                "requested_keys": ticketstore.requested_keys(tx.conn, site, key),
                "failures": count,
            },
        )
        if fire:
            outbox.enqueue_ticket(
                tx, ctx.cfg.hooks, "post-auto-skip", skip_id, site=site, key=key, board=board,
                holder=record.holder, labels=list(record.labels), requested_keys=requested,
                extra={"skip_source": "auto", "failures": count, "caused_by": released_id},
            )  # fmt: skip


def release(ctx: Context) -> Outcome:
    with Store.open(now=_now(), busy_timeout_ms=BUSY_TIMEOUT_MS) as store:
        manual._sweep_first(ctx, store, store.now, spare=manual._split(ctx.args.key, ctx)[1])
        data = manual._transact(ctx, store, lambda tx: _transaction(tx, ctx))
    key = data["key"]
    if data["unchanged"]:
        line = f"{key} is not claimed"
    else:
        extra = ""
        if data["failed"]:
            extra = f" (failed; {data['consecutive_failures']} consecutive)"
            if data["auto_skip"] is not None:
                extra += "; auto-skipped until unskip"
        line = f"release {key}{extra}" if ctx.dry_run else f"released {key}{extra}"
        if ctx.dry_run:
            line = f"dry run: would {line}"
    return Outcome(data=data, text=render.sanitize_line(line) + "\n")
