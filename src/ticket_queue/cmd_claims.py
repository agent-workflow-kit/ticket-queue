"""``claims``: the live claims with their ticket state (issue #29; docs/interface.md, Claims).

Registered in ``cli.HANDLERS`` by name. Read-only: one read transaction serves the whole output (a
claim or release that commits meanwhile changes nothing already read), a lapsed row is simply not
live (``readview.live_claims``), ticketctl is never called and a missing store is not created.

The claim object and its ``ticket_state`` are ``ticketout.claim_object`` (the one ``list`` and
``show`` print), so the three commands agree; the entry adds ``ticket: {title, status, url}`` and
drops ``consecutive_failures`` (which ``release`` reports). Entries are in ``claimed_at`` order
(then site and key), hidden ones included. A hidden ticket (a tombstone or a row the config hides)
is printed as its keys only, with no board, state or text; it follows the ``--holder``, ``--label``
and ``--site`` filters (claim data, not ticket data) but is left out by ``--board``, which would
otherwise name its pool. A claim whose ticket row is not stored is ``gone``, with a null title,
status and url (unless its project is hidden: then it is printed as a hidden claim).

The housekeeping sweep and ``prune`` end lapsed claims; a read never does, it only hides them.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import Any

from . import boardstate, failures, model, readview, render, ticketout, ticketstore
from .cli import Context, Outcome
from .fetch import parse_ts
from .hiddenrules import HiddenRules
from .store import Store
from .store import exists as store_exists

Ident = tuple[str, str]


def _ticket_summary(fields: dict[str, Any] | None) -> dict[str, Any]:
    shown = model.sanitize_value(fields or {})
    return {"title": shown.get("title"), "status": shown.get("status"), "url": shown.get("url")}


def _entry(
    conn: sqlite3.Connection,
    view: readview.View,
    ident: Ident,
    claim: readview.ClaimRow,
    ranked: Any,
) -> dict[str, Any]:
    site, key = ident
    if ranked is not None:
        obj = ticketout.claim_object(conn, view, ranked, view.of(ranked))
        assert obj is not None
        del obj["consecutive_failures"]
        obj["ticket"] = _ticket_summary(ranked.candidate.ticket.fields)
        return obj
    # No stored ticket row: nothing to describe, and nothing left to work on.
    end = parse_ts(claim.expires_at)
    left = 0 if end is None else max(0, int((end - view.now).total_seconds()))
    return {
        "key": key,
        "site": site,
        "requested_keys": ticketstore.requested_keys(conn, site, key),
        "ref": ticketout.ref(site, key),
        "board": None,
        "holder": None if claim.holder is None else render.sanitize_line(claim.holder),
        "labels": [render.sanitize_line(x) for x in claim.labels],
        "claimed_at": claim.claimed_at,
        "renewed_at": claim.renewed_at,
        "expires_at": claim.expires_at,
        "expires_in_s": left,
        "ttl_s": claim.ttl_s,
        "ticket_state": "gone",
        "ticket": _ticket_summary(None),
    }


def _matches(ctx: Context, ident: Ident, claim: readview.ClaimRow) -> bool:
    args = ctx.args
    if ctx.site is not None and ident[0] != ctx.site:
        return False
    if args.holder is not None and claim.holder != args.holder:
        return False
    return all(label in claim.labels for label in args.label)


def _line(e: dict[str, Any]) -> str:
    if e.get("hidden"):
        return f"{ticketout.ref(e['site'], e['key'])} hidden\n"
    title = e["ticket"]["title"]
    cells = [e["ref"], e["holder"] or "-", e["ticket_state"], f"{e['expires_in_s']}s"]
    cells.append("-" if title is None else str(title))
    return render.sanitize_line(" ".join(cells)) + "\n"


def claims(ctx: Context) -> Outcome:
    cfg = ctx.cfg
    names = readview.select_boards(ctx)
    now = datetime.now(UTC)
    entries: list[dict[str, Any]] = []
    notes: list[str] = []
    warnings: list[dict[str, Any]] = []
    if store_exists():  # a missing store is not created by a read
        with Store.open(now=now) as store, store.read() as conn:
            live = readview.live_claims(conn, now)
            chosen = sorted(
                (i for i, c in live.items() if _matches(ctx, i, c)),
                key=lambda i: (live[i].claimed_at, i),
            )
            view = readview.load(conn, ctx, now, names, extra=chosen)
            notes = readview.unreadable_note(view)
            warnings = readview.unreadable_warnings(view)
            by_ident = view.by_ident()
            rules = HiddenRules(projects=cfg.hidden.projects, labels=cfg.hidden.labels)
            for ident in chosen:
                if model.is_undecodable(*ident):
                    continue  # a damaged row names no ticket: omitted, like a damaged pin (D-35)
                # a row-less claim is hidden when its project is (no labels are known)
                if (
                    ident in view.hidden
                    or ident in view.unreadable  # hidden status unknown: fail closed (D-34)
                    or (ident not in by_ident and rules.hides(ident[1], ()))
                ):
                    if ctx.args.board is None:
                        # a hidden claim's aliases stay unlisted: it is never described
                        entries.append(
                            {
                                "site": ident[0],
                                "key": ident[1],
                                "requested_keys": [],
                                "hidden": True,
                            }
                        )
                    continue
                ranked = by_ident.get(ident)
                if ctx.args.board is not None and (
                    ranked is None or ranked.candidate.board != ctx.args.board
                ):
                    continue
                entries.append(_entry(conn, view, ident, live[ident], ranked))
            states = ticketout.board_states(conn, ctx, view, names)
    else:
        states = [boardstate.board_state(None, cfg, n, now) for n in names]
    data: dict[str, Any] = {
        "claims": entries,
        "count": len(entries),
        "warnings": warnings,
        "refreshed_at": {s["board"]: s["refreshed_at"] for s in states},
        "stale": any(s["stale"] for s in states),
        "complete": not any(failures.affects_exit(s["status"]) for s in states),
        "errors": [],
        "boards": states,
    }
    return Outcome(
        data=data,
        text="".join(_line(e) for e in entries) or "no claims\n",
        notes=notes,
    )
