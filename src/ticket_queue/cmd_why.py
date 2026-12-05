"""``why KEY``: explain one stored ticket's score, verdicts and position (issue #24).

Registered in ``cli.HANDLERS`` by name. Reads the store only (never ticketctl), in one read
transaction, through the same view as ``list`` and ``show`` (``cmd_show.locate``,
``readview.load``, ``ticketout.ticket_object``), so position, score, pin, skip and claim agree
with them. Not found is exit 10, an ambiguous key exit 21, a hidden ticket exit 20 ``refused``
(never described).

Signals come from ``Score.terms``: the raw text (already sanitized and cut to 200 characters by
``scoring``), the normalized value and the contribution rounded half up to 4 decimals, the exact
weight. A ticket in no pool is explained with the built-in default rules and weights but has no
board, score or position (``deterministic_score`` and ``effective_score`` are null).

``rerank`` is the stored result's say about the ticket (position, reason, age, whether it applied),
null when no result names it; ``rerank_summary`` is the board's (``ticketout.rerank_summary``).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from . import fetch, readview, render, ticketout
from .cli import Context, Outcome
from .cmd_show import locate
from .scoring import Term, round_half_up
from .store import Store


def _signal(t: Term) -> dict[str, Any]:
    return {
        "signal": t.signal,
        "raw": t.raw,
        "normalized": None if t.normalized is None else float(round_half_up(t.normalized, 4)),
        "weight": float(t.weight),
        "contribution": float(round_half_up(t.contribution, 4)),
        "shown": t.state,
    }


def _claim_warnings(o: dict[str, Any]) -> list[dict[str, Any]]:
    """What a live claim says about its ticket: it is done, reassigned or skipped."""
    claim = o["claim"]
    if claim is None:
        return []
    key = o["key"]
    out: list[dict[str, Any]] = []
    if claim["ticket_state"] == "done":
        out.append({"code": "ticket_done", "key": key, "message": "the claimed ticket is done"})
    if claim["ticket_state"] == "reassigned":
        out.append(
            {
                "code": "reassigned",
                "key": key,
                "message": "the claimed ticket is assigned to someone else",
            }
        )
    if o["skipped"] is not None:
        out.append(
            {"code": "ticket_skipped", "key": key, "message": "the claimed ticket is skipped"}
        )
    return out


def _last_failure(conn: Any, site: str, key: str) -> str | None:
    row = conn.execute(
        "SELECT last_failure_at FROM ticket_state WHERE site = ? AND key = ?", (site, key)
    ).fetchone()
    raw = None if row is None else row[0]
    return raw if fetch.parse_ts(raw) is not None else None


def why_data(
    conn: Any, ctx: Context, now: datetime, arg: str, notes: list[str] | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(why output, ticket object)`` of ``arg`` in one read transaction (``why`` and the TUI).

    ``notes``, when given, receives the command's stderr notes (``readview.unreadable_note``).
    """
    view, ranked, names = locate(conn, ctx, now, arg)
    if notes is not None:
        notes.extend(readview.unreadable_note(view))
    o = ticketout.ticket_object(conn, ctx, view, ranked, reasons=True)
    c = ranked.candidate
    joined = view.of(ranked)
    states = ticketout.board_states(conn, ctx, view, names)
    last_failure = _last_failure(conn, c.ticket.site, c.ticket.key)
    ticket: dict[str, Any] = {k: o[k] for k in ("key", "site", "requested_keys", "ref") if k in o}
    for k in ("title", "status"):
        if o.get(k) is not None:
            ticket[k] = o[k]
    claim = o["claim"]
    data: dict[str, Any] = {
        "ticket": ticket,
        "board": c.board,
        "signals": [_signal(t) for t in c.score.terms],
        "deterministic_score": None if c.board is None else float(c.score.total),
        "effective_score": None if c.board is None else float(c.effective),
        "position": ranked.position,
        "eligible": o["eligible"],
        "verdicts": o["verdicts"],
        "reasons": o["reasons"],
        "pin": o["pinned"],
        "skip": o["skipped"],
        "claim": claim,
        "claim_state": None if claim is None else claim["ticket_state"],
        "failures": {"consecutive_failures": joined.failures, "last_failure_at": last_failure},
        "rerank": o["rerank"],
        "rerank_summary": None if c.board is None else ticketout.rerank_summary(view, ctx, c.board),
        "warnings": o["warnings"] + _claim_warnings(o) + readview.unreadable_warnings(view),
        **ticketout.freshness(states),
    }
    return data, o


def why(ctx: Context) -> Outcome:
    now = datetime.now(UTC)
    notes: list[str] = []
    with Store.open(now=now) as store, store.read() as conn:
        data, _ = why_data(conn, ctx, now, ctx.args.key, notes)
    return Outcome(data=data, text=why_text(data), notes=notes)


def _num(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def _rerank_line(ref: dict[str, Any] | None) -> str:
    if ref is None:
        return "rerank: none"
    state = "applied" if ref["applied"] else "not applied"
    where = "excluded" if ref["excluded"] else f"position {ref['position']}"
    return f"rerank: {state}, {where}, {ref['age_s']}s old: {ref['reason']}"


def why_text(d: dict[str, Any]) -> str:
    line = render.sanitize_line
    t = d["ticket"]
    lines = [
        line(f"{t['ref']} {t.get('title') or '-'}"),
        line(
            f"board: {d['board'] or '-'}  position: {d['position'] or '-'}  "
            f"eligible: {'yes' if d['eligible'] else 'no'}"
        ),
        line(
            f"score: {_num(d['effective_score'])}  deterministic: {_num(d['deterministic_score'])}"
        ),
        "signals:",
    ]
    for s in d["signals"]:
        norm = "-" if s["normalized"] is None else f"{s['normalized']:.4f}"
        raw = "-" if s["raw"] is None else s["raw"]
        lines.append(
            line(
                f"  {s['signal']:<9} {s['shown']:<7} raw={raw}"
                f"  normalized={norm}  weight={s['weight']:g}  contribution={s['contribution']:.2f}"
            )
        )
    bad = [f"{r}={v['result']}" for r, v in d["verdicts"].items() if v["result"] != "pass"]
    lines.append(line("rules: " + (", ".join(bad) or "all pass")))
    if d["reasons"]:
        lines.append(line("excluded: " + ", ".join(d["reasons"])))
    pin = d["pin"]
    if pin is not None:
        lines.append(
            line(
                f"pinned: position {pin['pin_position']}"
                + (" (dormant: in no pool)" if pin["dormant"] else "")
                + (f" (blocked: {pin['blocked_reason']})" if pin["blocked"] else "")
                + (f" until {pin['expires_at']}" if pin["expires_at"] else "")
            )
        )
    skip = d["skip"]
    if skip is not None:
        reason = f": {skip['reason']}" if skip.get("reason") else ""
        lines.append(line(f"skipped: {skip['source']} until {skip['until'] or 'unskip'}{reason}"))
    claim = d["claim"]
    if claim is not None:
        lines.append(
            line(
                f"claimed: {claim['holder'] or '-'} until {claim['expires_at']} "
                f"({claim['ticket_state']})"
            )
        )
    f = d["failures"]
    lines.append(
        line(f"failures: {f['consecutive_failures']} (last: {f['last_failure_at'] or 'never'})")
    )
    lines.append(line(_rerank_line(d["rerank"])))
    for w in d["warnings"]:
        lines.append(line(f"warning: {w['code']}: {w.get('message', '')}"))
    fresh = ", ".join(f"{b} {at or 'never'}" for b, at in d["refreshed_at"].items())
    lines.append(line(f"refreshed: {fresh or '-'}"))
    return "\n".join(lines) + "\n"
