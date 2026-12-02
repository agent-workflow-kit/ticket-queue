"""The text of the one-line bars of the screen (no Textual): board tabs, query line, status.

Everything here is untrusted-safe by construction: ticket text never reaches these lines (only
counts, names of configured boards, the query the user typed, tool-written codes), and the caller
cuts every line to the terminal width with ``cells.fit`` anyway.
"""

from __future__ import annotations

from .snapshot import Request, Snapshot
from .state import ListState


def tabs_line(boards: list[str], current: str | None) -> str:
    """``all | [zeta] | mid``: the board tabs, the current one in brackets."""
    names = ["all", *boards]
    here = "all" if current is None else current
    return " | ".join(f"[{n}]" if n == here else n for n in names)


def query_line(request: Request, state: ListState) -> str:
    parts = [f"query: {request.query or '(none: ranked order)'}"]
    if request.quick:
        parts.append(f"filter: {request.quick}")
    if request.show_all:
        parts.append("all tickets")
    if state.sort_column is not None:
        parts.append(f"sort: {state.sort_column} {state.arrow(state.sort_column)}")
    return "  ".join(parts)


def empty_text(snapshot: Snapshot) -> str:
    """What the table says when it has no rows."""
    if snapshot.store_missing:
        return "no tickets: nothing has been refreshed yet (run: ticket-queue refresh)"
    never = [b.name for b in snapshot.boards if b.refreshed_at is None and b.status != "excluded"]
    if never and snapshot.universe == 0:
        return f"no tickets: never refreshed: {', '.join(never)} (run: ticket-queue refresh)"
    if snapshot.universe == 0:
        return "no tickets"
    return "no ticket matches the query"


def board_freshness(snapshot: Snapshot, current: str | None) -> str:
    """``refreshed <time>`` / ``never refreshed`` / ``stale: <code>`` for the board of the tab."""
    boards = [b for b in snapshot.boards if current in (None, b.name)]
    bad = [b for b in boards if b.code is not None]
    if bad:
        return f"stale: {bad[0].code}"
    if any(b.refreshed_at is None for b in boards):
        return "never refreshed"
    if not boards:
        return ""
    oldest = min(b.refreshed_at or "" for b in boards)
    return f"refreshed {oldest}" + (" (stale)" if any(b.stale for b in boards) else "")


def status_line(
    snapshot: Snapshot | None,
    state: ListState,
    current: str | None,
    message: str,
    *,
    refreshing: bool = False,
) -> str:
    if message:
        return f"{message}  [refreshing]" if refreshing else message
    if snapshot is None:
        return "loading..."
    unknown = f", {snapshot.unknown} unknown" if snapshot.unknown else ""
    where = f"{state.cursor + 1}/{len(state.rows)}  " if state.rows else ""
    parts = [f"{where}{snapshot.matched} of {snapshot.universe} match{unknown}"]
    fresh = board_freshness(snapshot, current)
    if fresh:
        parts.append(fresh)
    row = state.current
    if row is not None and row.reasons:
        parts.append("excluded: " + ", ".join(row.reasons))
    if refreshing:
        parts.append("[refreshing]")
    parts.append("? help")
    return "  ".join(parts)
