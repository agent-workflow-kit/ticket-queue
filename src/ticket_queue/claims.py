"""The claim row, its TTL and labels, and the rules a named claim is checked against (issue #25).

docs/interface.md, Claims. The ``claims`` table is owned here (``ticketstore`` only moves or ends a
row when a moved key merges two tickets); every function runs inside the caller's write
transaction. ``claim KEY`` (``cmd_claim``) and ``next --claim`` (``nextclaim``) share them;
``record`` writes the claim row and its log record for both.

``release`` and the failure counter (``ticket_state``) are in ``cmd_release``; it ends a live claim
and logs it through ``log_release`` too.
The housekeeping sweep (``sweep.run``) ends every lapsed claim through ``end_lapsed``; a command
also ends the lapsed row of the ticket it works on, in case the sweep's batch did not reach it.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from . import accounts, grammars, logs, manual, outbox, ticketstore
from .cli import Context
from .exitcodes import TqError
from .hiddenrules import HiddenRules
from .model import StoredTicket, UnreadableRow, load_ticket
from .rules import HARD, RULES, Eligibility, RuleInputs, StoreFacts, evaluate, is_live
from .store import Tx, format_ts

SYSTEM_ACTOR = "auto:ticket-queue"
_COLUMNS = "claimed_key, holder, labels_json, claimed_at, renewed_at, expires_at, ttl_s"


@dataclass(frozen=True)
class ClaimRecord:
    """One row of ``claims``."""

    site: str
    key: str
    claimed_key: str | None
    holder: str | None
    labels: tuple[str, ...]
    claimed_at: str
    renewed_at: str
    expires_at: str
    ttl_s: int
    labels_readable: bool = True  # False: the stored labels_json is damaged and ``labels`` is empty

    def live(self, now: datetime) -> bool:
        return is_live(self.expires_at, now)

    def held_by(self, holder: str | None) -> bool:
        """A caller holds a claim when both holders are present and equal."""
        return holder is not None and self.holder is not None and holder == self.holder


def get(conn: sqlite3.Connection, site: str, key: str) -> ClaimRecord | None:
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM claims WHERE site = ? AND key = ?", (site, key)
    ).fetchone()
    if row is None:
        return None
    try:
        decoded = json.loads(row[2])
    except (TypeError, ValueError):
        decoded = None
    readable = isinstance(decoded, list) and all(isinstance(x, str) for x in decoded)
    labels: tuple[str, ...] = tuple(decoded) if isinstance(decoded, list) and readable else ()
    return ClaimRecord(
        site, key, row[0], row[1], labels, row[3], row[4], row[5], int(row[6]), readable
    )


def require_readable_labels(record: ClaimRecord) -> None:
    """Refuse (exit 12) a renewal that would rewrite the claim without the pairs it had.

    Only a renewal needs the stored labels; a lapsed row is replaced and another holder's live
    claim is refused without reading them.
    """
    if not record.labels_readable:
        raise TqError(
            "unavailable",
            f"the labels stored for the claim on {record.key} cannot be read; "
            "the store may be damaged",
        )


# --- TTL and labels ------------------------------------------------------------------------------


def seconds(delta: timedelta) -> int:
    """Whole seconds, rounded up."""
    return math.ceil(delta.total_seconds())


def default_ttl_s(ctx: Context) -> int:
    return seconds(grammars.parse_duration(ctx.cfg.claim.ttl, "claim.ttl"))


def requested_ttl_s(ctx: Context, flag: str | None) -> int | None:
    """``--ttl`` in whole seconds (rounded up), checked against ``claim.max_ttl``; None if absent.

    The grammar already refused anything below one second; a value above the configured maximum
    exits 2 ``invalid_argument``.
    """
    if flag is None:
        return None
    wanted = seconds(grammars.parse_duration(grammars.ttl(flag)))
    limit = seconds(grammars.parse_duration(ctx.cfg.claim.max_ttl, "claim.max_ttl"))
    if wanted > limit:
        raise TqError(
            "invalid_argument",
            f"--ttl is above claim.max_ttl ({ctx.cfg.claim.max_ttl})",
        )
    return wanted


def merge_labels(existing: Sequence[str], added: Sequence[str]) -> list[str]:
    """The labels of a renewal: the old pairs, then the new ones; an identical pair is a no-op.

    The 16-pair and 2 KiB limits apply to the result (``too_many_labels``).
    """
    merged = list(dict.fromkeys([*existing, *added]))
    grammars.check_labels(merged)
    return merged


# --- rules ---------------------------------------------------------------------------------------


def owner_board(conn: sqlite3.Connection, ctx: Context, site: str, key: str) -> str | None:
    """The first enabled board, in config order, whose pool holds the ticket."""
    members = {
        r[0]
        for r in conn.execute(
            "SELECT board FROM board_members WHERE site = ? AND key = ?", (site, key)
        )
    }
    for name, board in ctx.cfg.boards.items():
        if board.enabled and name in members:
            return name
    return None


def is_hidden(conn: sqlite3.Connection, ctx: Context, site: str, key: str) -> bool:
    """Whether the stored row is a tombstone or the current config hides it (never described)."""
    try:
        ticket = load_ticket(conn, site, key)
    except UnreadableRow:
        return True  # hidden status unknown: fail closed (D-34)
    if ticket is None:
        return False
    hidden = HiddenRules(projects=ctx.cfg.hidden.projects, labels=ctx.cfg.hidden.labels)
    verdict = evaluate(ticket, RuleInputs.default(hidden, None), StoreFacts()).verdicts["hidden"]
    return verdict.result != "pass"


def skip_live(conn: sqlite3.Connection, site: str, key: str, now: datetime) -> bool:
    row = conn.execute(
        'SELECT "until" FROM skips WHERE site = ? AND key = ?', (site, key)
    ).fetchone()
    return row is not None and is_live(row[0], now)


def pin_live(conn: sqlite3.Connection, site: str, key: str, now: datetime) -> bool:
    row = conn.execute(
        "SELECT expires_at FROM pins WHERE site = ? AND key = ?", (site, key)
    ).fetchone()
    return row is not None and is_live(row[0], now)


def evaluate_named(
    conn: sqlite3.Connection,
    ctx: Context,
    ticket: StoredTicket,
    now: datetime,
    *,
    claimed: bool,
    board: str | None,
    named_claim: bool = True,
    pinned: bool = False,
) -> Eligibility:
    """The rules on ``ticket`` as ``claim KEY`` sees them: its owner board's, else the defaults.

    ``named_claim`` is set: naming a ticket overrides the soft rules as a pin does. ``next
    --claim`` passes ``named_claim=False`` (every rule applies) and ``pinned`` (a live pin of a
    ticket an enabled board owns overrides the soft rules, as it does in the ranking).
    """
    hidden = HiddenRules(projects=ctx.cfg.hidden.projects, labels=ctx.cfg.hidden.labels)
    account = accounts.account_ids(conn, [ticket.site]).get(ticket.site)
    inputs = (
        RuleInputs.for_board(ctx.cfg.boards[board], hidden, account)
        if board is not None
        else RuleInputs.default(hidden, account)
    )
    facts = StoreFacts(
        claimed=claimed,
        skipped=skip_live(conn, ticket.site, ticket.key, now),
        pinned=pinned,
        named_claim=named_claim,
    )
    return evaluate(ticket, inputs, facts)


def first_hard_failure(eligibility: Eligibility, rules: Sequence[str] = tuple(HARD)) -> str | None:
    """The first of ``rules`` (in table order) that fails; unknown never happens for a hard rule."""
    for rule in RULES:
        if rule in rules and eligibility.verdicts[rule].result != "pass":
            return rule
    return None


# --- writing -------------------------------------------------------------------------------------


def log_release(tx: Tx, ctx: Context, ended: dict[str, Any], board: str | None) -> str:
    """The ``release`` record of a claim that ended, and its ``post-release`` event.

    By default the tool ended it itself (``lapsed`` or ``merged``: system actor). ``release`` passes
    the caller's own ``actor``, ``actor_source``, ``decision_ids``, ``failed``, ``forced``,
    ``consecutive_failures`` and ``tty`` in ``ended``. The event is enqueued after the record, in
    the same transaction, unless the post-release hook has no entry or the ticket is hidden (a
    hidden ticket generates no event). Returns the event id (also when no row was written, so a
    ``caused_by`` always names one).
    """
    event_id = outbox.new_event_id()
    site, key = ended["site"], ended["key"]
    fire = outbox.wanted(ctx.cfg.hooks, "post-release") and not ended_is_hidden(
        tx.conn, ctx, site, key
    )
    rec: dict[str, Any] = {
        "event": "release",
        "actor": ended.get("actor", SYSTEM_ACTOR),
        "actor_source": ended.get("actor_source", "system"),
        "decision_ids": ended.get("decision_ids", []),
        "key": key,
        "site": site,
        "requested_keys": _requested(tx.conn, site, key),
        "failed": ended.get("failed", False),
        "reason": ended["reason"],
        "board": board,
    }
    for extra in ("forced", "consecutive_failures", "tty"):
        if extra in ended:
            rec[extra] = ended[extra]
    if ended.get("holder") is not None:
        rec["holder"] = ended["holder"]
    if ended.get("labels"):
        rec["labels"] = list(ended["labels"])
    if fire:
        rec["event_id"] = event_id
    tx.append_log(logs.LogFile.from_config(ctx.cfg), rec)
    if fire:
        count = ended.get("consecutive_failures")
        if count is None:
            row = tx.conn.execute(
                "SELECT consecutive_failures FROM ticket_state WHERE site = ? AND key = ?",
                (site, key),
            ).fetchone()
            count = int(row[0]) if row else 0
        outbox.enqueue_ticket(
            tx, ctx.cfg.hooks, "post-release", event_id, site=site, key=key, board=board,
            holder=ended.get("holder"), labels=list(ended.get("labels") or ()),
            requested_keys=rec["requested_keys"],
            extra={
                "failed": bool(ended.get("failed", False)),
                "reason": ended["reason"],
                "forced": bool(ended.get("forced", False)),
                "actor": ended.get("actor", SYSTEM_ACTOR),
                "claimed_at": ended.get("claimed_at") or format_ts(tx.store.now),
                "consecutive_failures": int(count),
            },
        )  # fmt: skip
    return event_id


def ended_is_hidden(conn: sqlite3.Connection, ctx: Context, site: str, key: str) -> bool:
    """Whether an ended claim's ticket (or, after a merge, the ticket it became) is hidden."""
    if is_hidden(conn, ctx, site, key):
        return True
    for (canonical,) in conn.execute(
        "SELECT key FROM aliases WHERE site = ? AND alias_key = ?", (site, key)
    ).fetchall():
        if is_hidden(conn, ctx, site, canonical):
            return True
    return False


def _requested(conn: sqlite3.Connection, site: str, key: str) -> list[str]:
    return ticketstore.requested_keys(conn, site, key)


def end_lapsed(tx: Tx, ctx: Context, record: ClaimRecord, board: str | None) -> None:
    """Delete a lapsed claim row and record why (``release``, reason ``lapsed``)."""
    tx.conn.execute("DELETE FROM claims WHERE site = ? AND key = ?", (record.site, record.key))
    log_release(
        tx,
        ctx,
        {
            "site": record.site,
            "key": record.key,
            "holder": record.holder,
            "labels": list(record.labels),
            "claimed_at": record.claimed_at,
            "reason": "lapsed",
        },
        board,
    )


def write(
    tx: Tx,
    *,
    site: str,
    key: str,
    holder: str | None,
    labels: Sequence[str],
    now: datetime,
    ttl_s: int,
    previous: ClaimRecord | None,
) -> ClaimRecord:
    """Insert a new claim, or renew ``previous`` (a live claim of the same holder).

    A renewal keeps ``claimed_at``; both set ``renewed_at`` and ``expires_at = now + ttl_s`` and
    the claim's ``claimed_key`` to the key this transaction resolved.
    """
    stamp = format_ts(now)
    expires = format_ts(manual._ceil(now + timedelta(seconds=ttl_s)))  # whole seconds, rounded up
    claimed_at = previous.claimed_at if previous is not None else stamp
    tx.conn.execute(
        "INSERT INTO claims(site, key, claimed_key, holder, labels_json, claimed_at, renewed_at, "
        "expires_at, ttl_s) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(site, key) DO UPDATE SET "
        "claimed_key = excluded.claimed_key, holder = excluded.holder, "
        "labels_json = excluded.labels_json, claimed_at = excluded.claimed_at, "
        "renewed_at = excluded.renewed_at, expires_at = excluded.expires_at, "
        "ttl_s = excluded.ttl_s",
        (site, key, key, holder, json.dumps(list(labels)), claimed_at, stamp, expires, ttl_s),
    )
    row = get(tx.conn, site, key)
    assert row is not None
    return row


def record(
    tx: Tx,
    ctx: Context,
    *,
    site: str,
    key: str,
    board: str | None,
    holder: str | None,
    labels: Sequence[str],
    now: datetime,
    ttl_s: int,
    existing: ClaimRecord | None,
    previous: ClaimRecord | None,
) -> ClaimRecord:
    """Write the claim row of ``claim`` and ``next --claim`` and log it (a new claim or a renewal).

    ``existing`` is the row found for the ticket, live or lapsed; a lapsed one that a new claim
    replaces ends first (``release``, reason ``lapsed``). ``previous`` is the live claim of the
    same holder being renewed, else None.
    The ``post-claim`` event is enqueued here after the ``claim`` record (see ``_post_claim``).
    """
    renewal = previous is not None
    if not renewal and existing is not None and not ctx.dry_run:
        end_lapsed(tx, ctx, existing, board)  # a lapsed claim ends, then a new one starts
    row = write(
        tx, site=site, key=key, holder=holder, labels=labels, now=now, ttl_s=ttl_s,
        previous=previous,
    )  # fmt: skip
    if not ctx.dry_run:
        event_id = outbox.new_event_id()
        fire = _fires_post_claim(ctx, row, previous)
        tx.append_log(
            logs.LogFile.from_config(ctx.cfg),
            {
                **({"event_id": event_id} if fire else {}),
                "event": "claim",
                "actor": ctx.actor,
                "actor_source": ctx.actor_source,
                "decision_ids": list(ctx.decision_ids),
                "key": key,
                "site": site,
                "requested_keys": ticketstore.requested_keys(tx.conn, site, key),
                "labels": list(row.labels),
                "board": board,
                "holder": holder,
                "renewed": renewal,
                "expires_at": row.expires_at,
            },
        )
        if fire:
            outbox.enqueue_ticket(
                tx, ctx.cfg.hooks, "post-claim", event_id, site=site, key=key, board=board,
                holder=holder, labels=list(row.labels),
                requested_keys=ticketstore.requested_keys(tx.conn, site, key),
                extra={
                    "renewed": renewal,
                    "claimed_at": row.claimed_at,
                    "expires_at": row.expires_at,
                    "ttl_s": row.ttl_s,
                },
            )  # fmt: skip
    return row


def _fires_post_claim(ctx: Context, row: ClaimRecord, previous: ClaimRecord | None) -> bool:
    """A new claim, or a renewal that adds a label; a plain renewal fires nothing."""
    if not outbox.wanted(ctx.cfg.hooks, "post-claim"):
        return False
    if previous is None:
        return True
    return bool(Counter(row.labels) - Counter(previous.labels))
