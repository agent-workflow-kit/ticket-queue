"""A row whose identifying text is damaged is removed by rowid, never matched by its escape (D-35).

Rows of ``claims``, ``pins``, ``skips``, ``ticket_state``, ``rerank_results`` and ``events`` that
name nothing (a ``site``, ``key``, ``board``, ``input_hash``, ``event_id``, ``hook`` or
``entry_cmd_sha256`` that is not UTF-8) are deleted silently by ``rowid``: no record, no event, no
count, and a batch of them always makes progress. A damaged event never runs its hook, and a stale
lease with a damaged token or expiry is still taken over. The damage is injected straight into the
store (no supported writer produces it).
"""

from __future__ import annotations

import json
import signal
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType

import pytest

from tests.claimhelpers import good, live
from tests.cmdhelpers import run
from tests.fakes import FakeBins
from tests.helpers import validate_against
from tests.manualhelpers import CONFIG, log_records, sql
from tests.outboxhelpers import rows as event_rows
from tests.prunehelpers import prune
from tests.readhelpers import add_claim, seed_ok
from tests.test_junk_rows import ACCOUNT, HIDDEN_CONFIG, READ_COMMANDS, build, outputs
from tests.test_leases import NOW, acquire, dead_pid, seed, state
from tests.test_outbox_commands import config_with
from ticket_queue import hiddenrows, model
from ticket_queue.hiddenrules import HiddenRules
from ticket_queue.store import Store

MANY = 600  # more than one batch (retention.BATCH and sweep.LIMIT are 500)
OLD = "2020-01-01T00:00:00Z"
BAD = "CAST(x'ff' || CAST(i AS BLOB) AS TEXT)"  # a unique damaged text per generated row
SERIES = f"WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < {MANY}) "


@contextmanager
def finishes(seconds: int = 60) -> Iterator[None]:
    """Fail the test instead of hanging when the body loops forever."""

    def stop(_signum: int, _frame: FrameType | None) -> None:
        raise AssertionError("the command did not finish: it loops over a damaged row")

    old = signal.signal(signal.SIGALRM, stop)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def damaged_counts() -> dict[str, int]:
    """How many rows of each table have an identifying column that is not UTF-8."""
    cols = {
        "claims": ("site", "key"),
        "pins": ("site", "key"),
        "skips": ("site", "key"),
        "ticket_state": ("site", "key"),
        "rerank_results": ("board", "input_hash"),
        "events": ("event_id", "hook", "entry_cmd_sha256"),
    }
    out = {}
    for table, names in cols.items():
        test = " OR ".join(f"instr(CAST({c} AS BLOB), x'ff') > 0" for c in names)
        out[table] = sql(f"SELECT count(*) FROM {table} WHERE {test}")[0][0]  # noqa: S608
    return out


def inject_many() -> None:
    """MANY damaged rows in every table, all old enough to be pruned."""
    sql(
        SERIES
        + "INSERT INTO claims(site, key, claimed_at, renewed_at, expires_at, ttl_s) "
        + f"SELECT 'main', {BAD}, '{OLD}', '{OLD}', '{OLD}', 1 FROM n"
    )
    sql(
        SERIES
        + "INSERT INTO pins(site, key, pin_position, created_at) "
        + f"SELECT 'main', {BAD}, i, '{OLD}' FROM n"
    )
    sql(
        SERIES
        + 'INSERT INTO skips(site, key, source, "until", created_at) '
        + f"SELECT 'main', {BAD}, 'human', '{OLD}', '{OLD}' FROM n"
    )
    sql(
        SERIES
        + "INSERT INTO ticket_state(site, key, consecutive_failures) "
        + f"SELECT 'main', {BAD}, 1 FROM n"
    )
    sql(
        SERIES
        + "INSERT INTO rerank_results(board, input_hash, result_json, expires_at) "
        + f"SELECT {BAD}, 'h', '{{}}', '{OLD}' FROM n"
    )
    sql(
        SERIES
        + "INSERT INTO events(event_id, seq, hook, entry_cmd_sha256, payload_json, created_at, "
        + "delivered_at) "
        + f"SELECT {BAD}, i, 'post-claim', 'a', '{{}}', '{OLD}', '{OLD}' FROM n"
    )
    # the same damaged identifiers also name a ticket row, so the retention joins match them
    sql(
        SERIES
        + "INSERT INTO tickets(site, key, ticket_json, read_at, first_seen, last_seen, "
        + "state_since) "
        + f"SELECT 'main', {BAD}, '{{}}', '{OLD}', '{OLD}', '{OLD}', '{OLD}' FROM n"
    )


def test_prune_finishes_over_more_damaged_rows_than_one_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clean = outputs(build(tmp_path / "a", monkeypatch, None), capsys, READ_COMMANDS)
    cfg = build(tmp_path / "b", monkeypatch, None)
    inject_many()
    assert all(n >= MANY for n in damaged_counts().values())
    with finishes():
        body = prune(capsys, cfg)
    assert damaged_counts() == dict.fromkeys(damaged_counts(), 0)
    assert body["removed"]["claims_lapsed"] == 0  # silent: a damaged row is in no count
    assert outputs(cfg, capsys, READ_COMMANDS) == clean


@pytest.mark.parametrize(
    "argv", [("pin", "AB-1"), ("skip", "AB-1"), ("release", "AB-2", "--holder", "agent-1")]
)
def test_a_state_changing_command_finishes_and_heals_over_many_damaged_rows(
    argv: tuple[str, ...], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    cfg = build(tmp_path, monkeypatch, None)
    inject_many()
    with finishes():
        code, out, err = run(capsys, cfg, *argv, "--json")
    assert code == 0 and "internal" not in out + err, (out, err)
    after = damaged_counts()
    for table in ("claims", "pins", "skips", "ticket_state", "rerank_results"):
        assert after[table] == 0, table
    records = [r for r in log_records() if r["event"] in ("release", "pin_dropped")]
    assert not any("\\x" in json.dumps(r) or "\x00" in json.dumps(r) for r in records)


def test_a_damaged_row_is_dropped_with_no_record_and_the_others_are_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = build(tmp_path, monkeypatch, None)
    inject_many()
    before = sql("SELECT key FROM pins WHERE instr(CAST(key AS BLOB), x'ff') = 0 ORDER BY key")
    n_records = len(log_records())
    run(capsys, cfg, "prune", "--json")
    assert sql("SELECT key FROM pins ORDER BY key") == before
    assert sql("SELECT key FROM claims WHERE key = 'AB-2'") == [("AB-2",)]
    assert not [r for r in log_records()[n_records:] if r["event"] in ("release", "pin_dropped")]


def test_a_dry_run_prune_over_damaged_rows_finishes_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = build(tmp_path, monkeypatch, None)
    inject_many()
    before = damaged_counts()
    with finishes():
        code, out, err = run(capsys, cfg, "prune", "--dry-run", "--json")
    assert code == 0 and "internal" not in out + err
    assert damaged_counts() == before


# --- events -------------------------------------------------------------------------------------


@pytest.mark.parametrize("column", ["event_id", "hook", "entry_cmd_sha256"])
def test_a_damaged_event_never_runs_its_hook_nor_records_a_failure(
    column: str, tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "hook-out"
    out.mkdir()
    cfg = config_with(tmp_path, out, hooks=("post-claim",))
    seed_ok("AB-1")
    seed_ok("AB-2")
    live(fakebin, good("AB-1"), good("AB-2"), account=ACCOUNT)
    assert run(capsys, cfg, "claim", "AB-1", "--holder", "h", "--json")[0] == 0
    (delivered,) = list(out.iterdir())
    delivered.unlink()
    sql("UPDATE events SET delivered_at = NULL, attempts = 0, lease_until = NULL")
    sql(f"UPDATE events SET {column} = CAST(x'ff41' AS TEXT)")  # noqa: S608
    failed_before = len([r for r in log_records() if r["event"] == "hook_failed"])
    for _ in range(3):
        code, o, e = run(capsys, cfg, "pin", "AB-2", "--json")
        assert "internal" not in o + e
        run(capsys, cfg, "unpin", "AB-2", "--json")
    assert list(out.iterdir()) == []  # the hook never ran
    assert len([r for r in log_records() if r["event"] == "hook_failed"]) == failed_before
    assert all(r["delivered_at"] is None for r in event_rows()) or event_rows() == []
    run(capsys, cfg, "prune", "--json")
    assert damaged_counts()["events"] == 0


# --- leases -------------------------------------------------------------------------------------


@pytest.mark.parametrize("column", ["token", "expires_at", "holder_start"])
def test_a_stale_lease_with_a_damaged_column_is_taken_over(tmp_path: Path, column: str) -> None:
    d = state(tmp_path)
    seed(d, pid=dead_pid(tmp_path), start="gone:1", expires=NOW)
    with sqlite3.connect(d / "state.db") as db:
        db.execute(f"UPDATE leases SET {column} = CAST(x'ff41' AS TEXT)")  # noqa: S608
    taken = acquire(d, datetime(2026, 11, 29, 14, 0, 0, tzinfo=UTC))
    assert taken is not None and taken.took_over


# --- a damaged claim is not listed ---------------------------------------------------------------


def damaged_live_claim(column: str) -> None:
    add_claim("AB-1")
    sql(f"UPDATE claims SET {column} = CAST(x'1b5b33316d0aff' AS TEXT) WHERE key = 'AB-1'")  # noqa: S608


@pytest.mark.parametrize("config_text", [CONFIG, HIDDEN_CONFIG], ids=["no-hidden", "hidden-rules"])
@pytest.mark.parametrize("column", ["site", "key"])
def test_a_damaged_claim_is_omitted_from_claims_in_json_and_text(
    column: str, config_text: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    build(tmp_path / "a", monkeypatch, None, config_text=config_text)
    clean = run(capsys, tmp_path / "a" / "config.yaml", "claims", "--json")
    cfg = build(tmp_path / "b", monkeypatch, None, config_text=config_text)
    damaged_live_claim(column)
    code, out, err = run(capsys, cfg, "claims", "--json")
    assert code == clean[0] == 0
    validate_against("cli/claims.json", json.loads(out))
    body = json.loads(out)
    assert body["count"] == len(body["claims"]) and not any(c.get("hidden") for c in body["claims"])
    assert "\x1b" not in out and "\\u001b" not in out and "\\\\x" not in out
    code, text, err = run(capsys, cfg, "claims")
    assert code == 0 and "\x1b" not in text + err and "\x00" not in text + err
    assert "\\x" not in text + err and "hidden" not in text


def test_the_claims_listing_is_the_same_with_and_without_the_damaged_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clean_cfg = build(tmp_path / "a", monkeypatch, None)
    clean = [run(capsys, clean_cfg, "claims", *a) for a in (("--json",), (), ("--board", "zeta"))]
    cfg = build(tmp_path / "b", monkeypatch, None)
    damaged_live_claim("key")
    dirty = [run(capsys, cfg, "claims", *a) for a in (("--json",), (), ("--board", "zeta"))]

    def scrub(r: tuple[int, str, str]) -> tuple[int, str, str]:
        return r[0], sanitize_ts(r[1]), r[2]

    assert [scrub(r) for r in dirty] == [scrub(r) for r in clean]


def sanitize_ts(text: str) -> str:
    import re

    return re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ|\d+s\b|\"expires_in_s\": \d+", "<x>", text)


# --- units --------------------------------------------------------------------------------------


def test_a_damaged_ident_is_hidden_among_even_when_no_rule_hides_it(tmp_path: Path) -> None:
    ident = ("main", model.tolerant_text(b"AB-\xff1"))
    ordinary = ("main", "AB-1")
    with Store.open(tmp_path / "s") as store, store.read() as conn:
        got = hiddenrows.hidden_among(conn, HiddenRules(projects=(), labels=()), [ident, ordinary])
    assert got == {ident}


def test_a_damaged_seq_counts_as_zero_and_a_number_still_counts(tmp_path: Path) -> None:
    with Store.open(tmp_path / "s") as store:
        with store.write() as tx:
            tx.conn.execute("UPDATE meta SET value = CAST(x'ff31' AS TEXT) WHERE key = 'seq'")
        with store.write() as tx:
            assert tx.next_seq() == 1
        with store.write() as tx:
            assert tx.next_seq() == 2
