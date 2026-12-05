"""The hook outbox: events written in the causing transaction, delivered after the commit (#30).

docs/interface.md, Hook delivery and Hooks; docs/design.md, D-19 and D-21.

Writing. ``enqueue`` runs inside the write transaction that caused the event (a rollback leaves no
row), takes the event's ``seq`` from the counter the log shares (``Tx.next_seq``) and writes one
``events`` row per hook entry, keyed by the sha256 of the entry's ``cmd``. A hook name with no entry
writes nothing. A payload carries only machine fields: keys, sites, boards, holders, labels and
actors that passed their grammar when they were stored. ``build_payload`` re-checks every one of
them against the schema patterns and drops (or nulls) a value that does not match, so no ticket text
can reach a hook through it. No payload field is free text.

Delivery. ``deliver`` runs after the command's output is written. One row at a time: a transaction
takes the row's lease (``lease_until = now + effective timeout + 5 s``) and counts the attempt, the
hook runs through ``gateway.run`` with no transaction open (``sh -c`` in its own process group, the
payload on stdin, an environment built by ``hook_env``, a 1 MiB output cap), and a second
transaction records the outcome. A crash in between leaves a lease that expires and the row is
delivered again: at least once. The budget bounds the whole phase, at most ``MAX_DELIVERIES``
attempts, and an entry that failed once in the command waits for a later one.

Nothing here raises for a failed delivery: a failed attempt is a ``hook_failed`` record and a
backoff, never a failed command.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from . import gateway, grammars, logs, model
from .config import Config
from .config_model import HookEntry, Hooks
from .exitcodes import TqError
from .store import Store, Tx, format_ts

HOOK_NAMES = ("post-claim", "post-release", "post-auto-skip", "post-refresh", "post-rerank")
SYSTEM_ACTOR = "auto:ticket-queue"

MAX_DELIVERIES = 10  # attempts per command
BUDGET_S = 5.0  # the delivery phase of a writing command
REFRESH_BUDGET_S = 30.0  # the delivery phase of ``refresh``
MIN_START_S = 1.0  # a synchronous delivery starts only while this much of the budget remains
LEASE_SLACK_S = 5
_RELEASE_BUSY_MS = 2000  # a short bounded wait to release a lease after an interrupt
BACKOFF_FIRST_S = 60
BACKOFF_MAX_S = 6 * 3600
HOOK_OUTPUT_CAP = 1024 * 1024  # stdout and stderr together, bytes
HOOK_TERM_GRACE_S = 0.5  # SIGTERM to SIGKILL for a hook past its timeout
MAX_PAYLOAD_BYTES = 32 * 1024  # an ``async`` payload must fit the pipe without blocking

_KEY = re.compile(r"^[A-Z][A-Z0-9_]*-[0-9]+$")
_SITE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_BOARD = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_HOLDER = re.compile(r"^[A-Za-z0-9._:/#@+=,-]{1,256}$")
_LABEL = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}=[A-Za-z0-9._:/#@+=,-]{0,256}$")
_ACTOR = re.compile(r"^(?:human|auto):[A-Za-z0-9._@-]{1,64}$")
# ``<site>:<key>``: a site is at most 64 characters, a key at most 128 (grammars.SITE_MAX, KEY_MAX)
_OBJECT_ID = re.compile(r"^[A-Za-z0-9._:-]{1,193}$")
_EVENT_ID = re.compile(r"^[A-Za-z0-9._:-]{8,64}$")
_CODE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_TS = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")

_REQUESTED_MAX = 20
_LABELS_MAX = 64


def new_event_id() -> str:
    """A fresh, unguessable event id (32 hex characters)."""
    return uuid.uuid4().hex


def entries(hooks: Hooks, hook: str) -> list[HookEntry]:
    """The configured entries of a hook name (``post-claim`` and so on)."""
    if hook not in HOOK_NAMES:
        raise ValueError(f"unknown hook {hook!r}")
    found: list[HookEntry] = getattr(hooks, hook.replace("-", "_"))
    return list(found)


def entry_hash(cmd: str) -> str:
    return hashlib.sha256(cmd.encode("utf-8", errors="surrogatepass")).hexdigest()


def wanted(hooks: Hooks, hook: str) -> bool:
    """True when ``hook`` has at least one entry (an event is written only then)."""
    return bool(entries(hooks, hook))


# --- payloads --------------------------------------------------------------------------------


def _text(value: Any, pattern: re.Pattern[str]) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _safe_labels(values: Sequence[Any]) -> list[str]:
    out = [v for v in values if isinstance(v, str) and _LABEL.fullmatch(v)]
    return out[:_LABELS_MAX]


def _safe_keys(values: Sequence[Any]) -> list[str]:
    seen = sorted({v for v in values if isinstance(v, str) and _KEY.fullmatch(v)})
    return seen[:_REQUESTED_MAX]


def build_payload(
    hook: str,
    event_id: str,
    event_ts: str,
    seq: int,
    *,
    object_type: str,
    object_id: str,
    board: str | None,
    key: str | None,
    site: str | None,
    holder: str | None,
    labels: Sequence[str],
    requested_keys: Sequence[str],
    extra: Mapping[str, Any],
) -> dict[str, Any]:
    """The payload of one event (``schemas/hooks/<hook>.json``): common keys, then ``extra``.

    Every identifying value is checked against its schema pattern; a value that fails is dropped
    (a holder, a board) or the whole call raises (the object id, the event id, the time), so the
    transaction rolls back instead of handing a hook a string the schema does not allow.
    """
    if hook not in HOOK_NAMES or object_type not in ("ticket", "board"):
        raise ValueError("unknown hook or object type")
    if _text(event_id, _EVENT_ID) is None or _text(event_ts, _TS) is None:
        raise ValueError("invalid event id or time")
    if _text(object_id, _OBJECT_ID) is None:
        raise ValueError("invalid object id")
    payload: dict[str, Any] = {
        "tool": "ticket-queue",
        "hook": hook,
        "event_id": event_id,
        "event_ts": event_ts,
        "seq": seq,
        "object_type": object_type,
        "object_id": object_id,
        "board": _text(board, _BOARD),
        "key": _text(key, _KEY),
        "site": _text(site, _SITE),
        "holder": _text(holder, _HOLDER),
        "labels": _safe_labels(labels),
        "requested_keys": _safe_keys(requested_keys),
    }
    payload.update(extra)
    return payload


def pre_claim_payload(
    event_ts: str,
    *,
    site: str,
    key: str,
    board: str | None,
    holder: str | None,
    ttl_s: int,
) -> dict[str, Any]:
    """The stdin of a ``pre-claim`` hook (``schemas/hooks/pre-claim.json``): identifiers only.

    No event is written, so there is no ``event_id`` or ``seq``; no labels, no ticket text. Like
    ``build_payload`` it raises for an identifier that fails its pattern and drops a bad holder or
    board.
    """
    object_id = ticket_object_id(site, key)
    if _text(event_ts, _TS) is None or _text(object_id, _OBJECT_ID) is None:
        raise ValueError("invalid time or object id")
    if _text(key, _KEY) is None or _text(site, _SITE) is None:
        raise ValueError("invalid key or site")
    return {
        "tool": "ticket-queue",
        "hook": "pre-claim",
        "event_ts": event_ts,
        "object_type": "ticket",
        "object_id": object_id,
        "board": _text(board, _BOARD),
        "key": key,
        "site": site,
        "holder": _text(holder, _HOLDER),
        "ttl_s": max(1, int(ttl_s)),
    }


def _dump(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=True, allow_nan=False, sort_keys=True)


def board_payload_len(hook: str, board: str, extra: Mapping[str, Any]) -> int:
    """The serialized size an event of ``hook`` for ``board`` with ``extra`` will have."""
    payload = build_payload(
        hook, "0" * 32, "2000-01-01T00:00:00Z", 10**15, object_type="board", object_id=board,
        board=board, key=None, site=None, holder=None, labels=(), requested_keys=(), extra=extra,
    )  # fmt: skip
    return len(_dump(payload))


def ticket_object_id(site: str, key: str) -> str:
    return f"{site}:{key}"


def enqueue(
    tx: Tx,
    hooks: Hooks,
    hook: str,
    event_id: str,
    *,
    object_type: str,
    object_id: str,
    board: str | None,
    key: str | None,
    site: str | None,
    holder: str | None,
    labels: Sequence[str] = (),
    requested_keys: Sequence[str] = (),
    extra: Mapping[str, Any] | None = None,
) -> bool:
    """Write the event's rows in the caller's write transaction; False when the hook has no entry.

    One row per distinct entry ``cmd`` (two entries with the same command share a row and the
    first one's ``timeout`` and ``async`` apply), all with one ``event_id`` and one ``seq``.
    """
    found = entries(hooks, hook)
    if not found:
        return False
    seq = tx.next_seq()
    stamp = format_ts(tx.store.now)
    payload = build_payload(
        hook, event_id, stamp, seq, object_type=object_type, object_id=object_id, board=board,
        key=key, site=site, holder=holder, labels=labels, requested_keys=requested_keys,
        extra=extra or {},
    )  # fmt: skip
    text = _dump(payload)
    if len(text) > MAX_PAYLOAD_BYTES:
        # never fail the state change for the delivery limit: bound the lossy lists, as the
        # sanitizing above does (labels first, then the requested keys)
        for field_name in ("labels", "requested_keys"):
            payload[field_name] = []
            text = _dump(payload)
            if len(text) <= MAX_PAYLOAD_BYTES:
                break
        else:
            return False
    for sha in dict.fromkeys(entry_hash(e.cmd) for e in found):
        tx.conn.execute(
            "INSERT OR IGNORE INTO events(event_id, seq, hook, entry_cmd_sha256, payload_json, "
            "created_at) VALUES (?,?,?,?,?,?)",
            (event_id, seq, hook, sha, text, stamp),
        )
    return True


def enqueue_ticket(
    tx: Tx,
    hooks: Hooks,
    hook: str,
    event_id: str,
    *,
    site: str,
    key: str,
    board: str | None,
    holder: str | None,
    labels: Sequence[str],
    requested_keys: Sequence[str],
    extra: Mapping[str, Any],
) -> bool:
    return enqueue(
        tx, hooks, hook, event_id, object_type="ticket", object_id=ticket_object_id(site, key),
        board=board, key=key, site=site, holder=holder, labels=labels,
        requested_keys=requested_keys, extra=extra,
    )  # fmt: skip


def enqueue_board(
    tx: Tx, hooks: Hooks, hook: str, event_id: str, *, board: str, extra: Mapping[str, Any]
) -> bool:
    """A board hook: the board name is the object id and ``board``; no ticket identity."""
    return enqueue(
        tx, hooks, hook, event_id, object_type="board", object_id=board, board=board, key=None,
        site=None, holder=None, labels=(), requested_keys=(), extra=extra,
    )  # fmt: skip


# ``rerank.execute`` calls ``enqueue_rerank_failed`` in the transaction that records the failure.
def enqueue_rerank_failed(
    tx: Tx, hooks: Hooks, event_id: str, *, board: str, reason: str, run_id: str | None
) -> bool:
    """``post-rerank`` for a failed run (automatic skips are log-only)."""
    return enqueue_board(
        tx, hooks, "post-rerank", event_id, board=board,
        extra={"outcome": "failed", "reason": reason, "run_id": run_id},
    )  # fmt: skip


# --- counts ----------------------------------------------------------------------------------


def undelivered_count(conn: sqlite3.Connection) -> int:
    """Rows not yet delivered (one per hook entry), whatever their lease or backoff."""
    return int(conn.execute("SELECT count(*) FROM events WHERE delivered_at IS NULL").fetchone()[0])


def orphan_count(conn: sqlite3.Connection, hooks: Hooks) -> int:
    """Undelivered rows whose entry hash matches no configured entry of their hook."""
    n = 0
    live = {h: {entry_hash(e.cmd) for e in entries(hooks, h)} for h in HOOK_NAMES}
    for hook, sha in conn.execute(
        "SELECT hook, entry_cmd_sha256 FROM events WHERE delivered_at IS NULL"
    ):
        if sha not in live.get(hook, ()):
            n += 1
    return n


# --- delivery ------------------------------------------------------------------------------


@dataclass
class Report:
    """What one delivery phase did (the tests read it; the command ignores it)."""

    attempted: int = 0
    delivered: int = 0
    failed: int = 0
    dead: int = 0
    stopped: str | None = None  # budget | limit | store
    hooks: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Claimed:
    event_id: str
    sha: str
    hook: str
    payload_json: str
    attempts: int
    entry: HookEntry
    timeout_s: float


def backoff_s(attempts: int) -> int:
    """Seconds to wait after the ``attempts``-th failed attempt: 1 minute, doubling, at most 6 h."""
    return min(BACKOFF_FIRST_S * 2 ** max(0, min(attempts, 30) - 1), BACKOFF_MAX_S)


def entry_timeout_s(entry: HookEntry) -> float:
    raw = entry.timeout
    seconds = float(raw) if isinstance(raw, int) else grammars.parse_duration(raw).total_seconds()
    return min(max(seconds, 0.001), 600.0)


def hook_env(
    cfg: Config, hook: str, object_type: str, object_id: str, environ: Mapping[str, str]
) -> dict[str, str]:
    """The hook's environment: the tool's own, minus every name a sibling tool is given.

    ``ticketctl.pass_env``, ``claude_session.pass_env`` and the ``TICKETCTL_*`` family are dropped
    (a hook never sees ticketctl's credentials), the three ``TICKET_QUEUE_*`` hook variables are
    set last. The values are machine strings: the hook name and the payload's object type and id.
    """
    drop = set(cfg.ticketctl.pass_env) | set(cfg.claude_session.pass_env)
    env = {
        name: value
        for name, value in environ.items()
        if name not in drop and not name.startswith("TICKETCTL_")
    }
    env["TICKET_QUEUE_HOOK"] = hook
    env["TICKET_QUEUE_ID"] = object_id
    env["TICKET_QUEUE_OBJECT_TYPE"] = object_type
    return env


def _find_entry(hooks: Hooks, hook: str, sha: str) -> HookEntry | None:
    for entry in entries(hooks, hook):
        if entry_hash(entry.cmd) == sha:
            return entry
    return None


def _log_final(
    tx: Tx, cfg: Config, event_id: str, hook: str, attempts: int, *, final: bool, **extra: Any
) -> None:
    tx.append_log(
        logs.LogFile.from_config(cfg),
        {
            "event": "hook_failed",
            "actor": SYSTEM_ACTOR,
            "actor_source": "system",
            "decision_ids": [],
            "hook": hook,
            "event_id": event_id,
            "attempts": max(1, attempts),
            "final": final,
            **extra,
        },
    )


def _drop_row(tx: Tx, cfg: Config, row: sqlite3.Row | tuple[Any, ...]) -> None:
    event_id, sha, hook, attempts = row[0], row[1], row[2], row[3]
    tx.conn.execute(
        "DELETE FROM events WHERE event_id = ? AND entry_cmd_sha256 = ?", (event_id, sha)
    )
    _log_final(tx, cfg, event_id, hook, int(attempts), final=True, exit=None, timed_out=False)


def purge_damaged(tx: Tx) -> None:
    """Delete, silently and by ``rowid``, the events whose id, hook or entry hash is not UTF-8
    (D-35): no hook is run for them, no record is written, and no update by name could find them."""
    ids = model.damaged_rowids(tx.conn, "events", ("event_id", "hook", "entry_cmd_sha256"))
    tx.conn.executemany("DELETE FROM events WHERE rowid = ?", [(r,) for r in ids])


def expire(tx: Tx, cfg: Config, *, limit: int | None = None, dry_run: bool = False) -> int:
    """Delete the undelivered events older than ``retention.events``, each with a final record.

    Shared by the delivery phase and ``prune`` (one deletion path). ``limit`` bounds the rows of
    one call; ``dry_run`` only counts (no row is deleted and no record is written).
    """
    purge_damaged(tx)
    cutoff = format_ts(tx.store.now - grammars.parse_duration(cfg.retention.events))
    sql = (
        "SELECT event_id, entry_cmd_sha256, hook, attempts FROM events "
        "WHERE delivered_at IS NULL AND created_at <= ? ORDER BY seq, event_id, entry_cmd_sha256"
    )
    args: list[Any] = [cutoff]
    if limit is not None:
        sql += " LIMIT ?"
        args.append(limit)
    rows = tx.conn.execute(sql, args).fetchall()
    if not dry_run:
        for row in rows:
            _drop_row(tx, cfg, row)
    return len(rows)


_SELECT_DUE = (
    "SELECT event_id, entry_cmd_sha256, hook, attempts, payload_json FROM events "
    "WHERE delivered_at IS NULL AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
    "AND (lease_until IS NULL OR lease_until <= ?){skip} ORDER BY seq, rowid LIMIT 100"
)


def _claim_next(
    store: Store,
    cfg: Config,
    failed: set[tuple[str, str]],
    remaining: Callable[[], float],
    report: Report,
    taken: list[_Claimed] | None = None,
) -> _Claimed | None:
    """Take the lease of the next due row (None: nothing to do, or the budget is spent).

    The failed ``(hook, entry)`` pairs are excluded in SQL, so rows of a failing entry never crowd
    the page. ``taken`` receives the claim before the commit: an interrupt that lands anywhere
    after the lease is written can still release it.
    """
    store.set_busy_timeout(_busy_ms(remaining()))
    store.now = datetime.now(UTC)
    now_text = format_ts(store.now)
    skip = "".join(" AND NOT (hook = ? AND entry_cmd_sha256 = ?)" for _ in failed)
    skip_args = [part for pair in sorted(failed) for part in pair]
    with store.write() as tx:
        while True:
            page = tx.conn.execute(
                _SELECT_DUE.format(skip=skip), (now_text, now_text, *skip_args)
            ).fetchall()
            dropped = 0
            for event_id, sha, hook, attempts, payload_json in page:
                entry = _find_entry(cfg.hooks, hook, sha)
                if entry is None:  # the entry was edited or removed: the row ends here
                    _drop_row(tx, cfg, (event_id, sha, hook, attempts))
                    report.dead += 1
                    dropped += 1
                    continue
                left = remaining()
                if not entry.async_ and left < MIN_START_S:
                    report.stopped = "budget"
                    return None
                timeout = min(entry_timeout_s(entry), max(left, 0.001))
                lease = store.now + timedelta(seconds=int(timeout) + 1 + LEASE_SLACK_S)
                tx.conn.execute(
                    "UPDATE events SET attempts = attempts + 1, lease_until = ? "
                    "WHERE event_id = ? AND entry_cmd_sha256 = ?",
                    (format_ts(lease), event_id, sha),
                )
                claim = _Claimed(
                    event_id, sha, hook, payload_json, int(attempts) + 1, entry, timeout
                )
                if taken is not None:
                    taken.append(claim)
                return claim
            if dropped == 0 or len(page) < 100:  # nothing left, or the dropped rows made room
                return None


def _run_hook(cfg: Config, claim: _Claimed) -> tuple[bool, dict[str, Any]]:
    """Run (or, for an ``async`` entry, start) the hook: ``(ok, extra hook_failed fields)``."""
    argv = ["sh", "-c", claim.entry.cmd]
    try:
        payload = json.loads(claim.payload_json)  # a corrupt row is a failed attempt like any other
        env = hook_env(cfg, claim.hook, payload["object_type"], payload["object_id"], os.environ)
        if claim.entry.async_:
            gateway.spawn_detached(argv, stdin=claim.payload_json, env=env)
            return True, {}
        done = gateway.run(
            argv, stdin=claim.payload_json, timeout=claim.timeout_s, env=env,
            max_output=HOOK_OUTPUT_CAP, term_grace=HOOK_TERM_GRACE_S,
        )  # fmt: skip
    except gateway.DeadlineExceeded:
        return False, {"exit": None, "timed_out": True}
    except (gateway.GatewayError, ValueError, OSError, KeyError, TypeError):
        return False, {"exit": None, "timed_out": False}
    if done.returncode == 0:
        return True, {}
    return False, {"exit": int(done.returncode), "timed_out": False}


def _record(
    store: Store,
    cfg: Config,
    claim: _Claimed,
    ok: bool,
    extra: Mapping[str, Any],
    remaining: Callable[[], float] | None = None,
) -> None:
    """Record the outcome, only while the row is still this attempt (``attempts`` unchanged).

    A deliverer that stalled past its lease finds another's attempt count and changes nothing.
    """
    store.set_busy_timeout(_busy_ms(remaining() if remaining else BUDGET_S))
    store.now = datetime.now(UTC)
    stamp = format_ts(store.now)
    with store.write() as tx:
        if ok:
            tx.conn.execute(
                "UPDATE events SET delivered_at = ?, lease_until = NULL, next_attempt_at = NULL "
                "WHERE event_id = ? AND entry_cmd_sha256 = ? AND delivered_at IS NULL "
                "AND attempts = ?",
                (stamp, claim.event_id, claim.sha, claim.attempts),
            )
            return
        retry = format_ts(store.now + timedelta(seconds=backoff_s(claim.attempts)))
        changed = tx.conn.execute(
            "UPDATE events SET next_attempt_at = ?, lease_until = NULL "
            "WHERE event_id = ? AND entry_cmd_sha256 = ? AND delivered_at IS NULL "
            "AND attempts = ?",
            (retry, claim.event_id, claim.sha, claim.attempts),
        ).rowcount
        if changed:  # the row may have been dropped meanwhile (retention): nothing to record
            _log_final(tx, cfg, claim.event_id, claim.hook, claim.attempts, final=False, **extra)


def _release_lease(store: Store, claim: _Claimed) -> None:
    """After an interrupt: the attempt did not finish, so the row is due again at once."""
    try:
        store.set_busy_timeout(_RELEASE_BUSY_MS)
        with store.write() as tx:
            tx.conn.execute(
                "UPDATE events SET lease_until = NULL "
                "WHERE event_id = ? AND entry_cmd_sha256 = ? AND delivered_at IS NULL "
                "AND attempts = ?",
                (claim.event_id, claim.sha, claim.attempts),
            )
    except Exception:  # noqa: BLE001 - the lease expires by itself
        pass


def deliver(
    cfg: Config, *, budget_s: float = BUDGET_S, max_deliveries: int = MAX_DELIVERIES
) -> Report:
    """Deliver due events within the budget; never raises for a failed delivery or a busy store."""
    report = Report()
    started = time.monotonic()

    def remaining() -> float:
        return budget_s - (time.monotonic() - started)

    try:
        store = Store.open(now=datetime.now(UTC), busy_timeout_ms=_busy_ms(remaining()))
    except TqError:
        report.stopped = "store"
        return report
    with store:
        try:
            store.set_busy_timeout(_busy_ms(remaining()))
            with store.write() as tx:
                expire(tx, cfg)
            failed: set[tuple[str, str]] = set()
            while report.attempted < max_deliveries:
                if remaining() <= 0:
                    report.stopped = "budget"
                    break
                taken: list[_Claimed] = []
                try:
                    claim = _claim_next(store, cfg, failed, remaining, report, taken)
                    if claim is None:
                        break
                    report.attempted += 1
                    report.hooks.append(claim.hook)
                    ok, extra = _run_hook(cfg, claim)
                    _record(store, cfg, claim, ok, extra, remaining)
                except (TqError, sqlite3.Error):
                    raise  # a lock that did not clear: the lease expires by itself
                except BaseException:
                    # an interrupt anywhere after the lease was written: the row is due again
                    for held in taken:
                        _release_lease(store, held)
                    raise
                if ok:
                    report.delivered += 1
                else:
                    report.failed += 1
                    failed.add((claim.hook, claim.sha))
            else:
                report.stopped = "limit"
        except (
            TqError
        ):  # a lock that did not clear in time: a failed attempt, never a failed command
            report.stopped = "store"
        except sqlite3.Error:
            report.stopped = "store"
    return report


def has_pending() -> bool:
    """True when the store exists and holds an undelivered row (nothing is created or written)."""
    from . import store as store_module

    if not store_module.exists():
        return False
    try:
        with Store.open() as opened, opened.read() as conn:
            return undelivered_count(conn) > 0
    except (TqError, sqlite3.Error):
        return False


def _busy_ms(left: float) -> int:
    return max(100, int(min(5.0, max(left, 0.0)) * 1000))
