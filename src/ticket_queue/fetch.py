"""The fetch phase of a board's refresh (docs/interface.md, refresh, step 1).

``fetch_board`` makes every ``ticketctl search`` call of one board, holds the pages in memory and
returns a plain ``FetchResult`` for the commit phase. It never opens a store transaction (it has no
store parameter), so no write transaction is open while ticketctl runs; the caller reads the
board's ``BoardState`` first (``load_board_state``) and closes that read.

ticketctl's output is untrusted. Nothing from it reaches argv or the environment except a cursor,
and a cursor is first matched against the base64url grammar (at most 4096 characters). Config
values (query name, types, labels) are checked for control characters and always travel as one
``--flag=value`` argv element, so a value that starts with ``-`` is never taken for a flag and no
shell is involved. Strict caps: at most 500 tickets a page, ``refresh.max_pages`` calls (a cursor
restart counts), 64 MiB of output over the whole fetch, an overall wall-clock deadline, a cursor
may not repeat, and a ticket of another site fails the fetch.

Failures are plain data (``FetchFailure``) so the commit phase and the failure table (#19) decide
what to do; only ``tool_missing`` propagates as ``TqError`` (no board is processed then).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from . import gateway, grammars
from .config_model import BoardSource, Refresh, Ticketctl
from .exitcodes import TqError
from .hiddenrules import HiddenRules

PAGE_LIMIT = 500
FIELDS = (
    "key,title,type,status,assignee,reporter,priority,estimate,sprints,parent,epic,labels,"
    "due_date,created,updated,blocked,url,incomplete"
)  # no ``description``: a rich-text page could fail the whole board
MAX_CURSOR = 4096
MAX_TOTAL_BYTES = gateway.MAX_OUTPUT  # output of all calls of one fetch together
DEFAULT_DEADLINE_S = 1800.0  # wall-clock bound of one board's whole fetch
MAX_RETRY_AFTER_S = 86400
VALUE_MAX = 256
TEXT_MAX = 64  # untrusted ticketctl code and reason, as the lower_error schema

_CURSOR = re.compile(r"[A-Za-z0-9_-]+={0,2}")
_TS = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_CURSOR_CODES = frozenset({"cursor_expired", "cursor_invalid"})
_MIN_WATERMARK = datetime(1970, 1, 1, tzinfo=UTC)

Outcome = Literal["complete", "truncated", "failed"]
ModeKind = Literal["full", "incremental"]


# --- source hash and mode ---------------------------------------------------------------------


def _normalized_source(source: BoardSource) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in type(source).model_fields:
        value = getattr(source, name)
        if value is None:
            continue
        out[name] = value if isinstance(value, str) else sorted(set(value))
    return out


def source_hash(site: str, source: BoardSource, hidden: HiddenRules) -> str:
    """sha256 of the site, the normalized source and the normalized ``hidden.*`` lists."""
    projects, labels = hidden.normalized()
    doc = {
        "site": site,
        "source": _normalized_source(source),
        "hidden": {"projects": list(projects), "labels": list(labels)},
    }
    text = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class BoardState:
    """The stored ``boards`` columns the fetch needs (stored text, ``format_ts`` form)."""

    source_hash: str | None
    watermark: str | None
    last_full_at: str | None


def load_board_state(conn: sqlite3.Connection, name: str) -> BoardState | None:
    row = conn.execute(
        "SELECT source_hash, watermark, last_full_at FROM boards WHERE name = ?", (name,)
    ).fetchone()
    return None if row is None else BoardState(row[0], row[1], row[2])


@dataclass(frozen=True)
class Mode:
    kind: ModeKind
    reason: str  # requested, first, source_changed, full_every, clock, incremental
    source_changed: bool = False  # the stored source_hash differs (the caller drops the re-rank)


def parse_ts(text: Any) -> datetime | None:
    if not isinstance(text, str) or _TS.fullmatch(text) is None:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def choose_mode(
    state: BoardState | None,
    current_hash: str,
    now: datetime,
    *,
    full: bool = False,
    full_every: str,
) -> Mode:
    """Incremental unless a full rebuild is due (the five triggers of the interface)."""
    changed = (
        state is not None and state.source_hash is not None and state.source_hash != current_hash
    )
    if full:
        return Mode("full", "requested", changed)
    if state is None or state.source_hash is None:
        return Mode("full", "first", False)
    watermark = parse_ts(state.watermark)
    last_full = parse_ts(state.last_full_at)
    if watermark is None or last_full is None or watermark < _MIN_WATERMARK:
        return Mode("full", "first", changed)
    if changed:
        return Mode("full", "source_changed", True)
    if last_full > now:  # the clock stepped back: do not trust the age
        return Mode("full", "clock", False)
    if now - last_full >= grammars.parse_duration(full_every, "refresh.full_every"):
        return Mode("full", "full_every", False)
    return Mode("incremental", "incremental", False)


# --- the search invocation -----------------------------------------------------------------------


def check_source(source: BoardSource) -> None:
    """Refuse a config value that could not be one plain argv element (``ValueError``)."""
    values: list[str] = []
    if source.query is not None:
        values.append(source.query)
    for items in (source.types, source.labels):
        values.extend(items or ())
    for value in values:
        if not value or len(value) > VALUE_MAX or not value.isprintable():
            raise ValueError("a source value is empty, too long or has a control character")


def _ts_arg(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def search_args(
    site: str,
    source: BoardSource,
    *,
    since: datetime | None = None,
    cursor: str | None = None,
) -> list[str]:
    """The arguments after ``ticketctl --json`` for one search call of this board."""
    check_source(source)
    args = ["--site", site, "search"]
    if source.query is not None:
        args.append(f"--query={source.query}")
    else:
        for flag, values in (
            ("project", source.projects),
            ("type", source.types),
            ("label", source.labels),
            ("assignee", source.assignee),
            ("sprint", source.sprint),
        ):
            args += [f"--{flag}={v}" for v in values or ()]
        args += ["--status-category", "new", "--status-category", "indeterminate"]
    args += ["--limit", str(PAGE_LIMIT), "--fields", FIELDS]
    if since is not None:
        args += ["--order-by", "updated:asc", f"--updated-since={_ts_arg(since)}"]
    if cursor is not None:
        if len(cursor) > MAX_CURSOR or _CURSOR.fullmatch(cursor) is None:
            raise ValueError("not a cursor")
        args.append(f"--cursor={cursor}")
    return args


# --- results ------------------------------------------------------------


@dataclass(frozen=True)
class FetchFailure:
    """Why a fetch failed (the board's status is the failure table's, #19).

    ``kind``: ``ticketctl`` (it answered with an error or a bad exit), ``gateway`` (deadline,
    output cap of one call or of the whole fetch, spawn failure of one call; one reason, one
    kind), ``invalid_response`` (hostile or malformed output; ``reason`` names the check) or
    ``invalid_config`` (a source value no argv could carry). ``code`` and ``reason`` are
    ticketctl's own for ``ticketctl`` (cut to 64 printable characters, as the output is untrusted)
    and the gateway's for ``gateway``; ``lower_error`` is the interface's ``lower_error`` object
    when ticketctl ran.
    """

    kind: str
    code: str | None = None
    reason: str | None = None
    message: str = ""
    lower_error: dict[str, Any] | None = None
    retry_after_s: int | None = None
    tq_error: TqError | None = None
    token_env: str | None = None  # ticketctl's ``details.token_env`` when it is an env var name

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "code": self.code,
            "reason": self.reason,
            "message": self.message,
            "lower_error": self.lower_error,
            "retry_after_s": self.retry_after_s,
        }


@dataclass(frozen=True)
class FetchedTicket:
    """One ticket as ticketctl returned it, with the time of the page call that read it."""

    key: str  # canonical upper-case key, grammar-checked
    raw: dict[str, Any]  # for ``ticketstore.write_ticket(tx, raw, read_at=...)``
    read_at: datetime


@dataclass(frozen=True)
class FetchResult:
    board: str
    site: str
    mode: ModeKind
    mode_reason: str
    source_changed: bool
    source_hash: str
    outcome: Outcome
    started_at: datetime  # taken before the board's first call
    tickets: tuple[FetchedTicket, ...] = ()  # empty when failed
    pages: int = 0  # ticketctl calls made (a restart's calls included)
    restarts: int = 0
    duplicates: int = 0  # tickets seen on more than one page (the later read is kept)
    outside_set: int = 0  # tickets dropped for a project the source did not ask for
    since: str | None = None  # the ``--updated-since`` value used
    failure: FetchFailure | None = None
    max_updated: datetime | None = None

    @property
    def watermark(self) -> datetime | None:
        """The new watermark, or ``None`` to leave it unchanged.

        A complete fetch: the time before the first call. A truncated incremental fetch: the largest
        valid ``updated`` returned, never later than the start of the fetch (an ``updated`` in
        the future must not move the watermark ahead of the clock). The commit never moves a stored
        watermark backward: it stores ``min(max(stored, this), started_at)``. A failed fetch or a
        truncated full rebuild: unchanged.
        """
        if self.outcome == "complete":
            return self.started_at
        if self.outcome == "truncated" and self.mode == "incremental":
            return None if self.max_updated is None else min(self.max_updated, self.started_at)
        return None

    @property
    def completes_full_rebuild(self) -> bool:
        """A complete full rebuild: step 4 (remove) runs and ``last_full_at`` is set."""
        return self.outcome == "complete" and self.mode == "full"


# --- the fetch --------------------------------------------------------------


class _Stop(Exception):
    def __init__(self, failure: FetchFailure) -> None:
        super().__init__(failure.kind)
        self.failure = failure


def _invalid(reason: str, message: str) -> FetchFailure:
    return FetchFailure(
        "invalid_response",
        reason=reason,
        message=message,
        tq_error=TqError("lower_failed", f"ticketctl returned an unusable search page: {message}"),
    )


def _retry_after(error: dict[str, Any]) -> int | None:
    value = error.get("retry_after_s")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return None if value < 0 else min(value, MAX_RETRY_AFTER_S)


def _token_env(error: dict[str, Any]) -> str | None:
    """``details.token_env`` of an error, only when it is a plain environment variable name."""
    details = error.get("details")
    value = details.get("token_env") if isinstance(details, dict) else None
    if isinstance(value, str) and _ENV_NAME.fullmatch(value):
        return value
    return None


def _text(value: Any) -> str | None:
    """An untrusted code or reason: printable characters only, at most 64."""
    if not isinstance(value, str):
        return None
    return "".join(c for c in value if c.isprintable())[:TEXT_MAX]


def _size(text: str) -> int:
    """UTF-8 size of a decoded stream (a byte the gateway could not decode counts as one)."""
    return len(text.encode("utf-8", errors="replace"))


def _check_page(
    data: dict[str, Any] | None, seen_cursors: set[str]
) -> tuple[list[dict[str, Any]], str | None]:
    if data is None:
        raise _Stop(_invalid("not_json", "the output is not one JSON object"))
    items, truncated, cursor = data.get("tickets"), data.get("truncated"), data.get("next", ...)
    if not isinstance(items, list) or not isinstance(truncated, bool) or cursor is ...:
        raise _Stop(_invalid("bad_page", "tickets, truncated or next is missing or mistyped"))
    if len(items) > PAGE_LIMIT:
        raise _Stop(_invalid("too_many_tickets", f"a page has more than {PAGE_LIMIT} tickets"))
    if cursor is not None:
        if not isinstance(cursor, str) or len(cursor) > MAX_CURSOR or not _CURSOR.fullmatch(cursor):
            raise _Stop(_invalid("bad_cursor", "the next cursor is not base64url"))
        if cursor in seen_cursors:
            raise _Stop(_invalid("cursor_loop", "a cursor came back twice"))
    elif truncated:
        raise _Stop(_invalid("no_cursor", "truncated without a next cursor"))
    return items, cursor


def _check_ticket(raw: Any, site: str) -> str:
    if not isinstance(raw, dict):
        raise _Stop(_invalid("bad_ticket", "a ticket is not an object"))
    try:
        found_site = grammars.site_name(raw.get("site"), "a ticket site")  # type: ignore[arg-type]
        key = grammars.ticket_key(raw.get("key"), "a ticket key")  # type: ignore[arg-type]
    except TqError:
        raise _Stop(_invalid("bad_ticket", "a ticket has a bad site or key")) from None
    if found_site != site:
        raise _Stop(_invalid("outside_set", "a ticket belongs to another site"))
    return key


def _since(state: BoardState | None, overlap: str, now: datetime) -> datetime:
    assert state is not None
    watermark = parse_ts(state.watermark)
    assert watermark is not None
    since = min(watermark, now) - grammars.parse_duration(overlap, "refresh.overlap")
    return max(since, _MIN_WATERMARK)


def fetch_board(
    *,
    board: str,
    site: str,
    source: BoardSource,
    hidden: HiddenRules,
    state: BoardState | None,
    refresh: Refresh,
    ticketctl: Ticketctl,
    full: bool = False,
    now: Callable[[], datetime],
    monotonic: Callable[[], float] = time.monotonic,
    deadline_s: float = DEFAULT_DEADLINE_S,
) -> FetchResult:
    """Read the board's pool through ticketctl and return it in memory (no store access)."""
    if refresh.max_pages < 1:
        raise ValueError("refresh.max_pages must be at least 1")
    digest = source_hash(site, source, hidden)
    started = now()
    mode = choose_mode(state, digest, started, full=full, full_every=refresh.full_every)
    since = _since(state, refresh.overlap, started) if mode.kind == "incremental" else None

    def result(outcome: Outcome, **kw: Any) -> FetchResult:
        return FetchResult(
            board, site, mode.kind, mode.reason, mode.source_changed, digest, outcome, started,
            since=None if since is None else _ts_arg(since), **kw,
        )  # fmt: skip

    try:
        check_source(source)
    except ValueError as exc:
        return result("failed", failure=FetchFailure("invalid_config", message=str(exc)))

    allowed = {p.upper() for p in source.projects} if source.projects else None
    t0 = monotonic()
    calls = restarts = total_bytes = 0
    by_key: dict[str, FetchedTicket] = {}
    duplicates = outside = 0
    cursor: str | None = None
    seen: set[str] = set()
    truncated = False
    try:
        while True:
            if calls >= refresh.max_pages:
                truncated = True
                break
            remaining = deadline_s - (monotonic() - t0)
            if remaining <= 0:
                raise _Stop(
                    FetchFailure(
                        "gateway",
                        code="lower_failed",
                        reason="deadline",
                        message="the fetch exceeded its deadline",
                        tq_error=TqError(
                            "lower_failed",
                            f"the fetch of board {board} exceeded {deadline_s:g} seconds",
                            reason="deadline",
                        ),
                    )
                )
            read_at = now()
            args = search_args(site, source, since=since, cursor=cursor)
            try:
                res = gateway.ticketctl(
                    args,
                    pass_env=ticketctl.pass_env,
                    config=ticketctl.config,
                    timeout=min(gateway.DEFAULT_TIMEOUT, remaining),
                )
            except TqError as exc:
                if exc.code == "tool_missing":
                    raise
                raise _Stop(
                    FetchFailure(
                        "gateway", code=exc.code, reason=exc.reason, message=exc.message,
                        tq_error=exc,
                    )
                ) from exc  # fmt: skip
            calls += 1
            if res.returncode != 0 or res.error is not None:
                error = res.error or {}
                code, reason = _text(error.get("code")), _text(error.get("reason"))
                if (
                    cursor is not None
                    and not restarts
                    and calls < refresh.max_pages
                    and _CURSOR_CODES & {code, reason}
                ):
                    restarts += 1  # once: start over without a cursor, keeping the call count
                    cursor = None
                    seen.clear()
                    by_key.clear()
                    duplicates = outside = 0
                    continue
                raise _Stop(
                    FetchFailure(
                        "ticketctl", code=code, reason=reason,
                        message=f"ticketctl search failed with exit {res.returncode}",
                        lower_error=res.lower_error(), retry_after_s=_retry_after(error),
                        token_env=_token_env(error),
                    )
                )  # fmt: skip
            total_bytes += _size(res.stdout) + _size(res.stderr)
            if total_bytes > MAX_TOTAL_BYTES:
                raise _Stop(
                    FetchFailure(
                        "gateway", code="lower_failed", reason="output_too_large",
                        message="the pages together exceed the output cap",
                        tq_error=TqError(
                            "lower_failed",
                            f"ticketctl printed more than {MAX_TOTAL_BYTES} bytes in one fetch",
                            reason="output_too_large",
                        ),
                    )
                )  # fmt: skip
            items, nxt = _check_page(res.data, seen)
            for raw in items:
                key = _check_ticket(raw, site)
                if allowed is not None and key.rsplit("-", 1)[0].upper() not in allowed:
                    outside += 1
                    continue
                if key in by_key:
                    duplicates += 1
                    del by_key[key]  # re-insert: the later read wins, order is last-read order
                by_key[key] = FetchedTicket(key, raw, read_at)
            if nxt is None:
                break
            seen.add(nxt)
            cursor = nxt
    except _Stop as stop:
        return result("failed", pages=calls, restarts=restarts, failure=stop.failure)

    tickets = tuple(by_key.values())
    latest = [t for t in (parse_ts(t.raw.get("updated")) for t in tickets) if t is not None]
    return result(
        "truncated" if truncated else "complete",
        tickets=tickets,
        pages=calls,
        restarts=restarts,
        duplicates=duplicates,
        outside_set=outside,
        max_updated=max(latest) if latest else None,
    )
