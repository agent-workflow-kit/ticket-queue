"""One consistent read of the store for the list: the rows, the counts and the boards (no Textual).

``load`` is the TUI's ``list``: one read transaction (``readview.load``), the query of
``listquery`` over the same set ``list`` would print (the candidates, or with ``show_all`` every
ticket an enabled board owns), the board states of ``boardstate``. It never writes, never calls
ticketctl and creates no store (a missing store is an empty snapshot). A refresh that commits
meanwhile changes nothing already read: the snapshot is built from one transaction and replaced
as a whole by the caller. Hidden tickets never reach it (``readview``), so they appear in no row,
count or position.

It runs in a worker thread: it touches no widget and holds no global state.
"""

from __future__ import annotations

import argparse
import dataclasses
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .. import boardstate, listquery, readview, ticketout
from ..cli import Context
from ..ordering import Ranked, sort_ranked
from ..query import join, parse
from ..store import Store
from ..store import exists as store_exists
from . import queryform
from .rows import Row, make_row


@dataclass(frozen=True)
class Request:
    board: str | None = None  # None: every selected board
    query: str = ""  # the whole query (it starts as the configured default query)
    quick: str = ""  # the ``/`` filter: title, key or label contains
    show_all: bool = False  # ``a``: the ineligible too, with their reasons


@dataclass(frozen=True)
class BoardInfo:
    name: str
    site: str | None
    status: str
    refreshed_at: str | None
    stale: bool
    code: str | None  # ``lower_error.code`` or ``error.code`` of a failed refresh
    source: dict[str, Any]
    warnings: tuple[str, ...] = ()


@dataclass
class Snapshot:
    request: Request
    now: datetime
    rows: list[Row]
    universe: int  # tickets the query ran over
    unknown: int  # tickets the query left unknown
    boards: list[BoardInfo]
    store_missing: bool = False
    warnings: list[str] = field(default_factory=list)
    # The evaluated pool, kept for the panel's counts (never shown, never sent anywhere).
    pool_view: readview.View | None = None
    pool_items: list[Ranked] = field(default_factory=list)

    @property
    def matched(self) -> int:
        return len(self.rows)


@dataclass(frozen=True)
class Preview:
    matched: int
    unknown: int
    universe: int


def board_names(ctx: Context) -> list[str]:
    """The enabled boards of the selected site, in config order (the tabs)."""
    return readview.select_boards(dataclasses.replace(ctx, args=argparse.Namespace(board=None)))


def compile_request(request: Request) -> listquery.Compiled:
    """The effective query: the line joined with the quick filter. ``TqError`` when invalid."""
    query = parse(request.query)
    if request.quick:
        query = join(query, parse(f"text LIKE {queryform.like_literal(request.quick)}"))
    return listquery.Compiled(query, request.query or None)


def _wanted(view: readview.View, show_all: bool) -> list[Ranked]:
    if show_all:
        return list(view.ranked)
    return [r for r in view.ranked if r.position is not None]


def _code(state: dict[str, Any]) -> str | None:
    error = state.get("error")
    if not isinstance(error, dict):
        return None
    lower = state.get("lower_error")
    if isinstance(lower, dict) and isinstance(lower.get("code"), str):
        return str(lower["code"])
    code = error.get("code")
    return code if isinstance(code, str) else None


def _info(state: dict[str, Any]) -> BoardInfo:
    return BoardInfo(
        name=state["board"],
        site=state.get("site"),
        status=state["status"],
        refreshed_at=state.get("refreshed_at"),
        stale=bool(state.get("stale")),
        code=_code(state),
        source=dict(state.get("source") or {}),
        warnings=tuple(str(w.get("code")) for w in state.get("warnings", [])),
    )


def load(ctx: Context, request: Request, now: datetime | None = None) -> Snapshot:
    """The snapshot for ``request`` at ``now`` (default: the clock), from one read transaction."""
    when = now or datetime.now(UTC)
    compiled = compile_request(request)  # a bad query is refused before anything is read
    names = [request.board] if request.board else board_names(ctx)
    if not store_exists():
        states = [boardstate.board_state(None, ctx.cfg, n, when) for n in names]
        return Snapshot(request, when, [], 0, 0, [_info(s) for s in states], store_missing=True)
    with Store.open(now=when) as store, store.read() as conn:
        view = readview.load(conn, ctx, when, names)
        states = ticketout.board_states(conn, ctx, view, names)
    infos = [_info(s) for s in states]
    codes = {i.name: i.code for i in infos if i.code is not None}
    items = _wanted(view, request.show_all)
    kept, unknown = listquery.partition(view, items, compiled)
    ordered = sort_ranked(kept, compiled.query, fields=lambda r: listquery.accessor(view, r))
    rows = [make_row(view, r, codes) for r in ordered]
    return Snapshot(
        request, when, rows, len(items), unknown, infos, pool_view=view, pool_items=items
    )


def preview(snapshot: Snapshot, request: Request) -> Preview:
    """How many tickets of this snapshot's pool ``request``'s query keeps and leaves unknown.

    Pure (no store): the panel calls it while the user types. ``TqError`` for an invalid query.
    """
    compiled = compile_request(request)
    if snapshot.pool_view is None:
        return Preview(0, 0, 0)
    kept, unknown = listquery.partition(snapshot.pool_view, snapshot.pool_items, compiled)
    return Preview(len(kept), unknown, len(snapshot.pool_items))
