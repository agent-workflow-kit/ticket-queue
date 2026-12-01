"""One board's refresh from the hold check to the commit (issue #19).

``run_board`` strings the pieces together for the refresh command (#21), which owns everything
around it (board selection, ``whoami``, the lease, the output and the exit code):

1. a ``rate_limited`` board is not called until its ``retry_after`` (``held_for`` says how long);
2. the fetch phase: ``fetch.fetch_board``, then, when it did not fail, the re-read set and the
   re-reads (``departures``); no store transaction is open during any ticketctl call;
3. a failed fetch is mapped by the failure table (``failures``) and stored on the board's row,
   with its ``refresh`` log record, under the lease (never under ``dry_run``), and nothing else
   is committed; otherwise the commit phase runs in a
   store opened after the fetch (``refresh.commit_board``), and a failed re-read never skips it.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from . import departures, failures, fetch, refresh
from .config_model import ConfigModel
from .hiddenrules import HiddenRules
from .leases import Lease
from .logs import LogFile
from .store import Store


@dataclass(frozen=True)
class BoardRun:
    board: str
    held_for: int | None = None  # seconds until the board may be called; no call was made
    fetched: fetch.FetchResult | None = None
    rereads: departures.DepartureResult | None = None
    commit: refresh.CommitResult | None = None
    failure: failures.Failure | None = None
    transition: failures.Transition | None = None  # the stored status change of a failure
    duration_ms: int = 0  # the run's duration: the one the refresh log record carries too


def _ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def run_board(
    *,
    board: str,
    site: str,
    cfg: ConfigModel,
    open_store: Callable[[], Store],
    log: LogFile,
    lease: Lease | None,
    now: Callable[[], datetime],
    full: bool = False,
    unowned_claims: bool = False,
    dry_run: bool = False,
    decision_ids: Sequence[str] = (),
) -> BoardRun:
    """Refresh ``board`` of ``site`` (see the module docstring).

    ``open_store`` opens a fresh store (its ``now`` is the commit time, so it must be called after
    the fetch); ``unowned_claims`` is true on the first selected board of the site. ``tool_missing``
    propagates as ``TqError``.
    """
    started = time.monotonic()
    config = cfg.boards[board]
    if not config.enabled:
        raise ValueError(f"board {board} is not enabled")
    hidden = HiddenRules(projects=cfg.hidden.projects, labels=cfg.hidden.labels)

    with open_store() as store, store.read() as conn:
        stored = refresh.stored_state(conn, board)
        state = fetch.load_board_state(conn, board)
    held = failures.retry_remaining(stored, now())
    if held is not None:
        return BoardRun(board, held_for=held)

    fetched = fetch.fetch_board(
        board=board, site=site, source=config.source, hidden=hidden, state=state,
        refresh=cfg.refresh, ticketctl=cfg.ticketctl, full=full, now=now,
    )  # fmt: skip
    if fetched.outcome == "failed":
        assert fetched.failure is not None
        failure = failures.classify(fetched.failure)
        transition = None
        duration = _ms(started)
        if not dry_run:
            with open_store() as store, store.write() as tx:
                if lease is not None:
                    lease.assert_held(tx)  # a lost lease writes nothing
                transition = failures.record_failure(tx, board, failure)
                tx.append_log(
                    log,
                    {
                        "actor": refresh.ACTOR,
                        "actor_source": refresh.ACTOR_SOURCE,
                        "decision_ids": list(decision_ids),
                        **refresh.failure_record(fetched, failure, duration_ms=duration),
                    },
                )
        return BoardRun(
            board, fetched=fetched, failure=failure, transition=transition, duration_ms=duration
        )

    with open_store() as store, store.read() as conn:
        keys = departures.reread_keys(
            conn, board=board, boards=cfg.boards, fetched=fetched, hidden=hidden, now=now(),
            unowned_claims=unowned_claims,
        )  # fmt: skip
    reread = departures.reread(site, keys, ticketctl=cfg.ticketctl, now=now)

    duration = _ms(started)
    with open_store() as store:
        commit = refresh.commit_board(
            store, fetched, hidden=hidden, lease=lease, log=log, departures=reread,
            dry_run=dry_run, decision_ids=decision_ids, duration_ms=duration, hooks=cfg.hooks,
        )  # fmt: skip
    return BoardRun(board, fetched=fetched, rereads=reread, commit=commit, duration_ms=duration)
