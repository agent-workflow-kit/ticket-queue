"""The detail pane's data: sections, lazy comments, the comments cache and the live re-read.

No Textual. The pane is a view over the data ``show`` and ``why`` print: ``load`` runs the same
builders (``cmd_why.why_data``, ``ticketout.show_lines``, ``cmd_why.why_text``) in one read
transaction, so the pane, ``show`` and ``why`` cannot disagree; it never writes. A ticket that is
hidden or no longer stored gives ``None`` (the same answer for both, so the pane tells nothing a
hidden ticket must not tell).

Every line is sanitized here (``render``), and ``cells.wrap`` makes the final safe lines of the
width at draw time. Sizes are bounded: the description at ``DESCRIPTION_MAX`` characters, a
comment at ``COMMENT_MAX``, all comments together at ``COMMENTS_MAX`` (docs/interface.md, TUI,
Detail pane), the history at ``HISTORY_MAX`` records.
"""

from __future__ import annotations

import collections
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .. import cmd_why, gateway, manual, model, render, ticketout, ticketstore
from ..cli import Context
from ..exitcodes import TqError
from ..logs import LogFile, OutOfOrder
from ..store import Store
from ..store import exists as store_exists

SECTIONS = ("facts", "description", "score", "links", "comments", "history")  # keys 1 to 6
TITLES = {
    "facts": "facts",
    "description": "description",
    "score": "score and eligibility",
    "links": "links and blockers",
    "comments": "comments",
    "history": "claim and manual-order history",
}
DESCRIPTION_MAX = 64 * 1024
COMMENT_COUNT = 10
COMMENT_MAX = 8 * 1024
COMMENTS_MAX = 64 * 1024
HISTORY_MAX = 30
MAX_PANE_LINES = 4000  # laid-out lines of the whole pane (a window, never an unbounded wrap)
CACHE_SIZE = 50
HISTORY_EVENTS = frozenset(
    {"claim", "release", "auto_skip", "pin", "unpin", "move", "skip", "unskip", "pin_dropped"}
)


def _line(text: object) -> str:
    return render.sanitize_line(str(text), max_chars=500)


def _name(value: object, field_name: str = "name") -> str:
    if isinstance(value, dict) and value.get(field_name):
        return str(value[field_name])
    return "-"


@dataclass
class Detail:
    ref: str
    site: str
    key: str
    updated: str  # the stored ``updated`` text (part of the comments cache key)
    board: str | None
    sections: dict[str, list[str]] = field(default_factory=dict)  # logical lines, sanitized


def _facts(o: dict[str, Any], refreshed: dict[str, str | None]) -> list[str]:
    lines = ticketout.show_lines(o, refreshed)
    sprints = o.get("sprints") or []
    names = ", ".join(_name(s) for s in sprints if isinstance(s, dict)) if sprints else "-"
    lines += [
        _line(f"reporter: {_name(o.get('reporter'), 'display_name')}"),
        _line(f"sprints: {names}"),
        _line(f"created: {o.get('created') or '-'}  updated: {o.get('updated') or '-'}"),
        _line(f"link: {o.get('url') or '-'}"),
    ]
    if o.get("degraded"):
        lines.append("degraded: ticketctl could not parse this ticket; fields may be missing")
    return lines


def _links(o: dict[str, Any]) -> list[str]:
    blocked = o.get("blocked")
    value = blocked.get("value") if isinstance(blocked, dict) else None
    by = blocked.get("by") if isinstance(blocked, dict) else None
    state = "unknown" if value is None else ("yes" if value else "no")
    lines = [_line(f"blocked: {state}")]
    for key in by if isinstance(by, list) else []:
        lines.append(_line(f"  blocked by: {key}"))
    for name in ("parent", "epic"):
        item = o.get(name)
        if isinstance(item, dict):
            lines.append(
                _line(f"{name}: {item.get('key', '-')} {item.get('title') or ''}".rstrip())
            )
    lines.append("(the link list itself is not stored)")
    return lines


def _description(t: model.StoredTicket | None) -> list[str]:
    text = None if t is None else t.description
    if not text:
        return ["(no description stored)"]
    lines = render.sanitize_text(text[:DESCRIPTION_MAX]).split("\n")
    if len(text) > DESCRIPTION_MAX:
        lines.append(f"({len(text) - DESCRIPTION_MAX} more characters)")
    return lines


def history_line(rec: dict[str, Any]) -> str:
    """One log record of the ticket, as a line (every field passes ``render``)."""
    event = str(rec.get("event"))
    extra: list[str] = []
    for name in ("holder", "reason", "source", "until", "pin_position", "from", "to", "board"):
        if rec.get(name) is not None:
            extra.append(f"{name}={rec[name]}")
    if rec.get("forced"):
        extra.append("forced")
    return _line(f"{rec.get('ts')} {event} {rec.get('actor')} {' '.join(extra)}".rstrip())


def _is_history_of(rec: dict[str, Any], site: str, key: str) -> bool:
    return rec.get("event") in HISTORY_EVENTS and rec.get("site") == site and rec.get("key") == key


def _history_forward(
    log: LogFile, site: str, key: str, should_stop: Callable[[], bool] | None
) -> list[dict[str, Any]] | None:
    """The last ``HISTORY_MAX`` records of the ticket by reading the whole log (oldest first);
    ``None`` when ``should_stop`` ended the scan."""
    kept: collections.deque[dict[str, Any]] = collections.deque(maxlen=HISTORY_MAX)
    records = log.records()
    try:
        for rec in records:
            if should_stop is not None and should_stop():
                return None
            if _is_history_of(rec, site, key):
                kept.append(rec)
    finally:
        close = getattr(records, "close", None)
        if close is not None:
            close()
    return list(kept)


def _history_newest_first(
    log: LogFile, site: str, key: str, should_stop: Callable[[], bool] | None
) -> list[dict[str, Any]] | None:
    """The same records, found by reading from the end and stopping at ``HISTORY_MAX`` matches
    (a line is parsed only when it holds the key's JSON text); ``None`` when ``should_stop`` ended
    the scan. ``logs.OutOfOrder`` when the log's ``seq`` order is not the file order."""
    found: list[dict[str, Any]] = []
    stopped = False

    def stop() -> bool:
        nonlocal stopped
        stopped = stopped or (should_stop is not None and should_stop())
        return stopped

    records = log.records_newest_first(containing=json.dumps(key).encode("ascii"), should_stop=stop)
    try:
        for rec in records:
            if stop():
                return None
            if _is_history_of(rec, site, key):
                found.append(rec)
                if len(found) == HISTORY_MAX:
                    break
        if stopped:  # the reader ended the iteration because the caller is quitting
            return None
    finally:
        records.close()
    found.reverse()
    return found


def history(
    cfg: Any, site: str, key: str, should_stop: Callable[[], bool] | None = None
) -> list[str]:
    """The last ``HISTORY_MAX`` log records of the ticket (claims, pins, moves, skips).

    The log is read from its end and the read stops at ``HISTORY_MAX`` matches (#89: the cost
    follows the ticket's own history, not the log's size, and the lines of other tickets are never
    parsed). A log whose ``seq`` order is not its file order is read whole instead, as it always
    was. ``should_stop`` is checked per record and per window read: when it answers true the
    scan ends at once and the result is empty (the caller is quitting; nothing is cached from it).
    """
    log = LogFile.from_config(cfg)
    try:
        kept = _history_newest_first(log, site, key, should_stop)
    except OutOfOrder:
        kept = _history_forward(log, site, key, should_stop)
    if kept is None:
        return []
    return [history_line(r) for r in kept] or ["(nothing recorded)"]


def load(
    ctx: Context,
    ref: str,
    now: datetime | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> Detail | None:
    """The detail of ``ref`` (``site:KEY``), or ``None`` when it is hidden or no longer stored."""
    when = now or datetime.now(UTC)
    if not store_exists():
        return None
    try:
        with Store.open(now=when) as store, store.read() as conn:
            data, o = cmd_why.why_data(conn, ctx, when, ref)
            stored = model.load_ticket(conn, o["site"], o["key"])
    except TqError as exc:
        if exc.code == "not_found" or (exc.code == "refused" and exc.reason == "hidden"):
            return None
        raise
    updated = o.get("updated")
    detail = Detail(
        ref=o["ref"],
        site=o["site"],
        key=o["key"],
        updated=updated if isinstance(updated, str) else "",
        board=data["board"],
    )
    detail.sections = {
        "facts": _facts(o, data["refreshed_at"]),
        "description": _description(stored),
        "score": cmd_why.why_text(data).splitlines(),
        "links": _links(o),
        "history": history(ctx.cfg, o["site"], o["key"], should_stop),
    }
    return detail


# -- comments --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Comments:
    lines: tuple[str, ...]


def _comment_lines(items: list[Any], total: int) -> list[str]:
    out: list[str] = []
    room = COMMENTS_MAX
    shown = 0
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        body = item.get("body")
        body = body if isinstance(body, str) else ""
        author = _name(item.get("author"), "display_name")
        if room <= 0:
            rest = sum(
                len(x["body"])
                for x in items[i:]
                if isinstance(x, dict) and isinstance(x.get("body"), str)
            )
            out.append(f"({rest} more characters)")
            break
        cut = body[: min(COMMENT_MAX, room)]
        room -= len(cut)
        out.append(_line(f"{author}  {item.get('created') or '-'}"))
        out.extend("  " + x for x in render.sanitize_text(cut).split("\n"))
        if len(body) > len(cut):
            out.append(f"  ({len(body) - len(cut)} more characters)")
        elif item.get("truncated") is True:
            out.append("  (ticketctl cut this comment)")
        out.append("")
        shown += 1
    if total > shown and room > 0:
        out.append(f"({total - shown} more comments)")
    return out or ["(no comments)"]


def load_comments(cfg: Any, site: str, key: str) -> Comments:
    """``ticketctl get --comments 10`` of one ticket (only called when the section opens)."""
    result = gateway.ticketctl(
        ["get", "--site", site, "--comments", str(COMMENT_COUNT), "--fields", "comments", key],
        pass_env=cfg.ticketctl.pass_env,
        config=cfg.ticketctl.config,
        timeout=60.0,
    )
    tickets = result.data.get("tickets") if isinstance(result.data, dict) else None
    if result.returncode != 0 or not isinstance(tickets, list) or not tickets:
        raise TqError(
            "lower_failed",
            f"ticketctl get failed for the comments of {key}",
            details={"lower_error": result.lower_error()},
        )
    block = tickets[0].get("comments") if isinstance(tickets[0], dict) else None
    items = block.get("items") if isinstance(block, dict) else None
    items = items if isinstance(items, list) else []
    total = block.get("total") if isinstance(block, dict) else 0
    total = total if isinstance(total, int) and not isinstance(total, bool) else len(items)
    return Comments(tuple(_comment_lines(items[:COMMENT_COUNT], total)))


class CommentCache:
    """At most ``CACHE_SIZE`` entries by ``(site, key, updated)``; the oldest use goes first."""

    def __init__(self, size: int = CACHE_SIZE) -> None:
        self._size = size
        self._data: collections.OrderedDict[tuple[str, str, str], Comments] = (
            collections.OrderedDict()
        )

    def get(self, key: tuple[str, str, str]) -> Comments | None:
        found = self._data.get(key)
        if found is not None:
            self._data.move_to_end(key)
        return found

    def put(self, key: tuple[str, str, str], value: Comments) -> None:
        self._data[key] = value
        self._data.move_to_end(key)
        while len(self._data) > self._size:
            self._data.popitem(last=False)

    def drop_ticket(self, site: str, key: str) -> None:
        for k in [k for k in self._data if k[:2] == (site, key)]:
            del self._data[k]

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


# -- the live re-read ------------------------------------------------------------------------


def reread(ctx: Context, site: str, key: str) -> tuple[str, str]:
    """``r``: one live ``ticketctl get`` stored through the single writer; the stored id.

    The call runs outside any transaction; the writer ignores a read older than the stored one,
    canonicalizes a moved key and tombstones a ticket the current config hides.
    """
    from .. import liveread

    issued = datetime.now(UTC)
    fetched = liveread.get_ticket(ctx.cfg, site, key)
    manual._check_fetched(fetched, site, key)
    with Store.open(now=datetime.now(UTC)) as store, store.write() as tx:
        written = ticketstore.write_ticket(
            tx,
            fetched,
            read_at=issued,
            hidden=manual._hidden(ctx),
            requested_key=fetched.get("requested_key"),
        )
    return written.site, written.key
