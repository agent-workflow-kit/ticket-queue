"""Board refresh: the commit phase (steps 2, 3 and 4; Stage 2).

The fetch phase lives in ``fetch.py`` (``fetch_board`` returns a ``FetchResult``), the departure
re-reads (step 3) in ``departures.py`` and the failure table in ``failures.py``. This module
holds the commit phase (docs/interface.md, refresh, steps 2, 3 and 4 plus the board's
bookkeeping; step 3 is ``departures.apply``):

``commit_board`` applies one board's ``FetchResult`` in ONE ``BEGIN IMMEDIATE`` transaction and
makes no ticketctl call. Inside it, in this order: the lease is asserted (a lost lease is exit 12
and
nothing is written), a changed ``hidden.*`` config is swept (tombstones, and the re-rank results
that name them are dropped), every fetched ticket goes through the single writer
(``ticketstore.write_ticket``, in key order so the result never depends on page order), a complete
full rebuild removes the board's members that the fetch did not return, a ``source_hash`` change
drops the board's re-rank result, the ``boards`` row is updated and the log records are appended.
Any error rolls the whole transaction back, so the store is exactly as before.

A failed fetch commits nothing here (``boardrun.run_board`` stores the failure under the lease,
by the failure table of #19). ``dry_run`` runs the same code and rolls it back, so its counts are
the real ones.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from . import departures as departures_mod
from . import leases, logs, model, outbox, ticketstore
from .config_model import Hooks
from .failures import Failure
from .fetch import FetchResult, parse_ts
from .hiddenrules import HiddenRules
from .leases import Lease
from .logs import LogFile
from .rules import is_hidden
from .store import Store, Tx, format_ts

# Departure re-reads (step 3): the fetch phase's ``DepartureResult`` is applied in ``_commit``
# between the upserts and the removal; the failure table is ``failures.py``.
# The refresh command (cmd_refresh.py) wires these pieces together (issue #21).
# A ``post-release`` outbox event is written for every ``ended_claims`` record (``_commit``).
# ``commit_board`` only maintains the boards it is given: ``prune`` (retention.py) deletes the
# board_members and boards rows of removed, renamed or excluded boards.

ACTOR = "auto:ticket-queue"
ACTOR_SOURCE = "system"


@dataclass(frozen=True)
class CommitCounts:
    """The commit phase's part of ``counts`` (the five counters of ``board_state.counts``)."""

    fetched: int = 0
    upserted: int = 0
    members_removed: int = 0
    departures_checked: int = 0
    departures_unchecked: int = 0

    def to_json(self) -> dict[str, int]:
        return {
            "fetched": self.fetched,
            "upserted": self.upserted,
            "members_removed": self.members_removed,
            "departures_checked": self.departures_checked,
            "departures_unchecked": self.departures_unchecked,
        }


@dataclass(frozen=True)
class CommitResult:
    """What the commit phase did (or, with ``dry_run``, would do).

    ``committed`` is true only for a real commit; a failed fetch is neither committed nor a dry
    run's plan (``status`` is ``None``). ``refreshed_at``, ``last_full_at``, ``watermark`` and
    ``source_hash`` are the board row's values after the commit. ``tombstoned`` and
    ``rerank_deleted`` cover the hidden sweep and the board's source change only: tickets a fetch
    tombstones through the writer are not listed.
    """

    board: str
    committed: bool
    dry_run: bool
    fetch: str  # complete, truncated or failed
    mode: str  # full or incremental
    pages: int
    status: str | None  # ok or truncated; None when nothing was committed
    counts: CommitCounts
    source_changed: bool = False
    rerank_deleted: int = 0
    refreshed_at: str | None = None
    last_full_at: str | None = None
    watermark: str | None = None
    source_hash: str | None = None
    tombstoned: tuple[tuple[str, str], ...] = ()
    ended_claims: tuple[dict[str, Any], ...] = ()
    previous_status: str | None = None  # the board's stored status before this commit
    status_since: str | None = None  # since when the board has had ``status``


class _DryRun(Exception):
    def __init__(self, result: CommitResult) -> None:
        super().__init__("dry run")
        self.result = result


def _named_keys(value: Any) -> Iterable[str]:
    """The ticket keys a stored re-rank result names: ``ranking[].key`` and ``excluded[].key``
    (schemas/rerank-output.json). A reason or any other string names nothing."""
    if not isinstance(value, dict):
        return
    for part in ("ranking", "excluded"):
        entries = value.get(part)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("key"), str):
                yield entry["key"]


def delete_rerank_naming(tx: Tx, keys: set[str]) -> int:
    """Delete the stored re-rank results (any board) that name one of ``keys``."""
    if not keys:
        return 0
    doomed: list[tuple[str, str]] = []
    for board, input_hash, text in tx.conn.execute(
        "SELECT board, input_hash, CAST(result_json AS BLOB) FROM rerank_results "
        "ORDER BY board, input_hash"
    ).fetchall():
        try:
            names = set(_named_keys(json.loads(bytes(text).decode("utf-8"))))
        except (ValueError, RecursionError):  # includes bytes that are not UTF-8
            names = set()  # an unreadable result names nothing; the rerank module validates it
        if names & keys:
            doomed.append((board, input_hash))
    for board, input_hash in doomed:
        tx.conn.execute(
            "DELETE FROM rerank_results WHERE board = ? AND input_hash = ?", (board, input_hash)
        )
    return len(doomed)


def _remove_unseen(tx: Tx, board: str, seen: set[tuple[str, str]], hidden: HiddenRules) -> int:
    """Step 4: delete the board's member rows the fetch did not return (every site).

    The count leaves out the rows of hidden tickets (#95): it never tells that one was a member.
    """
    stored = tx.conn.execute(
        "SELECT site, key, rowid FROM board_members WHERE board = ? ORDER BY site, key", (board,)
    ).fetchall()
    gone: dict[str, list[str]] = {}
    shown = 0
    for site, key, rowid in stored:
        if model.is_undecodable(site, key):
            # no key names the row, so no fetch can return it: it goes by its rowid, uncounted
            # (hidden status unknown, D-35)
            ticketstore.delete_member_rows(tx, [ticketstore.MemberRow(site, key, board, rowid)])
        elif (site, key) not in seen:
            gone.setdefault(site, []).append(key)
    for site, keys in gone.items():
        for key in keys:
            try:
                ticket = model.load_ticket(tx.conn, site, key)
            except model.UnreadableRow:
                ticket = None
                unreadable = True  # hidden status unknown: not counted (D-34)
            else:
                unreadable = False
            removed = ticketstore.delete_members(tx, board, site=site, keys=[key])
            if not unreadable and (ticket is None or not is_hidden(ticket, hidden)):
                shown += removed
    return shown


def _update_board(tx: Tx, fetched: FetchResult, now: str) -> dict[str, str | None]:
    """Upsert the ``boards`` row; returns the stored ``watermark``, ``last_full_at`` and hash."""
    row = tx.conn.execute(
        "SELECT source_hash, watermark, last_full_at, status, status_since FROM boards "
        "WHERE name = ?",
        (fetched.board,),
    ).fetchone()
    old_hash, old_mark, old_full, old_status, old_since = row if row else (None,) * 5
    status = "ok" if fetched.outcome == "complete" else "truncated"
    mark = fetched.watermark
    new_mark = old_mark
    if mark is not None:
        if fetched.outcome == "complete":
            new_mark = format_ts(mark)
        else:  # a truncated incremental fetch never moves the watermark backward, nor ahead
            stored = parse_ts(old_mark)
            best = mark if stored is None or mark > stored else stored
            new_mark = format_ts(min(best, fetched.started_at))
    full = fetched.completes_full_rebuild
    new_full = format_ts(fetched.started_at) if full else old_full
    new_hash = fetched.source_hash if full else old_hash  # a truncated rebuild stays "changed"
    tx.conn.execute(
        "INSERT INTO boards (name, source_hash, last_refresh_at, last_full_at, watermark, status, "
        "status_since, error_json, retry_after, truncated) VALUES (?,?,?,?,?,?,?,NULL,NULL,?) "
        "ON CONFLICT(name) DO UPDATE SET source_hash=excluded.source_hash, "
        "last_refresh_at=excluded.last_refresh_at, last_full_at=excluded.last_full_at, "
        "watermark=excluded.watermark, status=excluded.status, "
        "status_since=excluded.status_since, error_json=NULL, retry_after=NULL, "
        "truncated=excluded.truncated",
        (
            fetched.board,
            new_hash,
            now,
            new_full,
            new_mark,
            status,
            old_since if old_status == status and old_since else now,
            int(status == "truncated"),
        ),
    )
    return {
        "watermark": new_mark,
        "last_full_at": new_full,
        "source_hash": new_hash,
        "previous_status": old_status,
        "status_since": old_since if old_status == status and old_since else now,
    }


def _release_record(tx: Tx, board: str, ended: dict[str, Any]) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "event": "release",
        "key": ended["key"],
        "site": ended["site"],
        "requested_keys": ticketstore.requested_keys(tx.conn, ended["site"], ended["key"]),
        "failed": False,
        "reason": ended["reason"],
        "board": board,
    }
    if ended.get("holder") is not None:
        rec["holder"] = ended["holder"]
    if ended.get("labels") is not None:
        rec["labels"] = list(ended["labels"])
    return rec


def _refresh_record(
    fetched: FetchResult, status: str, counts: CommitCounts, duration_ms: int
) -> dict[str, Any]:
    return {
        "event": "refresh",
        "board": fetched.board,
        "status": status,
        "mode": fetched.mode,
        "counts": counts.to_json(),
        "duration_ms": duration_ms,
    }


def failure_record(
    fetched: FetchResult, failure: Failure, *, duration_ms: int = 0
) -> dict[str, Any]:
    """The ``refresh`` log record of a failed fetch: zero counts and the board's error code."""
    return {
        **_refresh_record(fetched, failure.status, CommitCounts(), duration_ms),
        "error_code": failure.code,
    }


def _check_lease(lease: Lease, store: Store, board: str) -> None:
    if lease.object != leases.lease_object("refresh", board) or lease.directory != store.directory:
        raise ValueError(f"the lease {lease.object} is not the refresh lease of board {board}")


def _check_clock(store: Store, fetched: FetchResult) -> None:
    if store.now < fetched.started_at:
        raise ValueError("the store must be opened after the fetch: store.now < started_at")
    later = [
        t
        for t in (fetched.watermark, fetched.started_at if fetched.completes_full_rebuild else None)
        if t is not None and t > store.now
    ]
    if later:
        raise ValueError("a watermark or last_full_at later than the commit time")


def _commit(
    tx: Tx,
    fetched: FetchResult,
    *,
    hidden: HiddenRules,
    lease: Lease | None,
    log: LogFile,
    log_fields: dict[str, Any],
    duration_ms: int,
    dry_run: bool,
    departures: departures_mod.DepartureResult | None,
    hooks: Hooks | None = None,
) -> CommitResult:
    if lease is not None:
        _check_lease(lease, tx.store, fetched.board)
        lease.assert_held(tx)  # the authoritative check: nothing is written after a lost lease
    now = format_ts(tx.store.now)

    tombstoned = ticketstore.sweep_hidden(tx, hidden)
    rerank_deleted = delete_rerank_naming(tx, {key for _site, key in tombstoned})

    upserted = 0
    fetched_visible = 0  # a hidden ticket is in no count (#95)
    seen: set[tuple[str, str]] = set()
    ended: list[dict[str, Any]] = []
    for item in sorted(fetched.tickets, key=lambda t: t.key):
        res = ticketstore.write_ticket(
            tx, item.raw, read_at=item.read_at, hidden=hidden, board=fetched.board
        )
        seen.add((res.site, res.key))
        fetched_visible += not res.tombstoned
        upserted += res.applied and not res.tombstoned
        ended.extend(res.ended_claims)

    # Step 3: the re-reads made in the fetch phase. A failed re-read only counts as unchecked.
    applied = departures_mod.apply(
        tx, departures or departures_mod.DepartureResult(), hidden=hidden
    )
    ended.extend(applied.ended_claims)

    removed = (
        _remove_unseen(tx, fetched.board, seen, hidden) if fetched.completes_full_rebuild else 0
    )
    if fetched.source_changed:
        cur = tx.conn.execute("DELETE FROM rerank_results WHERE board = ?", (fetched.board,))
        rerank_deleted += cur.rowcount
    stored = _update_board(tx, fetched, now)

    counts = CommitCounts(fetched_visible, upserted, removed, applied.checked, applied.unchecked)
    status = "ok" if fetched.outcome == "complete" else "truncated"
    result = CommitResult(
        board=fetched.board,
        committed=not dry_run,
        dry_run=dry_run,
        fetch=fetched.outcome,
        mode=fetched.mode,
        pages=fetched.pages,
        status=status,
        counts=counts,
        source_changed=fetched.source_changed,
        rerank_deleted=rerank_deleted,
        refreshed_at=now,
        last_full_at=stored["last_full_at"],
        watermark=stored["watermark"],
        source_hash=stored["source_hash"],
        previous_status=stored["previous_status"],
        status_since=stored["status_since"],
        tombstoned=tuple(tombstoned),
        ended_claims=tuple(ended),
    )
    if dry_run:
        raise _DryRun(result)
    # Build and check every record before appending any, so a failure to build one leaves no
    # orphan line. A COMMIT failure after the appends can still leave orphan lines; the log's
    # floor_seq/tail scan keeps ``seq`` unique and the gap is normal.
    event_ids: list[str | None] = [_planned_event(tx, hooks, hidden, claim) for claim in ended]
    records = [
        {
            **log_fields,
            **_release_record(tx, fetched.board, claim),
            **({} if eid is None else {"event_id": eid}),
        }
        for claim, eid in zip(ended, event_ids, strict=True)
    ]
    records.append({**log_fields, **_refresh_record(fetched, status, counts, duration_ms)})
    for rec in records:
        # The same check ``append`` runs, with placeholder seq (the real one is assigned at append).
        logs.check_record({"v": logs.SCHEMA_VERSION, "seq": 1, "ts": now, **rec})
        json.dumps(rec, allow_nan=False)
    for rec in records:
        tx.append_log(log, rec)
    assert hooks is not None or not any(event_ids)
    for claim, eid, rec in zip(ended, event_ids, records, strict=False):
        if eid is not None and hooks is not None:
            outbox.enqueue_ticket(
                tx, hooks, "post-release", eid, site=claim["site"], key=claim["key"],
                board=fetched.board, holder=claim.get("holder"),
                labels=list(claim.get("labels") or ()), requested_keys=rec["requested_keys"],
                extra={
                    "failed": False,
                    "reason": claim["reason"],
                    "forced": False,
                    "actor": log_fields["actor"],
                    "claimed_at": claim.get("claimed_at") or now,
                    "consecutive_failures": _failures(tx, claim["site"], claim["key"]),
                },
            )  # fmt: skip
    return result


def _failures(tx: Tx, site: str, key: str) -> int:
    row = tx.conn.execute(
        "SELECT consecutive_failures FROM ticket_state WHERE site = ? AND key = ?", (site, key)
    ).fetchone()
    return int(row[0]) if row else 0


def _planned_event(
    tx: Tx, hooks: Hooks | None, hidden: HiddenRules, claim: dict[str, Any]
) -> str | None:
    """The id of the ``post-release`` event of an ended claim, None when none is to be written
    (no entry, or the ticket, or the one it merged into, is hidden)."""
    if hooks is None or not outbox.wanted(hooks, "post-release"):
        return None
    site, key = claim["site"], claim["key"]
    names = {key} | {
        r[0]
        for r in tx.conn.execute(
            "SELECT key FROM aliases WHERE site = ? AND alias_key = ?", (site, key)
        )
    }
    for name in names:
        try:
            ticket = model.load_ticket(tx.conn, site, name)
        except model.UnreadableRow:
            return None  # hidden status unknown: no event (D-34)
        if ticket is not None and is_hidden(ticket, hidden):
            return None
    return outbox.new_event_id()


def commit_board(
    store: Store,
    fetched: FetchResult,
    *,
    hidden: HiddenRules,
    lease: Lease | None,
    log: LogFile,
    actor: str = ACTOR,
    actor_source: str = ACTOR_SOURCE,
    decision_ids: Sequence[str] = (),
    duration_ms: int = 0,
    dry_run: bool = False,
    departures: departures_mod.DepartureResult | None = None,
    hooks: Hooks | None = None,
) -> CommitResult:
    """Commit one board's fetch in one write transaction (see the module docstring).

    ``departures`` is the fetch phase's re-read of step 3 (``departures.reread``); it is applied
    between the upserts and the removal, and a failed or missing re-read never skips the commit.
    ``hidden`` is the current config's ``hidden.*`` (the same lists the fetch was made with).
    ``lease`` is the board's refresh lease and is required unless ``dry_run`` or the fetch failed.
    A lost lease raises ``TqError("unavailable")`` and writes nothing. A failed fetch returns a
    result with ``committed`` false and does not open a transaction. With ``dry_run`` the work is
    done and rolled back: the result carries the real counts, nothing is written or logged.

    ``store`` must be opened AFTER the fetch finished: ``store.now`` is the commit time (the board's
    ``last_refresh_at`` and the read clamp of the writer), so a ``store.now`` earlier than
    ``fetched.started_at`` is a caller bug (``ValueError``; the refresh command opens a fresh
    ``Store.open(now=...)`` for each board commit, after that board's fetch, as the exception to
    the one-``now``-per-command rule), as is a ``last_full_at`` or watermark
    that would be later than ``store.now``. ``lease`` must be this board's refresh lease in this
    store (``ValueError`` otherwise). ``CommitResult.tombstoned`` and ``rerank_deleted`` cover the
    housekeeping sweep and the board's own source change only: tickets a fetch tombstones through
    the writer are not listed.
    """
    if fetched.outcome == "failed":
        return CommitResult(
            fetched.board, False, dry_run, "failed", fetched.mode, fetched.pages, None,
            CommitCounts(),
            source_changed=fetched.source_changed,
        )  # fmt: skip
    if lease is None and not dry_run:
        raise ValueError("a commit needs the board's refresh lease")
    if lease is not None:
        _check_lease(lease, store, fetched.board)
    _check_clock(store, fetched)
    log_fields: dict[str, Any] = {
        "actor": actor,
        "actor_source": actor_source,
        "decision_ids": list(decision_ids),
    }
    try:
        with store.write() as tx:
            return _commit(
                tx, fetched, hidden=hidden, lease=lease, log=log, log_fields=log_fields,
                duration_ms=duration_ms, dry_run=dry_run, departures=departures, hooks=hooks,
            )  # fmt: skip
    except _DryRun as plan:
        return plan.result


def stored_state(conn: sqlite3.Connection, board: str) -> dict[str, Any] | None:
    """The board's stored row as a dict (for the boards output and tests)."""
    previous = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM boards WHERE name = ?", (board,)).fetchone()
    finally:
        conn.row_factory = previous
    return None if row is None else dict(row)
