"""The stored re-rank results and the per-board run state (docs/interface.md, Re-rank triggers).

``rerank_results`` (v1) holds at most one validated result per board: saving one replaces the
board's others, and a failed run deletes them (a failure leaves the deterministic order). The
``result_json`` of a row is ``{"ranking": [{key, reason}], "excluded": [...], "skill_marker"?}``
(``refresh.delete_rerank_naming`` matches only ``ranking[].key`` and ``excluded[].key``). Reasons
were sanitized when the output was validated; a stored value that does not read back as that shape
is no result at all (never an error).

The state of a board's runs (the last start, the consecutive failures, the next automatic attempt
allowed, the last outcome) lives in ``meta`` under ``rerank_state:<board>`` as JSON, so no migration
is needed; ``rerank_runs`` (v1) counts started runs per local day, for every board together.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

from ..fetch import parse_ts
from ..store import Tx, format_ts, get_meta
from .output_doc import Output

STATE_PREFIX = "rerank_state:"
BACKOFF_CAP = timedelta(hours=24)
COST_KEY = "rerank_cost"
_MICRO = Decimal(1_000_000)
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
# a stored day further ahead than this is a clock that jumped (or a damaged row), not a later day
_DAY_HORIZON = timedelta(days=2)


@dataclass(frozen=True)
class Entry:
    key: str
    reason: str


@dataclass(frozen=True)
class Stored:
    board: str
    input_hash: str
    run_id: str | None
    ranking: tuple[Entry, ...]
    excluded: tuple[Entry, ...]
    validated_at: datetime
    expires_at: datetime | None
    sandbox_active: bool | None
    duration_ms: int | None
    cost_usd: float | None

    def expired(self, now: datetime) -> bool:
        return self.expires_at is not None and now >= self.expires_at

    def age_s(self, now: datetime) -> int:
        return max(0, int((now - self.validated_at).total_seconds()))


# -- results ------------------------------------------------------------------------------------


def encode(output: Output) -> str:
    doc: dict[str, Any] = {
        "ranking": [{"key": e.key, "reason": e.reason} for e in output.ranking],
        "excluded": [{"key": e.key, "reason": e.reason} for e in output.excluded],
    }
    if output.skill_marker is not None:
        doc["skill_marker"] = output.skill_marker
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _entries(raw: object) -> tuple[Entry, ...] | None:
    if not isinstance(raw, list):
        return None
    out: list[Entry] = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"key", "reason"}:
            return None
        key, reason = item["key"], item["reason"]
        if not isinstance(key, str) or not isinstance(reason, str):
            return None
        out.append(Entry(key, reason))
    return tuple(out)


def decode(text: object) -> tuple[tuple[Entry, ...], tuple[Entry, ...]] | None:
    """(ranking, excluded) of a stored ``result_json``, or None when it is not that shape.

    A key may appear once in the two lists together; anything else is unreadable.
    """
    try:
        if isinstance(text, (bytes, memoryview)):
            text = bytes(text).decode("utf-8")
        if not isinstance(text, str):
            return None
        doc = json.loads(text)
    except (ValueError, RecursionError):  # not UTF-8, not JSON, or nested past the parser
        return None
    if not isinstance(doc, dict):
        return None
    ranking = _entries(doc.get("ranking"))
    excluded = _entries(doc.get("excluded", []))
    if ranking is None or excluded is None:
        return None
    keys = [e.key for e in (*ranking, *excluded)]
    if len(set(keys)) != len(keys):
        return None
    return ranking, excluded


def latest(conn: sqlite3.Connection, board: str) -> Stored | None:
    """The newest readable result of ``board`` (an expired one is returned: ``expired`` says so)."""
    rows = conn.execute(
        "SELECT input_hash, run_id, CAST(result_json AS BLOB), validated_at, sandbox_active, "
        "duration_ms, cost_usd, expires_at FROM rerank_results WHERE board = ? "
        "ORDER BY validated_at DESC, input_hash",
        (board,),
    ).fetchall()
    for input_hash, run_id, text, validated, sandbox, duration, cost, expires in rows:
        parts = decode(text)
        made = parse_ts(validated)
        if parts is None or made is None:
            continue
        stop = None if expires is None else parse_ts(expires)
        if expires is not None and stop is None:
            continue
        return Stored(
            board,
            input_hash,
            run_id,
            parts[0],
            parts[1],
            made,
            stop,
            None if sandbox is None else bool(sandbox),
            duration,
            cost,
        )
    return None


def save(
    tx: Tx,
    board: str,
    input_hash: str,
    run_id: str,
    output: Output,
    *,
    now: datetime,
    ttl: timedelta,
    sandbox_active: bool | None,
    duration_ms: int | None,
    cost_usd: float | None,
) -> None:
    """Store ``output`` as the board's one result (the board's older rows are removed)."""
    tx.conn.execute("DELETE FROM rerank_results WHERE board = ?", (board,))
    tx.conn.execute(
        "INSERT INTO rerank_results(board, input_hash, run_id, result_json, validated_at, "
        "sandbox_active, duration_ms, cost_usd, expires_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            board,
            input_hash,
            run_id,
            encode(output),
            format_ts(now),
            None if sandbox_active is None else int(sandbox_active),
            duration_ms,
            cost_usd,
            format_ts(now + ttl),
        ),
    )


def delete_board(tx: Tx, board: str) -> int:
    return tx.conn.execute("DELETE FROM rerank_results WHERE board = ?", (board,)).rowcount


# -- run state ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class State:
    last_started_at: datetime | None = None
    failures: int = 0  # consecutive failed runs since the last success
    next_auto_at: datetime | None = None  # no automatic run before this instant
    last_outcome: str | None = None  # ok | failed
    last_reason: str | None = None
    last_run_id: str | None = None


def _ts(text: object) -> datetime | None:
    return parse_ts(text) if isinstance(text, str) else None


def get_state(conn: sqlite3.Connection, board: str) -> State:
    raw = get_meta(conn, STATE_PREFIX + board)
    if raw is None:
        return State()
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError):
        return State()
    if not isinstance(doc, dict):
        return State()
    failures = doc.get("failures")
    outcome = doc.get("last_outcome")
    reason = doc.get("last_reason")
    run_id = doc.get("last_run_id")
    return State(
        _ts(doc.get("last_started_at")),
        failures if type(failures) is int and failures >= 0 else 0,
        _ts(doc.get("next_auto_at")),
        outcome if outcome in ("ok", "failed") else None,
        reason if isinstance(reason, str) else None,
        run_id if isinstance(run_id, str) else None,
    )


def set_state(tx: Tx, board: str, state: State) -> None:
    def ts(moment: datetime | None) -> str | None:
        return None if moment is None else format_ts(moment)

    doc = {
        "last_started_at": ts(state.last_started_at),
        "failures": state.failures,
        "next_auto_at": ts(state.next_auto_at),
        "last_outcome": state.last_outcome,
        "last_reason": state.last_reason,
        "last_run_id": state.last_run_id,
    }
    tx.set_meta(STATE_PREFIX + board, json.dumps(doc, sort_keys=True, separators=(",", ":")))


def backoff(failures: int, min_interval: timedelta) -> timedelta:
    """The wait after the ``failures``-th failure in a row: ``min_interval`` doubling, 24 h cap.

    The wait is doubled step by step and cut at the cap as soon as it reaches it, so no value
    beyond the cap (which could overflow ``timedelta``) is ever built.
    """
    if failures < 1:
        return timedelta(0)
    wait = min_interval
    for _ in range(min(failures - 1, 64)):
        if wait >= BACKOFF_CAP:
            break
        wait *= 2
    return min(wait, BACKOFF_CAP)


def local_day(now: datetime) -> str:
    """The machine's local calendar day of ``now`` (``daily_limit`` counts per local day)."""
    return now.astimezone().strftime("%Y-%m-%d")


def started_today(conn: sqlite3.Connection, now: datetime) -> int:
    row = conn.execute(
        "SELECT started FROM rerank_runs WHERE day = ?", (local_day(now),)
    ).fetchone()
    return 0 if row is None else int(row[0])


def count_start(tx: Tx, now: datetime) -> None:
    tx.conn.execute(
        "INSERT INTO rerank_runs(day, started) VALUES (?, 1) "
        "ON CONFLICT(day) DO UPDATE SET started = started + 1",
        (local_day(now),),
    )


def cost_micro(usd: float) -> int:
    """A cost in whole micro-dollars, rounded up (a sum of these never drifts like float sums)."""
    return int((Decimal(repr(float(usd))) * _MICRO).to_integral_value(ROUND_CEILING))


def cap_micro(max_cost: float | None) -> int | None:
    """``rerank.max_cost`` in whole micro-dollars (rounded down), None when there is no cap."""
    if max_cost is None:
        return None
    return int((Decimal(repr(float(max_cost))) * _MICRO).to_integral_value(ROUND_FLOOR))


def _cost_doc(conn: sqlite3.Connection) -> tuple[str, int, int] | None:
    """(day, runs with a recorded cost, their micro-dollars) of the stored total, or None."""
    raw = conn.execute("SELECT value FROM meta WHERE key = ?", (COST_KEY,)).fetchone()
    if raw is None:
        return None
    try:
        doc = json.loads(raw[0])
    except (ValueError, RecursionError, TypeError):
        return None
    if not isinstance(doc, dict):
        return None
    day, costed, micro = doc.get("day"), doc.get("costed"), doc.get("micro")
    if (
        not isinstance(day, str)
        or type(costed) is not int
        or type(micro) is not int
        or costed < 0
        or micro < 0
    ):
        return None
    return day, costed, micro


def cost_state(conn: sqlite3.Connection, now: datetime) -> tuple[int, int]:
    """(recorded micro-dollars, runs of the local day without a recorded cost).

    A started run whose cost is not (yet) recorded is unknown: one still in flight, a failed one,
    one of a command that reports no cost, one started before the total existed. A damaged or
    older-day total reads as nothing recorded, so every started run of the day is unknown.
    """
    day = local_day(now)
    doc = _cost_doc(conn)
    started = started_today(conn, now)
    costed, micro = (doc[1], doc[2]) if doc is not None and doc[0] == day else (0, 0)
    if costed > started:  # more costed runs than started ones: the row is damaged
        return 0, started
    return micro, started - costed


def _later_day(stored: str, day: str) -> bool:
    """True when ``stored`` is a valid date after ``day`` but within the horizon (a real later day).

    Anything else that differs from ``day`` (an invalid date, one beyond the horizon) is damage.
    """
    if _DAY.fullmatch(stored) is None:
        return False
    try:
        later, base = date.fromisoformat(stored), date.fromisoformat(day)
    except ValueError:
        return False
    return base < later <= base + _DAY_HORIZON


def record_cost(tx: Tx, start: datetime, usd: float) -> None:
    """Add the cost of a run that started at ``start`` to its start day's total.

    A cost for a day older than the stored total's is dropped (that day no longer counts); a
    stored day that is no valid date, or too far ahead to be real, is damage and is overwritten.
    A negative or non-finite cost is ignored (the run stays unknown).
    """
    if not math.isfinite(usd) or usd < 0:
        return
    day = local_day(start)
    doc = _cost_doc(tx.conn)
    if doc is not None and _later_day(doc[0], day):
        return
    costed, micro = (doc[1], doc[2]) if doc is not None and doc[0] == day else (0, 0)
    tx.set_meta(
        COST_KEY,
        json.dumps(
            {"day": day, "costed": costed + 1, "micro": micro + cost_micro(usd)},
            sort_keys=True,
            separators=(",", ":"),
        ),
    )


def try_start_reason(tx: Tx, now: datetime, limit: int | None, cap: int | None) -> str | None:
    """Count a run as started in this write transaction; the skip reason (nothing counted) if not.

    The reads and the increment share one ``BEGIN IMMEDIATE`` transaction, so boards starting at
    the same time cannot all pass a check made earlier. ``limit`` None (a manual run) is never
    refused by ``daily_limit``; ``cap`` None (a manual run, or no ``rerank.max_cost``) is never
    refused by the cost gate.
    """
    if limit is not None:
        row = tx.conn.execute(
            "SELECT started FROM rerank_runs WHERE day = ?", (local_day(now),)
        ).fetchone()
        if row is not None and int(row[0]) >= limit:
            return "daily_limit"
    if cap is not None:
        spent, unknown = cost_state(tx.conn, now)
        if spent >= cap:
            return "max_cost"
        if unknown > 0:
            return "max_cost_unknown"
    count_start(tx, now)
    return None
