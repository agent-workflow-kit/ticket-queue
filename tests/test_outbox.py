"""The hook outbox: enqueue, payloads, delivery, backoff, retention (issue #30)."""
# ruff: noqa: E501

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ticket_queue import gateway, logs, outbox
from ticket_queue.store import Store

from . import procguard
from .helpers import DeadlineClock, file_text, validate_against, wait_until
from .manualhelpers import events
from .outboxhelpers import (
    CLAIM_EXTRA,
    alive,
    dies,
    enqueue_claim,
    hooks_cfg,
    kill_recorded,
    payloads,
    rows,
    update,
)


def records(event: str = "hook_failed") -> list[dict]:
    return events(event)


def save_cmd(directory: Path) -> str:
    return f'cat > "{directory}/$TICKET_QUEUE_HOOK.$$.json"'


# --- enqueue -------------------------------------------------------------------------------------


def test_no_entry_writes_no_row_and_uses_no_seq() -> None:
    cfg = hooks_cfg()
    with Store.open() as store, store.write() as tx:
        wrote = outbox.enqueue_ticket(
            tx, cfg.hooks, "post-claim", outbox.new_event_id(), site="main", key="AB-1",
            board=None, holder=None, labels=[], requested_keys=[], extra=CLAIM_EXTRA,
        )  # fmt: skip
        assert tx.get_meta("seq") == "0"
    assert wrote is False and rows() == []


def test_one_row_per_distinct_entry_shares_event_id_and_seq() -> None:
    cfg = hooks_cfg(post_claim=[{"cmd": "true"}, {"cmd": "echo hi"}, {"cmd": "true"}])
    (event_id,) = enqueue_claim(cfg)
    found = rows()
    assert len(found) == 2
    assert {r["event_id"] for r in found} == {event_id} and len({r["seq"] for r in found}) == 1
    assert {r["entry_cmd_sha256"] for r in found} == {
        outbox.entry_hash("true"),
        outbox.entry_hash("echo hi"),
    }


def test_a_rollback_leaves_no_event_and_no_seq() -> None:
    cfg = hooks_cfg(post_claim=[{"cmd": "true"}])
    with pytest.raises(RuntimeError), Store.open() as store, store.write() as tx:
        outbox.enqueue_ticket(
            tx, cfg.hooks, "post-claim", outbox.new_event_id(), site="main", key="AB-1",
            board=None, holder=None, labels=[], requested_keys=[], extra=CLAIM_EXTRA,
        )  # fmt: skip
        raise RuntimeError("the state change failed")
    assert rows() == []
    with Store.open() as store, store.read() as conn:
        assert conn.execute("SELECT value FROM meta WHERE key = 'seq'").fetchone()[0] == "0"


def test_the_payload_validates_and_seq_is_shared_with_the_log() -> None:
    cfg = hooks_cfg(post_claim=[{"cmd": "true"}])
    with Store.open() as store, store.write() as tx:
        rec = tx.append_log(
            logs.LogFile.from_config(cfg),
            {
                "event": "hook_failed", "actor": "auto:ticket-queue", "actor_source": "system",
                "decision_ids": [], "hook": "post-claim", "event_id": "e" * 8, "attempts": 1,
                "final": False,
            },
        )  # fmt: skip
    (event_id,) = enqueue_claim(cfg)
    payload = json.loads(rows()[0]["payload_json"])
    validate_against("hooks/post-claim.json", payload)
    assert payload["event_id"] == event_id and payload["seq"] > rec["seq"]


def test_payload_values_that_break_their_pattern_are_dropped() -> None:
    payload = outbox.build_payload(
        "post-claim", "e" * 8, "2026-12-01T09:00:00Z", 1, object_type="ticket",
        object_id="main:AB-1", board="Bad Board\n", key="ab-1", site="main\x00",
        holder="evil\nholder", labels=["run=7", "x=‮", "UP=1", "ok.k=v w"],
        requested_keys=["CD-2", "<script>", "AB-1", "AB-1"], extra={},
    )  # fmt: skip
    assert payload["board"] is None and payload["key"] is None and payload["site"] is None
    assert payload["holder"] is None
    assert payload["labels"] == ["run=7"]
    assert payload["requested_keys"] == ["AB-1", "CD-2"]


@pytest.mark.parametrize("bad", ["", "a b", "x" * 194, "line\nbreak"])
def test_a_bad_object_id_refuses_the_event(bad: str) -> None:
    with pytest.raises(ValueError):
        outbox.build_payload(
            "post-claim", "e" * 8, "2026-12-01T09:00:00Z", 1, object_type="ticket",
            object_id=bad, board=None, key=None, site=None, holder=None, labels=[],
            requested_keys=[], extra={},
        )  # fmt: skip


def test_hook_env_never_carries_a_sibling_tools_names() -> None:
    cfg = hooks_cfg()
    cfg.ticketctl.pass_env.append("MY_TOKEN")
    cfg.claude_session.pass_env.append("OTHER_SECRET")
    env = outbox.hook_env(
        cfg, "post-claim", "ticket", "main:AB-1",
        {"PATH": "/bin", "MY_TOKEN": "t", "OTHER_SECRET": "s", "TICKETCTL_X": "1", "KEEP": "k",
         "TICKET_QUEUE_ID": "stale"},
    )  # fmt: skip
    assert env == {
        "PATH": "/bin", "KEEP": "k", "TICKET_QUEUE_HOOK": "post-claim",
        "TICKET_QUEUE_ID": "main:AB-1", "TICKET_QUEUE_OBJECT_TYPE": "ticket",
    }  # fmt: skip


def test_backoff_doubles_from_a_minute_to_six_hours() -> None:
    assert [outbox.backoff_s(n) for n in (1, 2, 3, 4)] == [60, 120, 240, 480]
    assert (
        outbox.backoff_s(9) == 15360
        and outbox.backoff_s(10) == 6 * 3600
        and outbox.backoff_s(500) == 6 * 3600
    )


# --- delivery ------------------------------------------------------------------------------------


def test_a_delivery_runs_the_hook_with_the_payload_on_stdin_and_the_variables(
    tmp_path: Path,
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    cfg = hooks_cfg(
        post_claim=[
            {
                "cmd": save_cmd(out)
                + '; echo "$TICKET_QUEUE_ID $TICKET_QUEUE_OBJECT_TYPE" > "'
                + str(out)
                + '/vars"'
            }
        ]
    )
    (event_id,) = enqueue_claim(cfg)
    report = outbox.deliver(cfg)
    assert (report.attempted, report.delivered, report.failed) == (1, 1, 0)
    (got,) = payloads(out)
    assert got["event_id"] == event_id
    validate_against("hooks/post-claim.json", got)
    assert (out / "vars").read_text() == "main:AB-1 ticket\n"
    (row,) = rows()
    assert row["delivered_at"] and row["lease_until"] is None and row["attempts"] == 1
    assert outbox.deliver(cfg).attempted == 0  # delivered rows are never run again


def test_a_failing_hook_backs_off_and_logs_each_failed_attempt() -> None:
    cfg = hooks_cfg(post_claim=[{"cmd": "exit 3"}])
    enqueue_claim(cfg)
    report = outbox.deliver(cfg)
    assert (report.attempted, report.failed) == (1, 1)
    (row,) = rows()
    assert row["delivered_at"] is None and row["attempts"] == 1 and row["lease_until"] is None
    assert row["next_attempt_at"] > row["created_at"]
    (rec,) = records()
    assert (rec["exit"], rec["timed_out"], rec["final"], rec["attempts"]) == (3, False, False, 1)
    validate_against("log.json", rec)
    assert outbox.deliver(cfg).attempted == 0  # not due yet
    update("UPDATE events SET next_attempt_at = '2000-01-01T00:00:00Z'")
    assert outbox.deliver(cfg).attempted == 1
    assert rows()[0]["attempts"] == 2 and len(records()) == 2


def test_an_entry_that_failed_once_makes_its_other_events_wait() -> None:
    cfg = hooks_cfg(post_claim=[{"cmd": "exit 1"}])
    enqueue_claim(cfg, n=3)
    report = outbox.deliver(cfg)
    assert report.attempted == 1
    assert sorted(r["attempts"] for r in rows()) == [0, 0, 1]


def test_one_command_makes_at_most_ten_deliveries_in_seq_order(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    cfg = hooks_cfg(post_claim=[{"cmd": f'echo "$TICKET_QUEUE_ID" >> "{out}/log"'}])
    enqueue_claim(cfg, n=12)
    report = outbox.deliver(cfg)
    assert (report.attempted, report.stopped) == (10, "limit")
    assert len(rows("delivered_at IS NULL")) == 2
    assert len((out / "log").read_text().splitlines()) == 10


def test_a_hanging_hook_is_cut_by_its_timeout_and_the_group_dies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pidfile = tmp_path / "pid"
    # The 1 s hook timeout starts once the hook has recorded its pid (see DeadlineClock).
    monkeypatch.setattr(gateway, "time", DeadlineClock(lambda: file_text(pidfile) != ""))
    cfg = hooks_cfg(post_claim=[{"cmd": f"sleep 60 & echo $! > {pidfile}; wait", "timeout": 1}])
    enqueue_claim(cfg)
    try:
        report = outbox.deliver(cfg)  # no elapsed-time window: the hook sleeps 60 s, so only its
    finally:  # timeout can end it, and the record below says the timeout did
        kill_recorded(pidfile)
    assert report.failed == 1
    (rec,) = records()
    assert rec["timed_out"] is True and rec["exit"] is None
    assert dies(int(pidfile.read_text()))


def test_a_hook_that_ignores_sigterm_is_killed_after_the_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pidfile = tmp_path / "pid"
    # The pid is recorded after the trap is set, and the 1 s timeout starts then.
    monkeypatch.setattr(gateway, "time", DeadlineClock(lambda: file_text(pidfile) != ""))
    cmd = f"trap '' TERM; echo $$ > {pidfile}; while :; do sleep 1; done"
    cfg = hooks_cfg(post_claim=[{"cmd": cmd, "timeout": 1}])
    enqueue_claim(cfg)
    try:
        outbox.deliver(cfg)  # the hook never ends by itself: only the SIGKILL after the grace can
    finally:
        kill_recorded(pidfile)
    assert dies(int(pidfile.read_text()))
    assert records()[0]["timed_out"] is True


def test_the_budget_bounds_the_phase_and_a_late_start_is_refused() -> None:
    cfg = hooks_cfg(post_claim=[{"cmd": "sleep 60", "timeout": 600}])
    enqueue_claim(cfg, n=2)
    # The hook sleeps 60 s and its own timeout is 600 s: only the 2 s budget can end it, and a
    # failed (not delivered) first attempt with the second refused says the budget did.
    report = outbox.deliver(cfg, budget_s=2.0)
    assert report.attempted == 1 and report.failed == 1
    again = outbox.deliver(cfg, budget_s=0.5)  # under a second left: nothing starts
    assert again.attempted == 0 and again.stopped in ("budget", "limit", None)


def test_a_flooding_hook_is_cut_by_the_output_cap() -> None:
    cfg = hooks_cfg(post_claim=[{"cmd": "yes | head -c 5000000; yes >&2 | head -c 5000000"}])
    enqueue_claim(cfg)
    report = outbox.deliver(cfg)
    assert report.failed == 1 and records()[0]["exit"] is None


def test_a_hook_that_closes_stdin_without_reading_still_succeeds() -> None:
    cfg = hooks_cfg(post_claim=[{"cmd": "exec <&-; exit 0"}])
    enqueue_claim(cfg)
    assert outbox.deliver(cfg).delivered == 1


def test_a_missing_program_is_a_failed_attempt_not_an_error() -> None:
    cfg = hooks_cfg(post_claim=[{"cmd": "/nonexistent/hook-program"}])
    enqueue_claim(cfg)
    assert outbox.deliver(cfg).failed == 1 and records()[0]["exit"] == 127


def test_a_child_that_outlives_the_hook_does_not_fail_it(tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    cmd = f"(sleep 30 >/dev/null 2>&1 & echo $! > {pidfile})"
    cfg = hooks_cfg(post_claim=[{"cmd": cmd}])
    enqueue_claim(cfg)
    try:
        report = outbox.deliver(cfg)
        survived = alive(int(pidfile.read_text()))
    finally:
        kill_recorded(pidfile)
    # No elapsed-time window: had delivery waited for the child, the child (sleep 30) would have
    # ended first and ``survived`` would be false.
    assert report.delivered == 1
    assert survived  # a backgrounded hook that redirected its output keeps running


def test_a_child_holding_the_pipes_is_killed_with_the_group(tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    cfg = hooks_cfg(post_claim=[{"cmd": f"sleep 30 & echo $! > {pidfile}"}])
    enqueue_claim(cfg)
    try:
        report = outbox.deliver(cfg)
        dead = dies(int(pidfile.read_text()))
    finally:
        kill_recorded(pidfile)
    assert report.delivered == 1 and dead


def test_an_async_entry_counts_as_delivered_once_started_and_is_not_retried(
    tmp_path: Path, process_launches: procguard.Launches
) -> None:
    gate = tmp_path / "ran"
    cfg = hooks_cfg(post_claim=[{"cmd": f"cat > {gate}; exit 1", "async": True}])
    enqueue_claim(cfg)
    report = outbox.deliver(cfg)
    assert report.delivered == 1 and rows()[0]["delivered_at"]
    wait_until("the async hook to write its payload", lambda: file_text(gate) != "")
    assert json.loads(gate.read_text())["hook"] == "post-claim"
    # the child writes the file and then exits 1: wait for that exit so the teardown finds no child
    wait_until(
        "the async hook child to exit",
        lambda: all(item.popen.poll() is not None for item in process_launches.items),
    )
    assert outbox.deliver(cfg).attempted == 0 and records() == []


def test_a_live_lease_blocks_and_an_expired_one_does_not() -> None:
    cfg = hooks_cfg(post_claim=[{"cmd": "true"}])
    enqueue_claim(cfg)
    update("UPDATE events SET lease_until = '2999-01-01T00:00:00Z'")
    assert outbox.deliver(cfg).attempted == 0
    update("UPDATE events SET lease_until = '2000-01-01T00:00:00Z'")
    assert outbox.deliver(cfg).delivered == 1


def test_a_removed_or_edited_entry_ends_its_rows_with_a_final_record() -> None:
    old = hooks_cfg(post_claim=[{"cmd": "true"}])
    (event_id,) = enqueue_claim(old)
    edited = hooks_cfg(post_claim=[{"cmd": "true # edited"}])
    report = outbox.deliver(edited)
    assert (report.dead, report.attempted) == (1, 0) and rows() == []
    (rec,) = records()
    assert (rec["event_id"], rec["final"], rec["attempts"]) == (event_id, True, 1)
    validate_against("log.json", rec)
    assert outbox.deliver(edited).dead == 0


def test_an_event_older_than_retention_is_dropped_with_a_final_record() -> None:
    cfg = hooks_cfg(post_claim=[{"cmd": "exit 1"}])
    (event_id,) = enqueue_claim(cfg)
    outbox.deliver(cfg)
    update("UPDATE events SET created_at = '2000-01-01T00:00:00Z'")
    outbox.deliver(cfg)
    assert rows() == []
    final = [r for r in records() if r["final"]]
    assert [(r["event_id"], r["attempts"]) for r in final] == [(event_id, 1)]


def test_retention_keeps_a_young_event_and_a_delivered_one() -> None:
    cfg = hooks_cfg(post_claim=[{"cmd": "true"}])
    enqueue_claim(cfg, n=2)
    update(
        "UPDATE events SET created_at = '2000-01-01T00:00:00Z' WHERE seq = (SELECT min(seq) FROM events)"
    )
    update(
        "UPDATE events SET delivered_at = '2000-01-02T00:00:00Z' WHERE seq = (SELECT min(seq) FROM events)"
    )
    outbox.deliver(cfg)
    assert len(rows()) == 2 and records() == []


def test_counts_of_undelivered_and_orphan_rows() -> None:
    cfg = hooks_cfg(post_claim=[{"cmd": "true"}])
    enqueue_claim(cfg, n=2)
    other = hooks_cfg(post_claim=[{"cmd": "false"}])
    with Store.open() as store, store.read() as conn:
        assert outbox.undelivered_count(conn) == 2
        assert outbox.orphan_count(conn, cfg.hooks) == 0
        assert outbox.orphan_count(conn, other.hooks) == 2


def test_a_busy_store_is_a_failed_attempt_never_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from ticket_queue.exitcodes import TqError

    cfg = hooks_cfg(post_claim=[{"cmd": "true"}])
    enqueue_claim(cfg)

    def busy(*a: object, **k: object) -> None:
        raise TqError("unavailable", "busy", reason="contended")

    monkeypatch.setattr(Store, "open", busy)
    assert outbox.deliver(cfg).stopped == "store"


# --- round 1 review fixes ------------------------------------------------------------------------


def enqueue_release(cfg: object, key: str = "AB-2") -> str:
    event_id = outbox.new_event_id()
    with Store.open() as store, store.write() as tx:
        outbox.enqueue_ticket(
            tx, cfg.hooks, "post-release", event_id, site="main", key=key, board="zeta",  # type: ignore[attr-defined]
            holder="h", labels=[], requested_keys=[],
            extra={"failed": False, "reason": "released", "forced": False, "actor": "human:me",
                   "claimed_at": "2026-12-01T09:00:00Z", "consecutive_failures": 0},
        )  # fmt: skip
    return event_id


def test_a_failing_entry_with_many_due_rows_does_not_starve_another_entry(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    cfg = hooks_cfg(post_claim=[{"cmd": "exit 1"}], post_release=[{"cmd": save_cmd(out)}])
    enqueue_claim(cfg, n=105)
    healthy = enqueue_release(cfg)
    report = outbox.deliver(cfg)
    assert report.delivered == 1
    assert [p["event_id"] for p in payloads(out)] == [healthy]


def test_the_busy_timeout_of_each_transaction_is_bounded_by_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3
    import threading
    from types import SimpleNamespace

    from ticket_queue import statedir

    started = tmp_path / "started"
    held = tmp_path / "held"  # the test holds the store's write lock before the hook may finish
    cmd = f"echo x > {started}; n=0; while [ ! -f {held} ] && [ $n -lt 6000 ]; do n=$((n+1)); sleep 0.01; done"
    cfg = hooks_cfg(post_claim=[{"cmd": cmd}])
    enqueue_claim(cfg)
    # A virtual budget clock (origin 0, not the wall clock): no time has passed until the hook has
    # started, and 1.5 s have passed after. The transaction that records the attempt must then
    # wait at most the 1.5 s left of the 3 s budget, whatever the real elapsed time was.
    monkeypatch.setattr(
        outbox,
        "time",
        SimpleNamespace(monotonic=lambda: 1.5 if file_text(started) != "" else 0.0),
    )
    busy_ms: list[int] = []
    real_set = Store.set_busy_timeout

    def spy(self: Store, ms: int) -> None:
        busy_ms.append(ms)
        real_set(self, ms)

    monkeypatch.setattr(Store, "set_busy_timeout", spy)
    release = threading.Event()
    holding = threading.Event()

    def hold_the_lock() -> None:
        wait_until("the hook to start", lambda: file_text(started) != "")
        db = sqlite3.connect(statedir.state_directory() / "state.db", isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            holding.set()
            held.write_text("held")
            release.wait(60)
            db.execute("ROLLBACK")
        finally:
            db.close()

    thread = threading.Thread(target=hold_the_lock)
    thread.start()
    try:
        report = outbox.deliver(cfg, budget_s=3.0)
    finally:
        release.set()
        thread.join(timeout=60)
    assert holding.is_set() and report.attempted == 1
    assert report.stopped == "store"  # the recording transaction gave up on the held lock
    assert busy_ms[0] == 3000 and busy_ms[-1] == 1500  # what was left, not the 5 s default


def test_an_interrupt_while_recording_releases_the_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = hooks_cfg(post_claim=[{"cmd": "true"}])
    enqueue_claim(cfg)

    def interrupted(*a: object, **k: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(outbox, "_record", interrupted)
    with pytest.raises(KeyboardInterrupt):
        outbox.deliver(cfg)
    (row,) = rows()
    assert row["delivered_at"] is None and row["lease_until"] is None and row["attempts"] == 1


def test_releasing_a_lease_waits_up_to_two_seconds_for_a_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[int] = []
    real = Store.set_busy_timeout

    def spy(self: Store, ms: int) -> None:
        seen.append(ms)
        real(self, ms)

    monkeypatch.setattr(Store, "set_busy_timeout", spy)
    cfg = hooks_cfg(post_claim=[{"cmd": "true"}])
    enqueue_claim(cfg)

    def interrupted(*a: object, **k: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(outbox, "_record", interrupted)
    with pytest.raises(KeyboardInterrupt):
        outbox.deliver(cfg)
    assert seen[-1] >= 2000


def test_a_corrupt_payload_is_a_failed_attempt_with_a_backoff_and_a_record() -> None:
    cfg = hooks_cfg(post_claim=[{"cmd": "true"}])
    enqueue_claim(cfg)
    update("UPDATE events SET payload_json = 'not json'")
    report = outbox.deliver(cfg)
    assert (report.attempted, report.failed) == (1, 1)
    (row,) = rows()
    assert (
        row["attempts"] == 1 and row["next_attempt_at"] is not None and row["lease_until"] is None
    )
    (rec,) = records()
    assert rec["final"] is False and rec["attempts"] == 1
    assert (
        outbox.deliver(cfg).attempted == 0
    )  # backed off, not retried at the front of every command


@pytest.mark.parametrize("ok", [True, False])
def test_a_stale_deliverers_record_changes_nothing(ok: bool) -> None:
    from datetime import UTC, datetime

    cfg = hooks_cfg(post_claim=[{"cmd": "true"}])
    enqueue_claim(cfg)
    with Store.open(now=datetime.now(UTC)) as store:
        pending: list[outbox._Claimed] = []
        claim = outbox._claim_next(store, cfg, set(), lambda: 5.0, outbox.Report(), pending)
        assert claim is not None and claim.attempts == 1
        # the lease expired and another process took the row: attempts 2, a live lease
        update("UPDATE events SET attempts = 2, lease_until = '2999-01-01T00:00:00Z'")
        outbox._record(store, cfg, claim, ok, {"exit": 1, "timed_out": False})
        outbox._release_lease(store, claim)
    (row,) = rows()
    assert row["delivered_at"] is None and row["next_attempt_at"] is None
    assert row["lease_until"] == "2999-01-01T00:00:00Z" and records() == []
