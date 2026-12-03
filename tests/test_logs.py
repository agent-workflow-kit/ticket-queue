"""log.jsonl: append, seq allocation, rotation, concurrency, hostile files and export."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from ticket_queue import logs
from ticket_queue.exitcodes import TqError
from ticket_queue.logs import InvalidRecord, LogFile

from .helpers import SCHEMAS, clean_env, run_cli, validate_against

T0 = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def rec(event: str = "unpin", **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "event": event,
        "actor": "auto:ticket-queue",
        "actor_source": "system",
        "decision_ids": [],
    }
    if event == "unpin":
        base.update(key="ABC-1", site="main", requested_keys=[])
    elif event == "prune":
        base.update(counts={"tickets": 1})
    base.update(extra)
    return base


def claim(**extra: Any) -> dict[str, Any]:
    return rec(
        "claim",
        key="ABC-1",
        site="main",
        requested_keys=[],
        renewed=False,
        expires_at="2026-01-01T00:00:00Z",
        **extra,
    )


def make(tmp_path: Path, max_bytes: int = 10 * 1024 * 1024, keep: int = 3) -> LogFile:
    return LogFile(directory=tmp_path / "state" / "ticket-queue", max_bytes=max_bytes, keep=keep)


def lines(log: LogFile) -> list[dict[str, Any]]:
    return list(log.records())


# --- append ----------------------------------------------------------------------------------


def test_append_writes_a_valid_private_record(tmp_path: Path) -> None:
    log = make(tmp_path)
    out = log.append(rec(), now=T0)
    assert (out["v"], out["seq"], out["ts"]) == (1, 1, "2026-01-02T03:04:05Z")
    path = log.directory / "log.jsonl"
    validate_against("log.json", json.loads(path.read_text()))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(log.directory.stat().st_mode) == 0o700
    assert path.read_text().count("\n") == 1


def test_seq_increments(tmp_path: Path) -> None:
    log = make(tmp_path)
    assert [log.append(rec())["seq"] for _ in range(3)] == [1, 2, 3]


def test_floor_seq_and_tail_both_count(tmp_path: Path) -> None:
    log = make(tmp_path)
    assert log.append(rec(), floor_seq=10)["seq"] == 11
    # the store rolled back and its counter is behind the line already written
    assert log.append(rec(), floor_seq=3)["seq"] == 12
    assert log.append(rec(), floor_seq=50)["seq"] == 51


def test_a_rolled_back_line_never_reuses_its_seq(tmp_path: Path) -> None:
    log = make(tmp_path)
    log.append(rec(), floor_seq=0)
    orphan = log.append(rec(), floor_seq=1)  # its transaction "rolled back": the counter stays at 1
    assert orphan["seq"] == 2
    # a stored counter that is behind the orphan line must not hand its seq out again
    nxt = LogFile(log.directory, log.max_bytes, log.keep).append(rec(), floor_seq=1)
    assert nxt["seq"] == 3
    assert [r["seq"] for r in lines(log)] == [1, 2, 3]


def test_seq_survives_a_log_that_is_gone_after_rotation(tmp_path: Path) -> None:
    log = make(tmp_path, max_bytes=1)
    log.append(rec())
    log.append(rec())
    (log.directory / "log.jsonl").unlink()  # crash between rotation and the next write
    assert log.append(rec())["seq"] == 2  # one past the newest record that is left (in .1)


@pytest.mark.parametrize("name", ["v", "seq", "ts"])
def test_callers_cannot_set_assigned_fields(tmp_path: Path, name: str) -> None:
    with pytest.raises(InvalidRecord):
        make(tmp_path).append({**rec(), name: 1})


BIG = 16 * 1024


@pytest.mark.parametrize(
    "bad",
    [
        rec(event="nope"),
        rec(extra_field=1),
        {k: v for k, v in rec().items() if k != "actor"},
        rec(actor="root"),
        rec(actor_source="x"),
        rec(actor_source=["system"]),
        rec(level="loud"),
        rec(level=["info"]),
        rec(decision_ids=["a b"]),
        rec(decision_ids=["x"] * 17),
        rec(event_id="short"),
        rec(key="ABC-1\x1b[31m"),
        rec(event="prune", counts={"evil\u202etext": 1}),
        rec(event="prune", counts={"a\x1b[31m": 1}),
        rec(event="prune", counts={"a": float("nan")}),
        rec(event="prune", counts={"a": object()}),
        rec(event="prune", counts={"a": {"b": 1}}),
        rec(event="prune", counts={"k" * BIG: 1}),
        claim(holder=object()),
        claim(holder={"a": {"b": {"c": {"d": {"e": {"f": {"g": 1}}}}}}}),
        claim(holder="x" * 20000),
        claim(holder="evil\u202etext"),
    ],
)
def test_bad_records_are_refused_and_nothing_is_written(
    tmp_path: Path, bad: dict[str, Any]
) -> None:
    log = make(tmp_path)
    with pytest.raises(InvalidRecord):
        log.append(bad)
    path = log.directory / "log.jsonl"
    assert not path.exists() or path.read_bytes() == b""


def test_a_record_just_under_the_size_limit_is_written_and_just_over_is_refused(
    tmp_path: Path,
) -> None:
    log = make(tmp_path)
    fixed = len(
        json.dumps({"v": 1, "seq": 1, **rec("prune", counts={"": 1})}, separators=(",", ":"))
    )
    room = logs.MAX_RECORD_BYTES - 1  # newline included in the limit
    # the ts is 20 chars; pad the counts key until the line is exactly MAX_RECORD_BYTES
    probe = {**rec("prune"), "counts": {"k": 1}}
    one = len(
        json.dumps({"v": 1, "seq": 1, "ts": "2026-01-02T03:04:05Z", **probe}, separators=(",", ":"))
    )
    pad = room - one
    assert fixed > 0 and pad > 0
    ok = log.append({**rec("prune"), "counts": {"k" * (1 + pad): 1}}, now=T0)
    assert len((log.directory / "log.jsonl").read_bytes()) == logs.MAX_RECORD_BYTES
    assert ok["seq"] == 1
    with pytest.raises(InvalidRecord):
        log.append({**rec("prune"), "counts": {"k" * (2 + pad): 1}}, now=T0)
    assert [r["seq"] for r in lines(log)] == [1]


def full_record(**extra: Any) -> dict[str, Any]:
    return {"v": 1, "seq": 1, "ts": "2026-01-02T03:04:05Z", **rec(), **extra}


@pytest.mark.parametrize(
    "change",
    [
        {"v": 2},
        {"v": True},
        {"v": "1"},
        {"v": 1.0},
        {"ts": "2026-01-02T03:04:05"},
        {"ts": "2026-01-02T03:04:05+00:00"},
        {"ts": "2026-13-45T25:61:61Z"},
        {"ts": "2026-02-30T00:00:00Z"},
        {"seq": True},
        {"seq": 0},
        {"seq": 2**53},
        {"seq": 1.0},
        {"decision_ids": ["a"] * 17},
        {"event": "prune", "counts": {1: 1}},
    ],
)
def test_check_record_refuses_each_frame_violation(change: dict[str, Any]) -> None:
    base = full_record()
    if change.get("event") == "prune":
        base = {k: v for k, v in base.items() if k not in ("key", "site", "requested_keys")}
    with pytest.raises(InvalidRecord):
        logs.check_record({**base, **change})


def test_check_record_accepts_16_decision_ids_and_the_largest_seq() -> None:
    logs.check_record(full_record(decision_ids=["a"] * 16, seq=2**53 - 1))


def test_unicode_and_injection_shaped_strings_are_stored_inert(tmp_path: Path) -> None:
    log = make(tmp_path)
    log.append(rec("prune", counts={'"},{"seq":999,"event":"x': 1}))
    log.append(rec("prune", counts={"héllo 世界": 1}))
    got = lines(log)
    assert [r["seq"] for r in got] == [1, 2]
    assert got[0]["counts"] == {'"},{"seq":999,"event":"x': 1}
    assert (log.directory / "log.jsonl").read_bytes().isascii()


def test_a_partial_last_line_is_tolerated_and_not_glued_to(tmp_path: Path) -> None:
    log = make(tmp_path)
    log.append(rec())
    with open(log.directory / "log.jsonl", "ab") as f:
        f.write(b'{"v":1,"seq":2,"ts":"2026')
    assert [r["seq"] for r in lines(log)] == [1]
    out = log.append(rec())
    assert out["seq"] == 2
    assert [r["seq"] for r in lines(log)] == [1, 2]


# --- rotation --------------------------------------------------------------------------------


def test_rotation_by_size_loses_no_record(tmp_path: Path) -> None:
    log = make(tmp_path, max_bytes=600, keep=50)
    for _ in range(40):
        log.append(rec())
    names = sorted(p.name for p in log.directory.iterdir())
    assert "log.jsonl.1" in names and "log.jsonl.2" in names
    assert [r["seq"] for r in lines(log)] == list(range(1, 41))
    for p in log.directory.glob("log.jsonl*"):
        assert p.stat().st_size <= 600
        assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_keep_bounds_the_number_of_rotated_files(tmp_path: Path) -> None:
    log = make(tmp_path, max_bytes=300, keep=2)
    for _ in range(30):
        log.append(rec())
    rotated = sorted(p.name for p in log.directory.glob("log.jsonl.*"))
    assert rotated == ["log.jsonl.1", "log.jsonl.2"]
    seqs = [r["seq"] for r in lines(log)]
    assert seqs == sorted(seqs) and seqs[-1] == 30 and seqs[0] > 1


def test_keep_zero_drops_the_old_file(tmp_path: Path) -> None:
    log = make(tmp_path, max_bytes=300, keep=0)
    for i in range(10):
        log.append(rec(), floor_seq=i)
    assert not list(log.directory.glob("log.jsonl.*"))
    assert lines(log)[-1]["seq"] == 10


def test_a_record_larger_than_max_bytes_is_still_written(tmp_path: Path) -> None:
    log = make(tmp_path, max_bytes=10)
    log.append(rec())
    log.append(rec())
    assert [r["seq"] for r in lines(log)] == [1, 2]


def test_rotation_with_gaps_in_numbering(tmp_path: Path) -> None:
    log = make(tmp_path, max_bytes=300, keep=3)
    log.append(rec())
    d = log.directory
    (d / "log.jsonl.2").write_bytes(b"")
    os.chmod(d / "log.jsonl.2", 0o600)
    for _ in range(6):
        log.append(rec())
    assert sorted(p.name for p in d.glob("log.jsonl.*")) == [
        "log.jsonl.1",
        "log.jsonl.2",
        "log.jsonl.3",
    ]


@pytest.mark.parametrize(
    ("keep", "want"),
    [(201, 200), (200, 200), (199, 199), (3, 3), (0, 0), (-1, 0), (2147483647, 200)],
)
def test_effective_keep_is_clamped(tmp_path: Path, keep: int, want: int) -> None:
    assert make(tmp_path, keep=keep)._keep == want


# --- concurrency -----------------------------------------------------------------------------

WRITER = """
import sys
from pathlib import Path
from ticket_queue.logs import LogFile
d, n, mb = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
log = LogFile(d, mb, 1000)
for i in range(n):
    log.append({"event": "unpin", "actor": "auto:ticket-queue", "actor_source": "system",
                "decision_ids": [], "key": "ABC-1", "site": "main", "requested_keys": []})
"""


def test_concurrent_processes_write_in_seq_order(tmp_path: Path) -> None:
    log = make(tmp_path, max_bytes=2000)
    log.directory.mkdir(parents=True)
    os.chmod(log.directory, 0o700)
    env = clean_env(tmp_path)
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", WRITER, str(log.directory), "40", "2000"],
            env=env,
            stdin=subprocess.DEVNULL,
        )
        for _ in range(5)
    ]
    try:
        codes = [p.wait(timeout=240) for p in procs]
    except subprocess.TimeoutExpired:
        for p in procs:  # only the processes this test started
            p.kill()
        raise
    assert codes == [0] * 5
    # file order == seq order across every file, no gap, no duplicate, nothing lost
    assert [r["seq"] for r in lines(log)] == list(range(1, 201))
    assert list(log.directory.glob("log.jsonl.*"))  # rotation really happened under contention
    for p in [log.directory / "log.jsonl", *log.directory.glob("log.jsonl.*")]:
        seqs = [json.loads(x)["seq"] for x in p.read_text().splitlines()]
        assert seqs == sorted(seqs)


# --- hostile files ---------------------------------------------------------------------------


def write_raw(log: LogFile, data: bytes, name: str = "log.jsonl") -> None:
    log.directory.mkdir(parents=True, exist_ok=True)
    os.chmod(log.directory, 0o700)
    p = log.directory / name
    p.write_bytes(data)
    os.chmod(p, 0o600)


def test_export_skips_corrupt_and_hostile_lines(tmp_path: Path) -> None:
    log = make(tmp_path)
    good = json.dumps(
        {"v": 1, "seq": 7, "ts": "2026-01-01T00:00:00Z", **rec()}, separators=(",", ":")
    ).encode()
    hostile = [
        b"",
        b"not json",
        b"[]",
        b"null",
        b'{"seq":1}',
        b"\x00\x00\x00",
        b"\xff\xfe\x80",
        b'{"seq": NaN}',
        b'{"seq":1,"seq":2}',
        b"{" * 100000,
        b"x" * 100000,
        good.replace(b"unpin", b"unpin\\u001b"),
        good.replace(b'"seq":7', b'"seq":-1'),
        good.replace(b'"seq":7', b'"seq":1e999'),
        good.replace(b'"seq":7', b'"seq":true'),
        good.replace(b'"actor":"auto:ticket-queue"', b'"actor":"root"'),
        good[:-3],
        b'{"v":1,"seq":8,"ts":"2026-01-01T00:00:00Z","event":"unpin","actor":"auto:t","actor_source":"system","decision_ids":[],"key":"ABC-1","site":"main","requested_keys":[],"holder":"a\x1b[2Jb"}',
    ]
    unterminated = good.replace(b'"seq":7', b'"seq":9')  # a whole record, no trailing newline
    write_raw(log, b"\n".join([*hostile, good, b'{"partial', b""]) + unterminated)
    got = lines(log)
    assert [r["seq"] for r in got] == [7]  # the unterminated true last line is not exported
    for line in logs.export_lines(log):
        validate_against("log.json", json.loads(line))
    assert log.append(rec())["seq"] == 10  # but its seq is taken: the append completes that line


def test_export_reads_rotated_files_oldest_first(tmp_path: Path) -> None:
    log = make(tmp_path)

    def line(seq: int) -> bytes:
        return (
            json.dumps({"v": 1, "seq": seq, "ts": "2026-01-01T00:00:00Z", **rec()}).encode() + b"\n"
        )

    write_raw(log, line(5))
    write_raw(log, line(3), "log.jsonl.1")
    write_raw(log, line(1), "log.jsonl.3")
    write_raw(log, line(2), "log.jsonl.2")
    assert [r["seq"] for r in lines(log)] == [1, 2, 3, 5]
    assert log.append(rec())["seq"] == 6


def test_missing_log_is_empty_and_creates_nothing(tmp_path: Path) -> None:
    log = make(tmp_path)
    assert lines(log) == []
    assert not log.directory.exists()


def test_symlinked_log_is_refused(tmp_path: Path) -> None:
    log = make(tmp_path)
    log.directory.mkdir(parents=True)
    os.chmod(log.directory, 0o700)
    target = tmp_path / "elsewhere"
    target.write_text("x")
    os.chmod(target, 0o600)  # a perfectly private target: only the link is wrong
    (log.directory / "log.jsonl").symlink_to(target)
    with pytest.raises(TqError) as e:
        log.append(rec())
    assert e.value.reason == "unsafe_path"
    with pytest.raises(TqError):
        lines(log)
    assert target.read_text() == "x"


def test_fifo_log_is_refused_without_blocking(tmp_path: Path) -> None:
    log = make(tmp_path)
    log.directory.mkdir(parents=True)
    os.chmod(log.directory, 0o700)
    os.mkfifo(log.directory / "log.jsonl", 0o600)
    with pytest.raises(TqError):
        log.append(rec())
    with pytest.raises(TqError):
        lines(log)


def test_symlinked_lock_and_directory_are_refused(tmp_path: Path) -> None:
    log = make(tmp_path)
    log.directory.mkdir(parents=True)
    os.chmod(log.directory, 0o700)
    (log.directory / "log.lock").symlink_to(tmp_path / "x")
    with pytest.raises(TqError):
        log.append(rec())
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = LogFile(tmp_path / "linkdir", 1000, 1)
    (tmp_path / "linkdir").symlink_to(real)
    with pytest.raises(TqError):
        link.append(rec())


def test_loose_modes_are_refused(tmp_path: Path) -> None:
    log = make(tmp_path)
    write_raw(log, b"")
    os.chmod(log.directory / "log.jsonl", 0o644)
    with pytest.raises(TqError):
        log.append(rec())
    os.chmod(log.directory / "log.jsonl", 0o600)
    os.chmod(log.directory, 0o755)
    with pytest.raises(TqError):
        log.append(rec())
    with pytest.raises(TqError):
        lines(log)


def test_hard_linked_log_is_refused(tmp_path: Path) -> None:
    log = make(tmp_path)
    write_raw(log, b"")
    os.link(log.directory / "log.jsonl", tmp_path / "alias")
    with pytest.raises(TqError):
        log.append(rec())


# --- parse_since / sizes / schema ------------------------------------------------------------

NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("2026-05-01T00:00:00Z", datetime(2026, 5, 1, tzinfo=UTC)),
        ("2026-05-01t00:00:00z", datetime(2026, 5, 1, tzinfo=UTC)),
        ("2026-05-01T02:00:00+02:00", datetime(2026, 5, 1, tzinfo=UTC)),
        ("2026-05-01T00:00:00.123456789Z", datetime(2026, 5, 1, 0, 0, 0, 123456, tzinfo=UTC)),
        ("2026-05-01", datetime(2026, 5, 1, tzinfo=UTC)),
        ("30m", datetime(2026, 6, 1, 11, 30, tzinfo=UTC)),
        ("2h", datetime(2026, 6, 1, 10, tzinfo=UTC)),
        ("1d", datetime(2026, 5, 31, 12, tzinfo=UTC)),
        ("2w", datetime(2026, 5, 18, 12, tzinfo=UTC)),
    ],
)
def test_parse_since_accepts(raw: str, want: datetime) -> None:
    assert logs.parse_since(raw, NOW) == want


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "yesterday",
        "5",
        "5s",
        "5ms",
        "-1h",
        "1000000h",
        "2026-13-01",
        "2026-02-30",
        "2026-05-01T00:00:00",
        "2026-05-01 00:00:00Z",
        "0001-01-01T00:00:00+23:59",
        "9999-12-31T23:59:59-23:59",
        "99999999d",
        "\x1b[31m",
        "1h\n",
        "２０２６-01-01",
    ],
)
def test_parse_since_refuses(raw: str) -> None:
    with pytest.raises(TqError) as e:
        logs.parse_since(raw, NOW)
    assert e.value.exit_code == 2


@pytest.mark.parametrize(
    ("raw", "n"), [("10MiB", 10 * 1024**2), ("1B", 1), ("3KiB", 3072), ("2GiB", 2 * 1024**3)]
)
def test_parse_size(raw: str, n: int) -> None:
    assert logs.parse_size(raw) == n


def test_parse_size_refuses_garbage() -> None:
    with pytest.raises(ValueError):
        logs.parse_size("10 MiB")


def test_event_table_matches_the_schema() -> None:
    schema = json.loads((SCHEMAS / "log.json").read_text())
    common = {*logs.COMMON_REQUIRED, *logs.COMMON_OPTIONAL}
    table: dict[str, tuple[set[str], set[str]]] = {}
    for branch in schema["oneOf"]:
        props = branch["properties"]
        req = set(branch["required"]) - set(logs.COMMON_REQUIRED)
        opt = set(props) - common - req
        table[props["event"]["const"]] = (req - {"event"}, opt)
        assert set(logs.COMMON_REQUIRED) <= set(branch["required"])
    assert {k: (set(r), set(o)) for k, (r, o) in logs.EVENT_FIELDS.items()} == table


def test_every_event_the_schema_names_can_be_written(tmp_path: Path) -> None:
    # minimal valid bodies for each event, written and validated against schemas/log.json
    bodies: dict[str, dict[str, Any]] = {
        "refresh": {"board": "b", "status": "ok", "counts": {"a": 1}, "duration_ms": 1},
        "claim": {
            "key": "ABC-1",
            "site": "main",
            "requested_keys": [],
            "renewed": False,
            "expires_at": "2026-01-01T00:00:00Z",
        },
        "release": {
            "key": "ABC-1",
            "site": "main",
            "requested_keys": [],
            "failed": False,
            "reason": "released",
        },
        "auto_skip": {"key": "ABC-1", "site": "main", "requested_keys": [], "failures": 3},
        "pin": {"key": "ABC-1", "site": "main", "requested_keys": [], "pin_position": 1},
        "unpin": {"key": "ABC-1", "site": "main", "requested_keys": []},
        "move": {"key": "ABC-1", "site": "main", "requested_keys": [], "to": 1},
        "skip": {"key": "ABC-1", "site": "main", "requested_keys": [], "source": "human"},
        "unskip": {"key": "ABC-1", "site": "main", "requested_keys": []},
        "pin_dropped": {"key": "ABC-1", "site": "main", "requested_keys": [], "reason": "done"},
        "rerank": {"board": "b", "outcome": "ok"},
        "rerank_skipped": {"board": "b", "reason": "min_interval"},
        "prune": {"counts": {"a": 1}},
        "hook_failed": {
            "hook": "post-release",
            "event_id": "evt-00000001",
            "attempts": 1,
            "final": True,
        },
    }
    assert set(bodies) == set(logs.EVENT_FIELDS)
    log = make(tmp_path)
    for event, body in bodies.items():
        try:
            log.append(rec(event=event, **body))
        except InvalidRecord as e:  # pragma: no cover
            raise AssertionError(event) from e
    for line in logs.export_lines(log):
        validate_against("log.json", json.loads(line))


# --- export through the CLI ------------------------------------------------------------------


def seed(home: Path, n: int = 3) -> LogFile:
    log = LogFile(home / "state" / "ticket-queue", 10 * 1024 * 1024, 3)
    for i in range(n):
        log.append(rec(), now=datetime(2026, 1, 1 + i, tzinfo=UTC))
    return log


def test_cli_export_prints_json_lines_even_with_json(tmp_path: Path) -> None:
    seed(tmp_path)
    for extra in ([], ["--json"]):
        proc = run_cli(["export", *extra], tmp_path)
        assert proc.returncode == 0, proc.stderr
        got = [json.loads(x) for x in proc.stdout.splitlines()]
        assert [r["seq"] for r in got] == [1, 2, 3]
        for r in got:
            validate_against("log.json", r)


def test_cli_export_filters(tmp_path: Path) -> None:
    seed(tmp_path, 5)

    def seqs(*args: str) -> list[int]:
        proc = run_cli(["export", *args], tmp_path)
        assert proc.returncode == 0, proc.stderr
        return [json.loads(x)["seq"] for x in proc.stdout.splitlines()]

    assert seqs("--after-seq", "3") == [4, 5]
    assert seqs("--after-seq", "0") == [1, 2, 3, 4, 5]
    assert seqs("--since", "2026-01-03T00:00:00Z") == [3, 4, 5]
    assert seqs("--since", "2026-01-03") == [3, 4, 5]
    assert seqs("--since", "2026-01-03T00:00:01Z") == [4, 5]
    assert seqs("--since", "2026-01-02", "--after-seq", "3") == [4, 5]
    assert seqs("--since", "1h") == []
    assert seqs("--since", "2999-01-01") == []


def test_cli_export_with_no_log_prints_nothing(tmp_path: Path) -> None:
    before = sorted(p.name for p in tmp_path.rglob("*"))
    proc = run_cli(["export"], tmp_path)
    assert (proc.returncode, proc.stdout) == (0, "")
    assert sorted(p.name for p in tmp_path.rglob("*")) == before
    assert not (tmp_path / "state" / "ticket-queue").exists()


@pytest.mark.parametrize(
    "args", [["--since", "soon"], ["--since", ""], ["--after-seq", "x"], ["--after-seq", "-1"]]
)
def test_cli_export_bad_arguments_exit_2(tmp_path: Path, args: list[str]) -> None:
    seed(tmp_path)
    proc = run_cli(["export", *args, "--json"], tmp_path)
    assert proc.returncode == 2
    err = json.loads(proc.stdout)["error"]
    assert err["code"] == "invalid_argument"
    assert proc.stderr.startswith("ticket-queue: error: ")
    assert err["message"] in proc.stderr
    assert "reason" not in err or err["reason"] != "unsafe_path"


def test_cli_export_refuses_a_symlinked_log(tmp_path: Path) -> None:
    log = seed(tmp_path)
    real = log.directory / "log.jsonl"
    real.rename(tmp_path / "moved")  # still 0600: only the link is wrong
    real.symlink_to(tmp_path / "moved")
    proc = run_cli(["export", "--json"], tmp_path)
    assert proc.returncode == 2
    assert json.loads(proc.stdout)["error"]["reason"] == "unsafe_path"


def test_cli_export_quiet_still_prints_the_records(tmp_path: Path) -> None:
    seed(tmp_path)  # the lines are the product, not a report: --quiet does not hide them
    proc = run_cli(["export", "--quiet"], tmp_path)
    assert proc.returncode == 0
    assert [json.loads(x)["seq"] for x in proc.stdout.splitlines()] == [1, 2, 3]


def test_cli_export_does_not_echo_raw_hostile_bytes(tmp_path: Path) -> None:
    log = seed(tmp_path, 1)
    path = log.directory / "log.jsonl"
    with open(path, "ab") as f:
        f.write(b'{"seq":2,"junk":"\x1b[2J"}\n\x1b]0;pwn\x07\n')
    proc = run_cli(["export"], tmp_path)
    assert b"\x1b" not in proc.stdout.encode()
    assert proc.stdout.count("\n") == 1


def _long_key(length: int) -> str:
    return "A" * (length - 2) + "-1"


@pytest.mark.parametrize("length", [64, 65, 128])
def test_check_record_accepts_keys_up_to_the_runtime_max(length: int) -> None:
    key = _long_key(length)
    logs.check_record(full_record(key=key, requested_keys=[key]))


@pytest.mark.parametrize("length", [129, 130])
def test_check_record_refuses_keys_over_the_runtime_max(length: int) -> None:
    key = _long_key(length)
    with pytest.raises(InvalidRecord):
        logs.check_record(full_record(key=key))
    with pytest.raises(InvalidRecord):
        logs.check_record(full_record(requested_keys=[key]))
