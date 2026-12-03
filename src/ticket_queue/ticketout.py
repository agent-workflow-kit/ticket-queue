"""The ticket, claim, pin and skip objects of ``list`` and ``show`` (``ticket`` in defs.json).

Every string that comes from a ticket, a claim or a skip passes through ``render`` (JSON and text
alike): the stored fields through ``model.sanitize_value``, the description through
``render.sanitize_text``. Machine strings (rule names, reasons, states) are this tool's own.

Pin and skip objects are built by ``manual._pin_object`` and ``manual._skip_object``, so the state,
position and dormant reporting of every command stay identical (issue #28 note).
"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import boardstate, failures, fetch, manual, model, render, ticketstore
from .cli import Context
from .ordering import Ranked
from .readview import ClaimRow, Joined, View
from .rules import RULES
from .scoring import FieldsView
from .store import format_ts


def ref(site: str, key: str) -> str:
    """The stable id ``site:KEY`` (ticketctl's work-id form)."""
    return f"{site}:{key}"


def claim_state(
    conn: sqlite3.Connection, t: model.StoredTicket, claim: ClaimRow, account_id: str | None
) -> str:
    """The first that holds of ``gone``, ``done``, ``reassigned``, ``moved``, else ``ok``."""
    f = FieldsView(t)
    status = f.get("status")
    if t.gone_at is not None:
        return "gone"
    if isinstance(status, dict) and status.get("category") == "done":
        return "done"
    who = f.get("assignee")
    if account_id and f.known("assignee") and isinstance(who, dict):
        if who.get("account_id") != account_id:
            return "reassigned"
    if (
        claim.claimed_key not in (None, t.key)
        and conn.execute(
            "SELECT 1 FROM aliases WHERE site = ? AND alias_key = ? AND key = ?",
            (t.site, claim.claimed_key, t.key),
        ).fetchone()
    ):
        return "moved"
    return "ok"


def claim_object(
    conn: sqlite3.Connection, view: View, r: Ranked, j: Joined
) -> dict[str, Any] | None:
    claim = j.claim
    if claim is None:
        return None
    t = r.candidate.ticket
    end = fetch.parse_ts(claim.expires_at)
    left = 0 if end is None else max(0, int((end - view.now).total_seconds()))
    return {
        "key": t.key,
        "site": t.site,
        "requested_keys": ticketstore.requested_keys(conn, t.site, t.key),
        "ref": ref(t.site, t.key),
        "board": r.candidate.board,
        "holder": None if claim.holder is None else render.sanitize_line(claim.holder),
        "labels": [render.sanitize_line(x) for x in claim.labels],
        "claimed_at": claim.claimed_at,
        "renewed_at": claim.renewed_at,
        "expires_at": claim.expires_at,
        "ttl_s": claim.ttl_s,
        "consecutive_failures": j.failures,
        "ticket_state": claim_state(conn, t, claim, j.account_id),
        "expires_in_s": left,
    }


def _warnings(r: Ranked, pin: dict[str, Any] | None) -> list[dict[str, Any]]:
    t = r.candidate.ticket
    out = manual._warnings(pin)
    out += [
        {
            "code": "soft_rule_overridden",
            "rule": rule,
            "key": t.key,
            "message": f"the {rule} rule does not pass; the pin overrides it",
        }
        for rule in r.candidate.eligibility.overridden
    ]
    return out


_DEGRADABLE = (
    "url", "title", "type", "status", "assignee", "priority", "estimate", "sprints", "parent",
    "epic", "labels", "due_date", "created", "updated", "blocked",
)  # fmt: skip


def ticket_object(
    conn: sqlite3.Connection,
    ctx: Context,
    view: View,
    r: Ranked,
    *,
    full: bool = False,
    reasons: bool = False,
) -> dict[str, Any]:
    """One ticket as ``list`` (``full`` false) or ``show`` (``full`` true) prints it."""
    c = r.candidate
    t = c.ticket
    j = view.of(r)
    out: dict[str, Any] = model.sanitize_value(t.fields)
    for name in _DEGRADABLE:  # a stub row carries none of these: null, never absent
        out.setdefault(name, None)
    if t.degraded:
        out["degraded"] = True
    out["key"] = t.key
    out["site"] = t.site
    out["requested_keys"] = ticketstore.requested_keys(conn, t.site, t.key)
    out["ref"] = ref(t.site, t.key)
    out["board"] = c.board
    out["score"] = None if c.board is None else float(c.effective)
    out["position"] = r.position
    out["rerank"] = rerank_object(view, r)
    out["eligible"] = c.eligibility.eligible
    out["verdicts"] = c.eligibility.to_json()
    out["claim"] = claim_object(conn, view, r, j)
    pin = (
        None
        if j.pin is None
        else manual._pin_object(conn, ctx, view.now, t.site, t.key, j.pin.position)
    )
    out["pinned"] = pin
    out["skipped"] = (
        None
        if j.skip is None
        else manual._skip_object(
            conn, t.site, t.key, (j.skip.source, j.skip.reason, j.skip.until, j.skip.created_at)
        )
    )
    out["warnings"] = _warnings(r, pin)
    if reasons:
        v = c.eligibility.verdicts
        out["reasons"] = [
            str(v[rule].reason) for rule in RULES if v[rule].result != "pass" and not _over(c, rule)
        ]
    if full:
        out["description"] = None if t.description is None else render.sanitize_text(t.description)
        out["description_read_at"] = t.description_read_at
    return out


def _over(c: Any, rule: str) -> bool:
    return rule in c.eligibility.overridden


def rerank_object(view: View, r: Ranked) -> dict[str, Any] | None:
    """The ticket's ``rerank`` (``rerank_ref``): null until a stored result names the ticket."""
    found = view.rerank_ref(r)
    if found is None:
        return None
    ref, stored = found
    return {
        "applied": ref.applied,
        "position": ref.position,
        "excluded": ref.excluded,
        "reason": render.sanitize_line(ref.reason, max_chars=200),
        "age_s": stored.age_s(view.now),
    }


def rerank_summary(view: View, ctx: Context, board: str) -> dict[str, Any]:
    """The ``rerank_summary`` of a board: whether its stored result applied, its age and expiry.

    A board with the re-rank off, or with no stored result, has the inactive shape (no ``run_id``
    or ``covered``). ``applied`` means the result is unexpired and covers at least one ticket.
    """
    enabled = ctx.cfg.rerank_enabled(board)
    info = view.rerank.get(board)
    if not enabled or info is None:
        return {
            "enabled": enabled,
            "applied": False,
            "expired": False,
            "made_at": None,
            "age_s": None,
        }
    stored = info.stored
    expired = stored.expired(view.now)
    return {
        "enabled": True,
        "applied": not expired and info.covered > 0,
        "expired": expired,
        "made_at": format_ts(stored.validated_at),
        "age_s": stored.age_s(view.now),
        "run_id": stored.run_id,
        "covered": info.covered,
    }


def board_states(
    conn: sqlite3.Connection, ctx: Context, view: View, names: list[str]
) -> list[dict[str, Any]]:
    """The ``board_state`` entries of ``names`` with this view's counts (one snapshot)."""
    counts = view.counts()
    return [
        boardstate.board_state(
            conn,
            ctx.cfg,
            n,
            view.now,
            counts=counts.get(n, boardstate.ZERO),
            known=view.hidden_of,
        )
        for n in names
    ]


def freshness(states: list[dict[str, Any]]) -> dict[str, Any]:
    """The ``refreshed_at``, ``stale``, ``complete`` and ``errors`` members every read prints."""
    return {
        "refreshed_at": {s["board"]: s["refreshed_at"] for s in states},
        "stale": any(s["stale"] for s in states),
        "complete": not any(failures.affects_exit(s["status"]) for s in states),
        "errors": [],
    }


# --- text ----------------------------------------------------------------------------------------


def _name(value: Any, field: str) -> str:
    return str(value.get(field)) if isinstance(value, dict) and value.get(field) else "-"


def list_line(o: dict[str, Any]) -> str:
    """One line per ticket: position, ref, board, score, markers, title."""
    cells = [
        "-" if o["position"] is None else str(o["position"]),
        o["ref"],
        o["board"] or "-",
        "-" if o["score"] is None else f"{o['score']:.2f}",
    ]
    marks = []
    if o["pinned"] is not None:
        marks.append("dormant" if o["pinned"]["dormant"] else "pinned")
    if o["claim"] is not None:
        marks.append("claimed")
    if o["skipped"] is not None:
        marks.append("skipped")
    if not o["eligible"] and "reasons" in o and o["reasons"]:
        marks.append(f"excluded: {o['reasons'][0]}")
    cells.extend(f"[{m}]" for m in marks)
    cells.append(str(o.get("title") or "-"))
    return render.sanitize_line(" ".join(cells))


def show_lines(o: dict[str, Any], refreshed: dict[str, str | None]) -> list[str]:
    """The header block of ``show`` (every line sanitized; the TUI's facts section reuses it)."""
    line = render.sanitize_line
    verdicts = o["verdicts"]
    bad = [f"{r}={v['result']}" for r, v in verdicts.items() if v["result"] != "pass"]
    lines = [
        line(f"{o['ref']} {o.get('title') or '-'}"),
        line(
            f"board: {o['board'] or '-'}  position: {o['position'] or '-'}  "
            f"score: {'-' if o['score'] is None else format(o['score'], '.2f')}  "
            f"eligible: {'yes' if o['eligible'] else 'no'}"
        ),
        line(
            f"status: {_name(o.get('status'), 'name')} ({_name(o.get('status'), 'category')})  "
            f"type: {_name(o.get('type'), 'name')}  "
            f"priority: {_name(o.get('priority'), 'name')}"
        ),
        line(
            f"assignee: {_name(o.get('assignee'), 'display_name')}  "
            f"estimate: {'-' if o.get('estimate') is None else o['estimate']}  "
            f"due: {o.get('due_date') or '-'}"
        ),
        line("labels: " + (", ".join(str(x) for x in o.get("labels") or []) or "-")),
        line("rules: " + (", ".join(bad) or "all pass")),
    ]
    if o["pinned"] is not None:
        p = o["pinned"]
        lines.append(
            line(
                f"pinned: position {p['pin_position']}"
                + (" (dormant: in no pool)" if p["dormant"] else "")
                + (f" (blocked: {p['blocked_reason']})" if p["blocked"] else "")
            )
        )
    if o["claim"] is not None:
        c = o["claim"]
        lines.append(
            line(f"claimed: {c['holder'] or '-'} until {c['expires_at']} ({c['ticket_state']})")
        )
    if o["skipped"] is not None:
        s = o["skipped"]
        lines.append(line(f"skipped: {s['source']} until {s['until'] or 'unskip'}"))
    fresh = ", ".join(f"{b} {at or 'never'}" for b, at in refreshed.items())
    lines.append(line(f"refreshed: {fresh or '-'}"))
    return lines


def show_text(o: dict[str, Any], refreshed: dict[str, str | None]) -> str:
    """The block ``show`` prints; the description follows a blank line."""
    text = "\n".join(show_lines(o, refreshed)) + "\n"
    if o.get("description"):
        text += "\n" + render.sanitize_text(o["description"]).rstrip("\n") + "\n"
    return text
