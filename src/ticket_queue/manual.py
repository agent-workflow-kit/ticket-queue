"""Pins, moves and skips: ``pin``, ``unpin``, ``move``, ``skip``, ``unskip`` (issue #28).

docs/interface.md, Manual order. Each command is one ``BEGIN IMMEDIATE`` transaction that holds the
change and its ``log.jsonl`` record (so a rolled-back change leaves no record). ``--dry-run`` runs
the same code in the transaction and rolls it back, so what it reports is exactly what a real run
would do and nothing is written. The ``pins`` and ``skips`` tables are owned here; the tickets,
aliases and membership tables are only read (``ticketstore`` is their one writer; ``skip`` of a key
the store does not hold stores the live read through it).

Before its own change every command runs the pin and skip part of the housekeeping sweep: expired
pins are dropped (``pin_dropped``, reason ``expired``) and expired skips are deleted (no record).

TODO(#32): the full housekeeping sweep (lapsed claims, done and gone pins, the hidden digest)
replaces ``_sweep``; ``prune`` owns the ``retention`` drop of a dormant pin.
TODO(#30): a pin has no hook in 0.x; a future post-pin event would be enqueued in the same
transaction, next to ``_log``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from . import grammars, identity, inputfile, liveread, logs, render, ticketstore
from .cli import Context, Outcome
from .exitcodes import TqError
from .hiddenrows import hidden_among
from .hiddenrules import HiddenRules
from .model import StoredTicket, load_ticket
from .rules import Eligibility, RuleInputs, StoreFacts, evaluate, is_live
from .store import DEFAULT_BUSY_TIMEOUT_MS, Store, Tx, format_ts

BUSY_TIMEOUT_MS = DEFAULT_BUSY_TIMEOUT_MS
REASON_MAX_CHARS = 4096  # schemas/defs.json: skip.reason maxLength
SYSTEM_ACTOR = "auto:ticket-queue"


def _now() -> datetime:
    return datetime.now(UTC)


class _DryRun(Exception):
    """Raised at the end of a ``--dry-run`` transaction so that it rolls back."""


# --- helpers -------------------------------------------------------------------------------------


def _ceil(moment: datetime) -> datetime:
    """Whole seconds, rounded up (a time is never earlier than asked)."""
    if moment.microsecond:
        return moment.replace(microsecond=0) + timedelta(seconds=1)
    return moment


def _ts(moment: datetime) -> str:
    return format_ts(moment)


def _ambiguous(key: str, found: list[tuple[str, str]]) -> TqError:
    return TqError(
        "ambiguous_key",
        f"{key} is stored on several sites; name one as <site>:{key} or with --site",
        details={"candidates": [{"site": s, "key": k} for s, k in found]},
    )


def _split(arg: str, ctx: Context) -> tuple[str | None, str]:
    """``(explicit site or None, key)``: ``site:KEY`` first, else ``--site``."""
    site, key = grammars.parse_ticket_arg(arg)
    return (site or ctx.site), key


def _find_ticket(conn: sqlite3.Connection, site: str | None, key: str) -> list[tuple[str, str]]:
    """The ``(site, canonical key)`` of every stored ticket the argument names."""
    if site is not None:
        sites = [site]
    else:
        sites = sorted(
            {
                r[0]
                for r in conn.execute(
                    "SELECT site FROM tickets WHERE key = ? "
                    "UNION SELECT site FROM aliases WHERE alias_key = ?",
                    (key, key),
                )
            }
        )
    found = []
    for s in sites:
        canonical = ticketstore.resolve_key(conn, s, key)
        if conn.execute(
            "SELECT 1 FROM tickets WHERE site = ? AND key = ?", (s, canonical)
        ).fetchone():
            found.append((s, canonical))
    return found


def _find_row(
    conn: sqlite3.Connection, table: str, site: str | None, key: str
) -> list[tuple[str, str]]:
    """The ``(site, canonical key)`` of every row of ``pins``, ``skips`` or ``claims`` named."""
    assert table in ("pins", "skips", "claims")
    if site is not None:
        sites = [site]
    else:
        sites = [r[0] for r in conn.execute(f"SELECT DISTINCT site FROM {table} ORDER BY site")]
    found = []
    for s in sites:
        canonical = ticketstore.resolve_key(conn, s, key)
        if conn.execute(
            f"SELECT 1 FROM {table} WHERE site = ? AND key = ?", (s, canonical)
        ).fetchone():
            found.append((s, canonical))
    return found


def _refuse_hidden(key: str) -> TqError:
    """Only the key as typed: a canonical key behind an alias, or a site, is never named."""
    return TqError("refused", f"{key} is hidden", reason="hidden", details={"key": key})


def _visible_found(
    conn: sqlite3.Connection, ctx: Context, key: str, found: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    """``found`` without the tickets the hidden rule fails (a tombstone, or one the current config
    hides): a hidden candidate is never named, as ``show`` and ``claim`` do. When every candidate
    is hidden the ticket is hidden (exit 20), never ambiguous (#95)."""
    hidden = hidden_among(conn, _hidden(ctx), found)
    visible = [f for f in found if f not in hidden]
    if found and not visible:
        raise _refuse_hidden(key)
    return visible


def _find_row_visible(
    conn: sqlite3.Connection, ctx: Context, table: str, site: str | None, key: str
) -> tuple[str, str] | None:
    """The one ``pins`` / ``skips`` row named, never a hidden ticket's. When only hidden tickets'
    rows match, the key is hidden (exit 20) unless a visible ticket also bears it: then the visible
    one has no such row, as if the hidden twin were not stored."""
    # raises when the ticket exists and every candidate is hidden, whether or not a row is stored
    _visible_found(conn, ctx, key, _find_ticket(conn, site, key))
    rows = _find_row(conn, table, site, key)
    hidden = hidden_among(conn, _hidden(ctx), rows)
    visible = [r for r in rows if r not in hidden]
    return _one(key, visible)


def _one(key: str, found: list[tuple[str, str]]) -> tuple[str, str] | None:
    if len(found) > 1:
        raise _ambiguous(key, found)
    return found[0] if found else None


def _hidden(ctx: Context) -> HiddenRules:
    return HiddenRules(projects=ctx.cfg.hidden.projects, labels=ctx.cfg.hidden.labels)


def _enabled_boards(ctx: Context) -> set[str]:
    return {name for name, board in ctx.cfg.boards.items() if board.enabled}


def _in_pool(conn: sqlite3.Connection, ctx: Context, site: str, key: str) -> bool:
    enabled = _enabled_boards(ctx)
    rows = conn.execute("SELECT board FROM board_members WHERE site = ? AND key = ?", (site, key))
    return any(r[0] in enabled for r in rows)


def _skip_active(conn: sqlite3.Connection, site: str, key: str, now: datetime) -> bool:
    row = conn.execute(
        'SELECT "until" FROM skips WHERE site = ? AND key = ?', (site, key)
    ).fetchone()
    return row is not None and is_live(row[0], now)


def _claimed(conn: sqlite3.Connection, site: str, key: str, now: datetime) -> bool:
    row = conn.execute(
        "SELECT expires_at FROM claims WHERE site = ? AND key = ?", (site, key)
    ).fetchone()
    return row is not None and is_live(row[0], now)


def _eligibility(
    conn: sqlite3.Connection, ctx: Context, t: StoredTicket, now: datetime, *, pinned: bool
) -> Eligibility:
    """The rules on ``t`` with the default inputs; only the hard verdicts are read from it."""
    facts = StoreFacts(
        claimed=_claimed(conn, t.site, t.key, now),
        skipped=_skip_active(conn, t.site, t.key, now),
        pinned=pinned,
    )
    return evaluate(t, RuleInputs.default(_hidden(ctx), None), facts)


def _log(tx: Tx, ctx: Context, event: str, site: str, key: str, **extra: Any) -> None:
    tx.append_log(
        logs.LogFile.from_config(ctx.cfg),
        {
            "event": event,
            "actor": ctx.actor,
            "actor_source": ctx.actor_source,
            "decision_ids": list(ctx.decision_ids),
            "key": key,
            "site": site,
            "requested_keys": ticketstore.requested_keys(tx.conn, site, key),
            "tty": identity.stdin_is_tty(),
            **extra,
        },
    )


def _transact(ctx: Context, store: Store, work: Callable[[Tx], dict[str, Any]]) -> dict[str, Any]:
    """Run ``work`` in one write transaction; ``--dry-run`` rolls it back."""
    result: dict[str, Any] = {}
    try:
        with store.write() as tx:
            result = work(tx)
            if ctx.dry_run:
                raise _DryRun
    except _DryRun:
        pass
    return result


def _open() -> Store:
    return Store.open(now=_now(), busy_timeout_ms=BUSY_TIMEOUT_MS)


# --- the pin and skip part of the housekeeping sweep ---------------------------------------------


def _pins(conn: sqlite3.Connection) -> list[tuple[str, str, str, str | None]]:
    """``(site, key, created_at, expires_at)`` in pin order."""
    return [
        (r[0], r[1], r[2], r[3])
        for r in conn.execute(
            "SELECT site, key, created_at, expires_at FROM pins "
            "ORDER BY pin_position, created_at, site, key"
        )
    ]


def _renumber(conn: sqlite3.Connection, order: list[tuple[str, str]]) -> None:
    for index, (site, key) in enumerate(order, 1):
        conn.execute(
            "UPDATE pins SET pin_position = ? WHERE site = ? AND key = ?", (index, site, key)
        )


def _sweep_first(ctx: Context, store: Store, now: datetime) -> None:
    """Run the sweep in its own committed transaction, before the command's.

    A command that then fails leaves the drops (and their ``pin_dropped`` records) committed
    exactly once. With ``--dry-run`` nothing is written here: the sweep runs again, rolled back,
    inside the command's transaction so the report shows its effect.
    """
    if not ctx.dry_run:
        with store.write() as tx:
            _sweep(tx, ctx, now)


def _sweep(tx: Tx, ctx: Context, now: datetime) -> None:
    conn = tx.conn
    dropped = [p for p in _pins(conn) if not is_live(p[3], now)]
    hidden = hidden_among(conn, _hidden(ctx), [(p[0], p[1]) for p in dropped])
    for site, key, _, _ in dropped:
        conn.execute("DELETE FROM pins WHERE site = ? AND key = ?", (site, key))
    if dropped:
        _renumber(conn, [(s, k) for s, k, _, _ in _pins(conn)])
    if not ctx.dry_run:
        for site, key, _, _ in dropped:
            if (site, key) in hidden:  # the log never names a hidden ticket (#95)
                continue
            tx.append_log(
                logs.LogFile.from_config(ctx.cfg),
                {
                    "event": "pin_dropped",
                    "actor": SYSTEM_ACTOR,
                    "actor_source": "system",
                    "decision_ids": [],
                    "key": key,
                    "site": site,
                    "requested_keys": ticketstore.requested_keys(conn, site, key),
                    "reason": "expired",
                },
            )
    for site, key, until in conn.execute('SELECT site, key, "until" FROM skips').fetchall():
        if not is_live(until, now):
            conn.execute("DELETE FROM skips WHERE site = ? AND key = ?", (site, key))


# --- pin objects and output ----------------------------------------------------------------------


def _pin_object(
    conn: sqlite3.Connection, ctx: Context, now: datetime, site: str, key: str, position: int
) -> dict[str, Any]:
    created, expires = conn.execute(
        "SELECT created_at, expires_at FROM pins WHERE site = ? AND key = ?", (site, key)
    ).fetchone()
    ticket = load_ticket(conn, site, key)
    blocked, reason = False, None
    if ticket is not None:
        eligibility = _eligibility(conn, ctx, ticket, now, pinned=True)
        blocked, reason = eligibility.pinned_blocked, eligibility.reason
    return {
        "key": key,
        "site": site,
        "requested_keys": ticketstore.requested_keys(conn, site, key),
        "pin_position": position,
        "expires_at": expires,
        "blocked": blocked,
        "dormant": not _in_pool(conn, ctx, site, key),
        "created_at": created,
        "blocked_reason": reason if blocked else None,
    }


def _visible_order(
    conn: sqlite3.Connection, ctx: Context, order: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    """``order`` without the pins of hidden tickets: the order every printed or logged
    ``pin_position`` and ``move`` target counts in, so a hidden pin takes no slot (#95)."""
    hidden = hidden_among(conn, _hidden(ctx), order)
    return [p for p in order if p not in hidden]


def _pin_list(conn: sqlite3.Connection, ctx: Context) -> list[dict[str, Any]]:
    visible = _visible_order(conn, ctx, [(s, k) for s, k, _, _ in _pins(conn)])
    return [{"key": k, "site": s, "pin_position": i} for i, (s, k) in enumerate(visible, 1)]


def _warnings(pin: dict[str, Any] | None) -> list[dict[str, Any]]:
    if pin is None or not pin["blocked"]:
        return []
    return [
        {
            "code": "pinned_blocked",
            "key": pin["key"],
            "message": f"pinned, but the hard rule {pin['blocked_reason']} excludes it",
        }
    ]


def _line(ctx: Context, done: str, base: str) -> str:
    """``done`` is the past-tense report; a dry run says what it would do, in ``base`` form."""
    text = f"dry run: would {base}" if ctx.dry_run else done
    return render.sanitize_line(text) + "\n"


# --- pin and move --------------------------------------------------------------------------------


def _locate_for_pin(conn: sqlite3.Connection, ctx: Context, arg: str) -> tuple[StoredTicket, bool]:
    """The stored ticket an argument names, and whether the in-pool check applies.

    A key the store does not hold, like one in no enabled board's pool, is ``not_in_pool``. The
    hard rules ``hidden``, ``done`` and ``gone`` refuse (a tombstone first, so a hidden ticket's
    state is never described). A ticket that is already pinned skips the pool check: a pin that
    went dormant stays and can be reordered, renewed or repeated.
    """
    site, key = _split(arg, ctx)
    found = _one(key, _visible_found(conn, ctx, key, _find_ticket(conn, site, key)))
    if found is None:
        raise TqError(
            "refused",
            f"{key} is in no pool: nothing stored holds it",
            reason="not_in_pool",
            details={"key": key},
        )
    ticket = load_ticket(conn, *found)
    assert ticket is not None
    return ticket, bool(conn.execute("SELECT 1 FROM pins WHERE site=? AND key=?", found).fetchone())


def _rule_fails(eligibility: Eligibility, rule: str) -> bool:
    return eligibility.verdicts[rule].result == "fail"  # type: ignore[index]


def _check_pinnable(
    conn: sqlite3.Connection, ctx: Context, ticket: StoredTicket, now: datetime, pinned: bool
) -> None:
    eligibility = _eligibility(conn, ctx, ticket, now, pinned=False)
    for rule in ("hidden", "done", "gone"):
        if _rule_fails(eligibility, rule):
            raise TqError(
                "refused",
                f"{ticket.key} cannot be pinned: it is {rule}",
                reason=rule,  # type: ignore[arg-type]
                details={"key": ticket.key},
            )
    if not pinned and not _in_pool(conn, ctx, ticket.site, ticket.key):
        raise TqError(
            "refused",
            f"{ticket.key} is in no enabled board's pool",
            reason="not_in_pool",
            details={"key": ticket.key},
        )


def pin(ctx: Context) -> Outcome:
    expires = ctx.args.expires

    with _open() as store:
        now = store.now
        _sweep_first(ctx, store, now)

        def work(tx: Tx) -> dict[str, Any]:
            conn = tx.conn
            if ctx.dry_run:
                _sweep(tx, ctx, now)
            ticket, pinned = _locate_for_pin(conn, ctx, ctx.args.key)
            _check_pinnable(conn, ctx, ticket, now, pinned)
            site, key = ticket.site, ticket.key
            rows = _pins(conn)
            order = [(s, k) for s, k, _, _ in rows]
            hidden = hidden_among(conn, _hidden(ctx), order)
            new_expiry = (
                None
                if expires is None
                else _ts(_ceil(now + grammars.parse_duration(expires, "--expires")))
            )
            changed = False
            if (site, key) not in order:
                conn.execute(
                    "INSERT INTO pins(site, key, pin_position, created_at, expires_at) "
                    "VALUES (?, ?, 0, ?, ?)",
                    (site, key, _ts(now), new_expiry),
                )
                order.insert(0, (site, key)) if ctx.args.top else order.append((site, key))
                changed = True
            else:
                if new_expiry is not None:
                    old = next(p[3] for p in rows if (p[0], p[1]) == (site, key))
                    if old != new_expiry:
                        conn.execute(
                            "UPDATE pins SET expires_at = ? WHERE site = ? AND key = ?",
                            (new_expiry, site, key),
                        )
                        changed = True
                first_visible = next(p for p in order if p not in hidden)
                if ctx.args.top and first_visible != (site, key):
                    order.remove((site, key))
                    order.insert(0, (site, key))
                    changed = True
            _renumber(conn, order)
            position = [p for p in order if p not in hidden].index((site, key)) + 1
            obj = _pin_object(conn, ctx, now, site, key, position)
            if changed and not ctx.dry_run:
                _log(tx, ctx, "pin", site, key, pin_position=position, expires_at=obj["expires_at"])
                # TODO(#30): enqueue a post-pin outbox event here when one exists.
            return {
                "key": key,
                "site": site,
                "requested_keys": obj["requested_keys"],
                "pin": obj,
                "unchanged": not changed,
                "pins": _pin_list(conn, ctx),
                "warnings": _warnings(obj),
                "dry_run": ctx.dry_run,
            }

        data = _transact(ctx, store, work)
    p = data["pin"]
    tail = " (dormant: in no pool)" if p["dormant"] else ""
    where = f"{data['key']} at position {p['pin_position']}{tail}"
    if data["unchanged"]:
        return Outcome(
            data=data,
            text=f"{data['key']} is already pinned at position {p['pin_position']}{tail}\n",
        )
    return Outcome(data=data, text=_line(ctx, f"pinned {where}", f"pin {where}"))


def move(ctx: Context) -> Outcome:
    args = ctx.args

    with _open() as store:
        now = store.now
        _sweep_first(ctx, store, now)

        def work(tx: Tx) -> dict[str, Any]:
            conn = tx.conn
            if ctx.dry_run:
                _sweep(tx, ctx, now)
            anchor = None
            anchor_arg = args.before or args.after
            if anchor_arg is not None:
                a_site, a_key = _split(anchor_arg, ctx)
                anchor = _find_row_visible(conn, ctx, "pins", a_site, a_key)
                if anchor is None:
                    raise TqError(
                        "invalid_argument",
                        f"the anchor {a_key} of move is not pinned",
                    )
            ticket, pinned = _locate_for_pin(conn, ctx, args.key)
            site, key = ticket.site, ticket.key
            if anchor == (site, key):
                raise TqError("invalid_argument", "the anchor of move must be a different ticket")
            if not pinned:
                _check_pinnable(conn, ctx, ticket, now, False)
            rows = _pins(conn)
            order = [(s, k) for s, k, _, _ in rows]
            me = (site, key)
            visible = _visible_order(conn, ctx, order)
            before = visible.index(me) if pinned else None
            rest = [p for p in order if p != me]
            visible_rest = [p for p in visible if p != me]
            if args.top:
                at = 0
            elif args.to is not None:
                # --to counts the visible pins; hidden pins keep their relative order
                v = min(args.to - 1, len(visible_rest))
                at = rest.index(visible_rest[v]) if v < len(visible_rest) else len(rest)
            else:
                assert anchor is not None
                at = rest.index(anchor) + (1 if args.after else 0)
            final = [*rest[:at], me, *rest[at:]]
            if pinned and _visible_order(conn, ctx, final) == visible:
                final = order  # nothing visible moved: a hidden pin's slot is never rewritten
            changed = not pinned or final != order
            if not pinned:
                conn.execute(
                    "INSERT INTO pins(site, key, pin_position, created_at, expires_at) "
                    "VALUES (?, ?, 0, ?, NULL)",
                    (site, key, _ts(now)),
                )
            _renumber(conn, final)
            position = _visible_order(conn, ctx, final).index(me) + 1
            obj = _pin_object(conn, ctx, now, site, key, position)
            if changed and not ctx.dry_run:
                extra: dict[str, Any] = {"to": position}
                if before is not None:
                    extra["from"] = before + 1
                _log(tx, ctx, "move", site, key, **extra)
            return {
                "key": key,
                "site": site,
                "requested_keys": obj["requested_keys"],
                "pin": obj,
                "unchanged": not changed,
                "pins": _pin_list(conn, ctx),
                "pinned_first": not pinned,
                "warnings": _warnings(obj),
                "dry_run": ctx.dry_run,
            }

        data = _transact(ctx, store, work)
    pos = data["pin"]["pin_position"]
    if data["unchanged"]:
        return Outcome(data=data, text=f"{data['key']} is already at pin position {pos}\n")
    tail = f"{data['key']} to pin position {pos}"
    done, base = ("pinned and moved", "pin and move") if data["pinned_first"] else ("moved", "move")
    return Outcome(data=data, text=_line(ctx, f"{done} {tail}", f"{base} {tail}"))


def unpin(ctx: Context) -> Outcome:
    with _open() as store:
        now = store.now
        _sweep_first(ctx, store, now)

        def work(tx: Tx) -> dict[str, Any]:
            conn = tx.conn
            if ctx.dry_run:
                _sweep(tx, ctx, now)
            site, key = _split(ctx.args.key, ctx)
            found = _find_row_visible(conn, ctx, "pins", site, key)
            if found is None:
                canonical = ticketstore.resolve_key(conn, site, key) if site else key
                return {
                    "key": canonical,
                    "site": site,
                    "requested_keys": (
                        ticketstore.requested_keys(conn, site, canonical) if site else []
                    ),
                    "pin": None,
                    "unchanged": True,
                    "pins": _pin_list(conn, ctx),
                    "warnings": [],
                    "dry_run": ctx.dry_run,
                }
            f_site, f_key = found
            requested = ticketstore.requested_keys(conn, f_site, f_key)
            conn.execute("DELETE FROM pins WHERE site = ? AND key = ?", found)
            _renumber(conn, [(s, k) for s, k, _, _ in _pins(conn)])
            if not ctx.dry_run:
                _log(tx, ctx, "unpin", f_site, f_key)
            return {
                "key": f_key,
                "site": f_site,
                "requested_keys": requested,
                "pin": None,
                "unchanged": False,
                "pins": _pin_list(conn, ctx),
                "warnings": [],
                "dry_run": ctx.dry_run,
            }

        data = _transact(ctx, store, work)
    if data["unchanged"]:
        return Outcome(data=data, text=f"{data['key']} is not pinned\n")
    return Outcome(data=data, text=_line(ctx, f"unpinned {data['key']}", f"unpin {data['key']}"))


# --- skip and unskip -----------------------------------------------------------------------------


def _skip_object(
    conn: sqlite3.Connection, site: str, key: str, row: tuple[Any, ...]
) -> dict[str, Any]:
    source, reason, until, created = row
    return {
        "key": key,
        "site": site,
        "requested_keys": ticketstore.requested_keys(conn, site, key),
        "source": source,
        "until": until,
        "created_at": created,
        "reason": (
            None if reason is None else render.sanitize_line(reason, max_chars=REASON_MAX_CHARS)
        ),
    }


def _until(ctx: Context, now: datetime) -> datetime | None:
    args = ctx.args
    if args.for_ is not None:
        return _ceil(now + grammars.parse_duration(args.for_, "--for"))
    if args.until is None:
        return None
    moment = grammars.instant(args.until, "--until")
    if moment <= now:
        raise TqError("invalid_argument", "--until must be after now")
    if moment > now + grammars.MAX_DURATION:
        raise TqError("invalid_argument", "--until must be at most 100 years from now")
    return moment


def _live_site(ctx: Context, site: str | None) -> str:
    """The site of a live read: the explicit one, else the default, else the only one named."""
    if site is not None:
        return site
    if ctx.cfg.ticketctl.default_site is not None:
        return ctx.cfg.ticketctl.default_site
    named = {b.site for b in ctx.cfg.boards.values() if b.site is not None}
    if len(named) == 1:
        return next(iter(named))
    raise TqError(
        "invalid_argument",
        "the site of this ticket is unknown: name it as <site>:KEY or with --site",
        reason="site_required",
    )


def _check_fetched(fetched: dict[str, Any], site: str, key: str) -> None:
    """The live read must be the ticket asked for: same site, and the key itself or via an alias."""
    if fetched.get("site") != site or key not in (fetched.get("key"), fetched.get("requested_key")):
        raise TqError(
            "lower_failed",
            f"ticketctl get returned another ticket than {key} on site {site}",
            details={"key": key},
        )


def skip(ctx: Context) -> Outcome:
    args = ctx.args
    reason: str | None = None
    if args.reason_file is not None:
        text = inputfile.read_text_file(
            args.reason_file, cap=inputfile.REASON_CAP, what="--reason-file"
        )
        reason = text or None
    with _open() as store:
        now = store.now
        _sweep_first(ctx, store, now)
        until = _until(ctx, now)
        site, key = _split(args.key, ctx)
        with store.read() as conn:
            found = _one(key, _visible_found(conn, ctx, key, _find_ticket(conn, site, key)))
        fetched: dict[str, Any] | None = None
        issued = now
        if found is None:
            live_site = _live_site(ctx, site)
            issued = _now()  # ticketstore's read_at is when the read was issued
            fetched = liveread.get_ticket(ctx.cfg, live_site, key)
            _check_fetched(fetched, live_site, key)
            # the read can take minutes: --for counts from its end, and the store's one clock
            # reading moves with it (the writer never stores a read from its future)
            now = store.now = _now()
            until = _until(ctx, now)

        def work(tx: Tx) -> dict[str, Any]:
            conn = tx.conn
            if ctx.dry_run:
                _sweep(tx, ctx, now)
            if fetched is not None:
                written = ticketstore.write_ticket(
                    tx,
                    fetched,
                    read_at=issued,
                    hidden=_hidden(ctx),
                    requested_key=fetched.get("requested_key"),
                )
                t_site, t_key = written.site, written.key
            else:
                assert found is not None
                t_site, t_key = found
            ticket = load_ticket(conn, t_site, t_key)
            if ticket is None or ticket.tombstone:
                raise TqError("refused", f"{key} is hidden", reason="hidden", details={"key": key})
            if _rule_fails(_eligibility(conn, ctx, ticket, now, pinned=False), "hidden"):
                raise TqError("refused", f"{key} is hidden", reason="hidden", details={"key": key})
            until_ts = None if until is None else _ts(until)
            conn.execute(
                'INSERT INTO skips(site, key, source, reason, "until", created_at, actor) '
                "VALUES (?, ?, 'human', ?, ?, ?, ?) ON CONFLICT(site, key) DO UPDATE SET "
                "source = excluded.source, reason = excluded.reason, "
                '"until" = excluded."until", created_at = excluded.created_at, '
                "actor = excluded.actor",
                (t_site, t_key, reason, until_ts, _ts(now), ctx.actor),
            )
            if not ctx.dry_run:
                _log(
                    tx, ctx, "skip", t_site, t_key,
                    source="human",
                    until=until_ts,
                    reason_bytes=0 if reason is None else len(reason.encode("utf-8")),
                )  # fmt: skip
            obj = _skip_object(conn, t_site, t_key, ("human", reason, until_ts, _ts(now)))
            return {
                "key": t_key,
                "site": t_site,
                "requested_keys": obj["requested_keys"],
                "skip": obj,
                "unchanged": False,
                "warnings": [],
                "dry_run": ctx.dry_run,
            }

        data = _transact(ctx, store, work)
    until_text = data["skip"]["until"] or "until unskip"
    return Outcome(
        data=data,
        text=_line(
            ctx, f"skipped {data['key']} ({until_text})", f"skip {data['key']} ({until_text})"
        ),
    )


def unskip(ctx: Context) -> Outcome:
    with _open() as store:
        now = store.now
        _sweep_first(ctx, store, now)

        def work(tx: Tx) -> dict[str, Any]:
            conn = tx.conn
            if ctx.dry_run:
                _sweep(tx, ctx, now)
            site, key = _split(ctx.args.key, ctx)
            found = _find_row_visible(conn, ctx, "skips", site, key)
            if found is None:
                canonical = ticketstore.resolve_key(conn, site, key) if site else key
                return {
                    "key": canonical,
                    "site": site,
                    "requested_keys": (
                        ticketstore.requested_keys(conn, site, canonical) if site else []
                    ),
                    "ended": None,
                    "unchanged": True,
                    "warnings": [],
                    "dry_run": ctx.dry_run,
                }
            f_site, f_key = found
            row = conn.execute(
                'SELECT source, reason, "until", created_at FROM skips WHERE site = ? AND key = ?',
                found,
            ).fetchone()
            ended = _skip_object(conn, f_site, f_key, tuple(row))
            conn.execute("DELETE FROM skips WHERE site = ? AND key = ?", found)
            conn.execute(
                "UPDATE ticket_state SET consecutive_failures = 0 WHERE site = ? AND key = ?",
                found,
            )
            if not ctx.dry_run:
                _log(tx, ctx, "unskip", f_site, f_key)
            return {
                "key": f_key,
                "site": f_site,
                "requested_keys": ended["requested_keys"],
                "ended": ended,
                "unchanged": False,
                "warnings": [],
                "dry_run": ctx.dry_run,
            }

        data = _transact(ctx, store, work)
    if data["unchanged"]:
        return Outcome(data=data, text=f"{data['key']} is not skipped\n")
    return Outcome(data=data, text=_line(ctx, f"unskipped {data['key']}", f"unskip {data['key']}"))
