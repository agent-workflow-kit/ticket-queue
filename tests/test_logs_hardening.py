"""log.jsonl hardening: schema-exact validation, seq recovery, rotation gaps, modes, locking,
streaming export and the mutation-survivor tests (docs/interface.md, Audit and log)."""

from __future__ import annotations

import errno
import fcntl
import inspect
import json
import os
import re
import stat
import subprocess
import sys
from argparse import Namespace
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ticket_queue import cli, logs
from ticket_queue.exitcodes import TqError
from ticket_queue.logs import InvalidRecord, LogFile

from .helpers import SCHEMAS, clean_env, run_cli, validate_against
from .test_cli_skeleton import run_main
from .test_logs import T0, claim, lines, make, rec, seed

TS = "2026-01-01T00:00:00Z"


def line(seq: int, **extra: Any) -> bytes:
    body = {"v": 1, "seq": seq, "ts": TS, **rec(), **extra}
    return json.dumps(body, separators=(",", ":")).encode() + b"\n"


def private(log: LogFile) -> None:
    log.directory.mkdir(parents=True, exist_ok=True)
    os.chmod(log.directory, 0o700)


def put(log: LogFile, name: str, data: bytes, mode: int = 0o600) -> Path:
    private(log)
    path = log.directory / name
    path.write_bytes(data)
    os.chmod(path, mode)
    return path


# --- R1: impossible dates --------------------------------------------------------------------

IMPOSSIBLE = (
    b'{"v":1,"seq":5,"ts":"2026-13-45T25:61:61Z",'
    + line(5)[len(b'{"v":1,"seq":5,"ts":"2026-01-01T00:00:00Z",') :]
)


def test_check_record_refuses_an_impossible_ts() -> None:
    with pytest.raises(InvalidRecord):
        logs.check_record(json.loads(IMPOSSIBLE))


@pytest.mark.parametrize("since", [None, datetime(2020, 1, 1, tzinfo=UTC)])
def test_reader_skips_an_impossible_ts_with_and_without_since(
    tmp_path: Path, since: datetime | None
) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", line(1) + IMPOSSIBLE + line(6))
    assert [r["seq"] for r in log.records(since=since)] == [1, 6]


# --- R2/R3: schema-exact validation ----------------------------------------------------------

SAMPLE: dict[str, Any] = {
    "key": "ABC-1",
    "site": "main",
    "labels": ["a=b"],
    "requested_keys": ["ABC-2"],
    "tty": True,
    "board": "b",
    "holder": "h",
    "renewed": False,
    "expires_at": TS,
    "failed": False,
    "forced": False,
    "consecutive_failures": 0,
    "failures": 1,
    "pin_position": 1,
    "to": 1,
    "from": 2,
    "source": "human",
    "until": TS,
    "reason_bytes": 0,
    "status": "ok",
    "mode": "full",
    "counts": {"a": 1},
    "duration_ms": 1,
    "error_code": "internal",
    "outcome": "ok",
    "run_id": "0" * 32,
    "cost_usd": 0.5,
    "sandbox_active": True,
    "candidates_dropped": 0,
    "dry_run": True,
    "hook": "post-claim",
    "attempts": 1,
    "final": True,
    "exit": 0,
    "timed_out": False,
    "event_id": "evt-00000001",
}
REASON = {
    "release": "released",
    "pin_dropped": "done",
    "rerank": "timeout",
    "rerank_skipped": "backoff",
}
COMMON_SAMPLE: dict[str, Any] = {
    "v": 1,
    "seq": 1,
    "ts": TS,
    "actor": "human:me",
    "actor_source": "flag",
    "decision_ids": ["d-1"],
    "level": "info",
    "event_id": "evt-00000001",
}
POOL: list[Any] = [
    None,
    True,
    False,
    0,
    1,
    -1,
    1.5,
    "",
    "x",
    "bogus",
    "A" * 300,
    "ABC-1",
    TS,
    "2026-01-01",
    [],
    ["a=b"],
    ["ABC-1", "ABC-1"],
    ["ABC-1"] * 21,
    [f"ABC-{i}" for i in range(21)],
    {},
    {"a": "b"},
    {"a": -1},
    {"a": 1},
    "0" * 32,
    "released",
    "ok",
]


def full_body(event: str) -> dict[str, Any]:
    required, optional = logs.EVENT_FIELDS[event]
    body = {"event": event, **COMMON_SAMPLE}
    for name in (*required, *optional):
        body[name] = REASON[event] if name == "reason" else SAMPLE[name]
    return body


def schema_ok(body: dict[str, Any]) -> bool:
    try:
        validate_against("log.json", body)
    except Exception:
        return False
    return True


def code_ok(body: dict[str, Any]) -> bool:
    try:
        logs.check_record(json.loads(json.dumps(body)))
    except InvalidRecord:
        return False
    return True


@pytest.mark.parametrize("event", sorted(logs.EVENT_FIELDS))
def test_check_record_agrees_with_the_schema_on_one_field_mutations(event: str) -> None:
    base = full_body(event)
    assert schema_ok(base) and code_ok(base)
    disagreements: list[str] = []

    def compare(body: dict[str, Any], what: str) -> None:
        if schema_ok(body) != code_ok(body):
            disagreements.append(f"{what}: schema={schema_ok(body)}")

    for name in base:
        if name == "event":
            continue
        for bad in POOL:
            if bad == base[name] and type(bad) is type(base[name]):
                continue
            compare({**base, name: bad}, f"{event}.{name}={bad!r:.40}")
        compare({k: v for k, v in base.items() if k != name}, f"{event} without {name}")
    compare({**base, "surprise": 1}, f"{event} with an extra field")
    assert disagreements == []


@pytest.mark.parametrize(
    "body",
    [
        {"key": {"a": 1}},
        {"site": 123},
        {"labels": "x"},
        {"requested_keys": 7},
        {"key": "K" * 16000},
        {"renewed": "y"},
    ],
)
def test_schema_invalid_lines_are_refused_by_append_and_skipped_by_export(
    tmp_path: Path, body: dict[str, Any]
) -> None:
    log = make(tmp_path)
    with pytest.raises(InvalidRecord):
        log.append({**claim(), **body})
    bad = {"v": 1, "seq": 1, "ts": TS, **(claim() | body)}
    put(log, "log.jsonl", json.dumps(bad).encode() + b"\n" + line(2))
    assert [r["seq"] for r in log.records()] == [2]


@pytest.mark.parametrize(
    ("event", "body"),
    [
        ("refresh", {"board": "b", "status": "ok", "counts": "bogus", "duration_ms": 1}),
        (
            "release",
            {
                **{k: SAMPLE[k] for k in ("key", "site", "requested_keys", "failed")},
                "reason": "nope",
            },
        ),
        (
            "pin",
            {
                **{k: SAMPLE[k] for k in ("key", "site")},
                "requested_keys": [],
                "pin_position": [1, 1, 1, 1, 1],
            },
        ),
        ("rerank", {"board": [1, 1, 1, 1, 1], "outcome": "ok"}),
    ],
)
def test_more_schema_invalid_bodies_are_refused(
    tmp_path: Path, event: str, body: dict[str, Any]
) -> None:
    with pytest.raises(InvalidRecord):
        make(tmp_path).append(rec(event, **body))


def test_cli_export_skips_schema_invalid_lines(tmp_path: Path) -> None:
    log = seed(tmp_path, 1)
    bad = {"v": 1, "seq": 2, "ts": TS, **claim() | {"site": 123, "renewed": "y"}}
    with open(log.directory / "log.jsonl", "ab") as f:
        f.write(json.dumps(bad).encode() + b"\n")
    proc = run_cli(["export"], tmp_path)
    assert [json.loads(x)["seq"] for x in proc.stdout.splitlines()] == [1]


def resolved_branches() -> dict[str, dict[str, Any]]:
    schema = json.loads((SCHEMAS / "log.json").read_text())
    defs = json.loads((SCHEMAS / "defs.json").read_text())["$defs"]

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith(("defs.json#/$defs/", "#/$defs/")):
                return resolve(defs[ref.rsplit("/", 1)[1]])
            return {k: resolve(v) for k, v in node.items()}
        if isinstance(node, list):
            return [resolve(v) for v in node]
        return node

    return {b["properties"]["event"]["const"]: resolve(b) for b in schema["oneOf"]}


def test_common_parts_of_the_table_match_the_schema() -> None:
    branches = resolved_branches()
    assert set(branches) == set(logs.EVENT_FIELDS)
    for event, branch in branches.items():
        props = branch["properties"]
        assert branch["additionalProperties"] is False, event
        assert set(logs.COMMON_OPTIONAL) <= set(props), event  # in every branch
        assert props["v"] == {"const": logs.SCHEMA_VERSION}
        assert props["seq"]["type"] == "integer" and props["seq"]["minimum"] == 1
        assert set(props["actor_source"]["enum"]) == logs._SOURCES
        assert set(props["level"]["enum"]) == logs._LEVELS
        assert props["ts"]["pattern"] == f"^{logs._TS.pattern}$"
        assert props["actor"]["pattern"] == f"^{logs._ACTOR.pattern}$"
        assert props["event_id"]["pattern"] == f"^{logs._EVENT_ID.pattern}$"
        ids = props["decision_ids"]
        assert ids["maxItems"] == 16
        assert ids["items"]["pattern"] == f"^{logs._DECISION_ID.pattern}$"
        assert set(logs._BODY[event]) <= set(props)
        assert set(props) - {"event"} <= set(logs._BODY[event]) | set(logs._COMMON_CHECKS)
        body_fields = set(logs.EVENT_FIELDS[event][0]) | set(logs.EVENT_FIELDS[event][1])
        assert body_fields <= set(logs._BODY[event]) | set(logs._COMMON_CHECKS)


# --- R4/R5: seq recovery ---------------------------------------------------------------------


def test_an_unterminated_complete_last_record_keeps_its_seq(tmp_path: Path) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", line(1) + line(2).rstrip(b"\n"))
    assert [r["seq"] for r in log.records()] == [1]  # the reader never yields an unterminated tail
    assert log.append(rec())["seq"] == 3
    assert [r["seq"] for r in log.records()] == [1, 2, 3]


def test_the_seq_scan_extends_backward_past_a_junk_tail(tmp_path: Path) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", line(29) + line(30) + b"\x00" * 70000)
    put(log, "log.jsonl.1", line(5))
    assert log.append(rec())["seq"] == 31


def test_a_valid_seq_just_inside_and_just_outside_the_first_chunk(tmp_path: Path) -> None:
    junk = b"x" * 100 + b"\n"
    for fill in range(logs.CHUNK_BYTES - 400, logs.CHUNK_BYTES + 400, 97):
        log = make(tmp_path / str(fill))
        tail = (junk * (fill // len(junk) + 1))[:fill]
        put(log, "log.jsonl", line(41) + b"\n" + tail.rstrip(b"x") + b"\n")
        assert log.append(rec())["seq"] == 42, fill


def test_a_chunk_that_starts_inside_a_record_with_a_fake_seq_in_its_text(tmp_path: Path) -> None:
    log = make(tmp_path)
    fake = b'{"v":1,"seq":99999,"ts":"' + TS.encode() + b'"}'
    hostile = line(7, key="ABC-1").rstrip(b"\n") + b" " + fake + b"\n"  # invalid as a whole
    filler = (b"y" * 99 + b"\n") * 700
    put(log, "log.jsonl", line(6) + hostile + filler)
    assert log.append(rec())["seq"] == 7


def test_a_trailing_partial_record_after_a_valid_one(tmp_path: Path) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", line(7) + b'{"v":1,"seq":50')
    assert log.append(rec())["seq"] == 8


def test_an_oversized_line_is_not_a_record_even_when_a_valid_one_is_embedded(
    tmp_path: Path,
) -> None:
    log = make(tmp_path)
    huge = b'{"v":1,"seq":900,' + b"z" * (logs.MAX_RECORD_BYTES + 10) + b"\n"
    put(log, "log.jsonl", line(3) + huge)
    assert log.append(rec())["seq"] == 4


# --- R6: rotation with gaps / T2 / T4 --------------------------------------------------------


def names(log: LogFile) -> list[str]:
    return sorted(p.name for p in log.directory.glob("log.jsonl*"))


def test_rotation_shifts_only_the_contiguous_run(tmp_path: Path) -> None:
    log = make(tmp_path, max_bytes=1, keep=3)
    put(log, "log.jsonl", line(10))
    put(log, "log.jsonl.1", line(9))
    put(log, "log.jsonl.3", line(5))  # .2 is missing
    log.append(rec())
    assert names(log) == ["log.jsonl", "log.jsonl.1", "log.jsonl.2", "log.jsonl.3"]
    assert (log.directory / "log.jsonl.3").read_bytes() == line(5)  # never unlinked or replaced
    assert (log.directory / "log.jsonl.2").read_bytes() == line(9)
    assert (log.directory / "log.jsonl.1").read_bytes() == line(10)


def test_rotation_unlinks_the_oldest_only_when_the_run_reaches_keep(tmp_path: Path) -> None:
    log = make(tmp_path, max_bytes=1, keep=3)
    put(log, "log.jsonl", line(10))
    for i in (1, 2, 3):
        put(log, f"log.jsonl.{i}", line(10 - i))
    log.append(rec())
    assert (log.directory / "log.jsonl.3").read_bytes() == line(8)  # the old .3 (seq 7) is gone
    assert (log.directory / "log.jsonl.1").read_bytes() == line(10)


def test_rotation_removes_files_above_keep_and_keep_zero_unlinks_the_log(tmp_path: Path) -> None:
    log = make(tmp_path, max_bytes=1, keep=2)
    put(log, "log.jsonl", line(10))
    put(log, "log.jsonl.1", line(9))
    put(log, "log.jsonl.5", line(1))
    log.append(rec())
    assert names(log) == ["log.jsonl", "log.jsonl.1", "log.jsonl.2"]
    zero = make(tmp_path / "zero", max_bytes=1, keep=0)
    zero.append(rec(), floor_seq=0)
    zero.append(rec())
    assert [p.name for p in zero.directory.glob("log.jsonl*")] == ["log.jsonl"]
    assert zero.append(rec())["seq"] == 3  # the seq survives the unlinked file (via floor_seq)
    assert zero.append(rec(), floor_seq=3)["seq"] == 4


def test_keep_zero_stays_under_max_bytes_and_drops_the_first_record(tmp_path: Path) -> None:
    log = make(tmp_path, max_bytes=300, keep=0)
    for i in range(10):
        log.append(rec(), floor_seq=i)
    assert (log.directory / "log.jsonl").stat().st_size <= 300
    assert 1 not in [r["seq"] for r in lines(log)]


def test_keep_one_keeps_exactly_one_rotated_file(tmp_path: Path) -> None:
    log = make(tmp_path, max_bytes=300, keep=1)
    for _ in range(30):
        log.append(rec())
    assert [n for n in names(log) if n != "log.lock"] == ["log.jsonl", "log.jsonl.1"]


def test_the_size_boundary_is_exact(tmp_path: Path) -> None:
    probe = make(tmp_path / "probe")
    probe.append(rec(), now=T0)
    one = (probe.directory / "log.jsonl").stat().st_size
    log = make(tmp_path / "real", max_bytes=2 * one, keep=2)
    for _ in range(2):
        log.append(rec(), now=T0)
    assert not (log.directory / "log.jsonl.1").exists()  # exactly max_bytes: no rotation
    log.append(rec(), now=T0)
    assert (log.directory / "log.jsonl.1").exists()


def test_a_first_record_over_max_bytes_does_not_rotate_an_empty_file(tmp_path: Path) -> None:
    log = make(tmp_path, max_bytes=5)
    log.append(rec())
    assert names(log) == ["log.jsonl"]


def test_a_tail_file_empty_log_takes_the_newest_rotated_seq(tmp_path: Path) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", b"")
    put(log, "log.jsonl.1", line(5))
    put(log, "log.jsonl.2", line(9))
    assert log.append(rec())["seq"] == 6  # .1 is newer than .2
    other = make(tmp_path / "o")
    put(other, "log.jsonl", b"")
    put(other, "log.jsonl.1", b"garbage\n")
    put(other, "log.jsonl.2", line(9))
    assert other.append(rec())["seq"] == 10


def test_only_exact_numbered_names_are_rotated_files(tmp_path: Path) -> None:
    log = make(tmp_path, max_bytes=1, keep=3)
    put(log, "log.jsonl", line(2))
    for junk in ("log.jsonl.0", "log.jsonl.01", "log.jsonl.1.bak", "log.jsonl.x", "log.jsonl.201"):
        put(log, junk, line(50))
    before = {n: (log.directory / n).read_bytes() for n in names(log)}
    assert [r["seq"] for r in log.records()] == [2]
    assert log.append(rec())["seq"] == 3
    for junk in ("log.jsonl.0", "log.jsonl.01", "log.jsonl.1.bak", "log.jsonl.x"):
        assert (log.directory / junk).read_bytes() == before[junk]
    assert (log.directory / "log.jsonl.201").read_bytes() == before["log.jsonl.201"]  # not ours


def test_two_hundred_rotated_files_are_read_and_the_201st_is_not(tmp_path: Path) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", line(1000))
    for i in range(1, 202):
        put(log, f"log.jsonl.{i}", line(1000 - i))
    got = [r["seq"] for r in log.records()]
    assert got[0] == 800 and got[-1] == 1000 and len(got) == 201
    assert 799 not in got


# --- R7/R8/R9/R16: lock param, rotated tail files, errors, seq end, modes ---------------------


def test_append_has_no_lock_parameter() -> None:
    assert "lock" not in inspect.signature(LogFile.append).parameters


def test_an_unsafe_rotated_file_does_not_block_appends_when_the_log_is_empty(
    tmp_path: Path,
) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", b"")
    put(log, "log.jsonl.1", line(5), mode=0o644)
    put(log, "log.jsonl.2", line(4))
    assert log.append(rec())["seq"] == 5  # .1 is skipped like the reader skips it


def test_emfile_is_not_reported_as_an_unsafe_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", line(1))
    put(log, "log.jsonl.1", line(0))
    real = os.open

    def fake(path: Any, flags: int, *a: Any, **kw: Any) -> int:
        if path == "log.jsonl.1":
            raise OSError(errno.EMFILE, "Too many open files")
        return real(path, flags, *a, **kw)

    monkeypatch.setattr(os, "open", fake)
    with pytest.raises(TqError) as e:
        list(log.records())
    assert e.value.reason != "unsafe_path"
    put(log, "log.jsonl", b"")
    with pytest.raises(TqError) as e2:
        log.append(rec())
    assert e2.value.reason != "unsafe_path"


def test_seq_exhaustion_is_a_clear_error(tmp_path: Path) -> None:
    log = make(tmp_path)
    assert log.append(rec(), floor_seq=logs.MAX_SEQ - 1)["seq"] == logs.MAX_SEQ
    with pytest.raises(TqError) as e:
        log.append(rec(), floor_seq=logs.MAX_SEQ)
    assert e.value.code == "internal" and "sequence" in e.value.message
    for bad in (logs.MAX_SEQ + 1, -1):
        with pytest.raises(ValueError):
            log.append(rec(), floor_seq=bad)


def test_seq_bounds_on_read_and_a_hostile_maximal_tail(tmp_path: Path) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", line(0) + line(2**53) + line(5))
    assert [r["seq"] for r in log.records()] == [5]
    put(log, "log.jsonl", line(5) + line(logs.MAX_SEQ))
    assert [r["seq"] for r in log.records()] == [5, logs.MAX_SEQ]
    with pytest.raises(TqError):
        log.append(rec())


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o606, 0o700, 0o400, 0o644, 0o2600, 0o4600])
def test_files_must_be_exactly_0600(tmp_path: Path, mode: int) -> None:
    for name in ("log.jsonl", "log.lock"):
        other = make(tmp_path / name)
        put(other, "log.jsonl", b"")
        put(other, "log.lock", b"")
        os.chmod(other.directory / name, mode)
        with pytest.raises(TqError) as e:
            other.append(rec())
        assert e.value.reason == "unsafe_path"
    rot = make(tmp_path / "rot")
    put(rot, "log.jsonl", line(2))
    put(rot, "log.jsonl.1", line(1), mode=mode)
    assert [r["seq"] for r in rot.records()] == [2]  # a rotated file is skipped, not read


@pytest.mark.parametrize("mode", [0o750, 0o705, 0o770, 0o755, 0o500, 0o600, 0o2700])
def test_the_directory_must_be_exactly_0700(tmp_path: Path, mode: int) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", b"")
    os.chmod(log.directory, mode)
    try:
        with pytest.raises(TqError) as e:
            log.append(rec())
        assert e.value.reason == "unsafe_path"
        with pytest.raises(TqError):
            list(log.records())
    finally:
        os.chmod(log.directory, 0o700)


def test_a_restrictive_umask_does_not_lock_us_out_of_our_own_files(tmp_path: Path) -> None:
    log = make(tmp_path)
    log.directory.parent.mkdir()
    old = os.umask(0o277)
    try:
        log.append(rec())
        log.append(rec())
    finally:
        os.umask(old)
    assert stat.S_IMODE((log.directory / "log.jsonl").stat().st_mode) == 0o600
    assert stat.S_IMODE((log.directory / "log.lock").stat().st_mode) == 0o600
    assert stat.S_IMODE(log.directory.stat().st_mode) == 0o700


def fake_owner(monkeypatch: pytest.MonkeyPatch, *, directories: bool) -> None:
    real = os.fstat

    def fake(fd: int) -> os.stat_result:
        st = real(fd)
        if stat.S_ISDIR(st.st_mode) != directories:
            return st
        return os.stat_result(
            (st.st_mode, st.st_ino, st.st_dev, st.st_nlink, os.getuid() + 1, *st[5:])
        )

    monkeypatch.setattr(os, "fstat", fake)


@pytest.mark.parametrize("name", ["log.jsonl", "log.lock"])
def test_a_file_owned_by_someone_else_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", b"")
    put(log, "log.lock", b"")
    dir_fd = os.open(log.directory, os.O_RDONLY | os.O_DIRECTORY)
    fake_owner(monkeypatch, directories=False)
    try:
        with pytest.raises(TqError) as e:
            logs._open_file(dir_fd, name, os.O_RDONLY)
    finally:
        os.close(dir_fd)
    assert e.value.reason == "unsafe_path" and "owned" in e.value.message


def test_directory_owner_is_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", b"")
    fake_owner(monkeypatch, directories=True)
    with pytest.raises(TqError) as e:
        log.append(rec())
    assert "directory is owned" in e.value.message


def test_a_symlink_to_a_private_file_is_refused_and_the_target_untouched(tmp_path: Path) -> None:
    log = make(tmp_path)
    private(log)
    target = tmp_path / "t"
    target.write_bytes(b"x")
    os.chmod(target, 0o600)
    (log.directory / "log.jsonl").symlink_to(target)
    with pytest.raises(TqError):
        log.append(rec())
    assert target.read_bytes() == b"x"
    (log.directory / "log.jsonl").unlink()
    (log.directory / "log.jsonl").symlink_to(tmp_path / "missing")
    with pytest.raises(TqError):
        log.append(rec())
    assert not (tmp_path / "missing").exists()


def test_a_swapped_inode_refuses_the_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", b"")
    real = os.stat

    def fake(path: Any, *a: Any, **kw: Any) -> os.stat_result:
        st = real(path, *a, **kw)
        if path == "log.jsonl":
            return os.stat_result((st.st_mode, st.st_ino + 1, *st[2:]))
        return st

    monkeypatch.setattr(os, "stat", fake)
    with pytest.raises(TqError) as e:
        log.append(rec())
    assert "changed while" in e.value.message


# --- R15/T5: locking -------------------------------------------------------------------------


def hold(log: LogFile, op: int) -> int:
    private(log)
    fd = os.open(log.directory / "log.lock", os.O_RDWR | os.O_CREAT, 0o600)
    os.chmod(log.directory / "log.lock", 0o600)
    fcntl.flock(fd, op)
    return fd


def test_a_writer_and_a_reader_report_contention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logs, "LOCK_WAIT_S", 0.05)
    log = make(tmp_path)
    fd = hold(log, fcntl.LOCK_EX)
    try:
        for call in (lambda: log.append(rec()), lambda: list(log.records())):
            with pytest.raises(TqError) as e:
                call()
            assert (e.value.code, e.value.reason, e.value.exit_code) == (
                "unavailable",
                "contended",
                12,
            )
    finally:
        os.close(fd)
    assert log.append(rec())["seq"] == 1


def test_shared_holders_do_not_block_readers_but_block_the_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logs, "LOCK_WAIT_S", 0.05)
    log = make(tmp_path)
    log.append(rec())
    fd = hold(log, fcntl.LOCK_SH)
    try:
        assert [r["seq"] for r in log.records()] == [1]  # two readers at once
        with pytest.raises(TqError) as e:
            log.append(rec())
        assert e.value.reason == "contended"
    finally:
        os.close(fd)


def test_a_reader_without_a_lock_file_creates_nothing(tmp_path: Path) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", line(1))
    assert [r["seq"] for r in log.records()] == [1]
    assert not (log.directory / "log.lock").exists()


def test_a_missing_log_creates_no_file(tmp_path: Path) -> None:
    log = make(tmp_path)
    private(log)
    assert list(log.records()) == []
    assert list(log.directory.iterdir()) == []


def test_cli_export_reports_contention_with_exit_12(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = Path(os.environ["HOME"])
    log = LogFile(home / "state" / "ticket-queue", 10**6, 3)
    log.append(rec())
    monkeypatch.setattr(logs, "LOCK_WAIT_S", 0.05)
    fd = hold(log, fcntl.LOCK_EX)
    try:
        code, out, err = run_main(["export", "--json"], capsys)
    finally:
        os.close(fd)
    assert code == 12
    assert json.loads(out)["error"]["reason"] == "contended"
    assert err.startswith("ticket-queue: error: ")


# --- R13/R14: skipped rotated files, strictly increasing seq ---------------------------------


@pytest.mark.parametrize("kind", ["mode", "symlink", "fifo"])
def test_cli_export_warns_about_an_unsafe_rotated_file_and_exports_the_rest(
    tmp_path: Path, kind: str
) -> None:
    log = LogFile(tmp_path / "state" / "ticket-queue", 300, 5)
    for _ in range(12):
        log.append(rec())
    bad = log.directory / "log.jsonl.1"
    assert bad.exists()
    if kind == "mode":
        os.chmod(bad, 0o644)
    else:
        bad.rename(tmp_path / "moved")
        if kind == "symlink":
            os.chmod(tmp_path / "moved", 0o600)
            bad.symlink_to(tmp_path / "moved")
        else:
            os.mkfifo(bad, 0o600)
    proc = run_cli(["export"], tmp_path)
    assert proc.returncode == 0
    got = [json.loads(x)["seq"] for x in proc.stdout.splitlines()]
    assert got and got == sorted(got) and got[-1] == 12
    assert "log.jsonl.1" in proc.stderr
    assert proc.stderr.count("\n") == 1
    quiet = run_cli(["export", "--quiet"], tmp_path)
    assert quiet.returncode == 0 and quiet.stderr == "" and quiet.stdout == proc.stdout


def test_the_reader_names_skipped_files(tmp_path: Path) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", line(3))
    put(log, "log.jsonl.1", line(2), mode=0o644)
    put(log, "log.jsonl.2", line(1))
    skipped: list[str] = []
    assert [r["seq"] for r in log.records(skipped=skipped)] == [1, 3]
    assert skipped == ["log.jsonl.1"]


def test_export_emits_strictly_increasing_seq(tmp_path: Path) -> None:
    log = make(tmp_path)
    put(log, "log.jsonl", line(14) + line(15) + line(16) + line(2) + line(1) + line(16) + line(17))
    put(log, "log.jsonl.1", line(3) + line(10))
    assert [r["seq"] for r in log.records()] == [3, 10, 14, 15, 16, 17]


# --- T9: size, duplicates, NaN, non-ASCII -----------------------------------------------------


def exact_line(size: int) -> bytes:
    head = json.dumps(
        {"v": 1, "seq": 1, "ts": TS, **rec("prune", counts={"": 1})}, separators=(",", ":")
    )
    pad = size - 1 - len(head)
    text = json.dumps(
        {"v": 1, "seq": 1, "ts": TS, **rec("prune", counts={"k" * pad: 1})}, separators=(",", ":")
    )
    return text.encode() + b"\n"


def test_a_line_of_exactly_the_limit_is_read_and_one_byte_more_is_skipped(tmp_path: Path) -> None:
    log = make(tmp_path)
    at = exact_line(logs.MAX_RECORD_BYTES)
    assert len(at) == logs.MAX_RECORD_BYTES
    over = exact_line(logs.MAX_RECORD_BYTES + 1).replace(b'"seq":1', b'"seq":2')
    assert len(over) == logs.MAX_RECORD_BYTES + 1
    put(log, "log.jsonl", at + over)
    assert [r["seq"] for r in log.records()] == [1]
    assert log.append(rec())["seq"] == 2


def test_a_valid_record_with_a_duplicate_key_or_nan_is_skipped(tmp_path: Path) -> None:
    log = make(tmp_path)
    good = line(3)
    dup = good.replace(b'"seq":3', b'"seq":3,"site":"main"')
    nan = line(4, event="prune").replace(b'"counts"', b'"x"') if False else None
    prune = json.dumps({"v": 1, "seq": 4, "ts": TS, **rec("prune")}, separators=(",", ":")).encode()
    nan_line = prune.replace(b'{"tickets":1}', b'{"a":NaN}') + b"\n"
    assert b"NaN" in nan_line and nan is None
    put(log, "log.jsonl", dup + nan_line + good)
    assert [r["seq"] for r in log.records()] == [3]


def test_export_of_a_non_ascii_key_is_ascii(tmp_path: Path) -> None:
    log = seed(tmp_path, 1)
    log.append(rec("prune", counts={"héllo 世界": 1}))
    proc = run_cli(["export"], tmp_path)
    assert proc.stdout.isascii() and "\\u00e9" in proc.stdout
    assert json.loads(proc.stdout.splitlines()[1])["counts"] == {"héllo 世界": 1}


# --- T10/T12/R17/R18: arguments and helpers ---------------------------------------------------

NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("2026-05-01T00:00:00.1234567Z", datetime(2026, 5, 1, 0, 0, 0, 123456, tzinfo=UTC)),
        ("2026-05-01T00:00:00.5Z", datetime(2026, 5, 1, 0, 0, 0, 500000, tzinfo=UTC)),
        ("2026-05-01T00:00:00.1234567+01:00", datetime(2026, 4, 30, 23, 0, 0, 123456, tzinfo=UTC)),
        ("2026-05-01T00:00:00.999999999-01:30", datetime(2026, 5, 1, 1, 30, 0, 999999, tzinfo=UTC)),
    ],
)
def test_parse_since_fractions(raw: str, want: datetime) -> None:
    assert logs.parse_since(raw, NOW) == want


def test_refusing_a_raw_escape_never_echoes_it() -> None:
    with pytest.raises(TqError) as e:
        logs.parse_since("\x1b[31m", NOW)
    assert "\x1b" not in e.value.message and e.value.exit_code == 2


def test_long_and_overlong_durations_have_the_same_message() -> None:
    messages = []
    for raw in ("999999d", "99999999999d", "1000000h"):
        with pytest.raises(TqError) as e:
            logs.parse_since(raw, NOW)
        messages.append(re.sub(r"got '.*'", "", e.value.message))
    assert len(set(messages)) == 1 and "at most 100 years" in messages[0]


@pytest.mark.parametrize("raw", ["1234567890B", "1B\n", "", "10", "1TiB", "-1B"])
def test_parse_size_refuses(raw: str) -> None:
    with pytest.raises(ValueError):
        logs.parse_size(raw)


def test_parse_size_takes_nine_digits() -> None:
    assert logs.parse_size("123456789B") == 123456789


def test_default_directory(tmp_path: Path) -> None:
    assert logs.default_directory({"XDG_STATE_HOME": "relative/x", "HOME": "/h"}) == Path(
        "/h/.local/state/ticket-queue"
    )
    assert logs.default_directory({"XDG_STATE_HOME": "/abs", "HOME": "/h"}) == Path(
        "/abs/ticket-queue"
    )
    assert logs.default_directory({"HOME": "/h"}) == Path("/h/.local/state/ticket-queue")


def test_from_config_carries_the_settings_and_honours_directory(tmp_path: Path) -> None:
    cfg = SimpleNamespace(log=SimpleNamespace(max_bytes="3KiB", keep=7))
    log = LogFile.from_config(cfg, tmp_path / "d")
    assert (log.directory, log.max_bytes, log.keep) == (tmp_path / "d", 3072, 7)


def test_now_in_another_timezone_is_converted_to_utc(tmp_path: Path) -> None:
    from datetime import timezone

    log = make(tmp_path)
    out = log.append(rec(), now=datetime(2026, 1, 2, 5, 4, 5, tzinfo=timezone(timedelta(hours=2))))
    assert out["ts"] == "2026-01-02T03:04:05Z"


def test_a_short_write_is_finished(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = make(tmp_path)
    real = os.write
    calls: list[int] = []

    def short(fd: int, data: Any) -> int:
        calls.append(len(data))
        return real(fd, bytes(data)[:10])

    monkeypatch.setattr(os, "write", short)
    log.append(rec())
    monkeypatch.setattr(os, "write", real)
    assert len(calls) > 1
    assert [r["seq"] for r in log.records()] == [1]


def test_a_directory_made_by_a_rival_is_fine(tmp_path: Path) -> None:
    log = make(tmp_path)
    log.directory.mkdir(parents=True, mode=0o700)
    assert log.append(rec())["seq"] == 1


@pytest.mark.parametrize("raw", [str(2**53), str(10**30)])
def test_cli_after_seq_has_an_upper_bound(tmp_path: Path, raw: str) -> None:
    proc = run_cli(["export", "--after-seq", raw], tmp_path)
    assert proc.returncode == 2


def test_cli_after_seq_accepts_the_largest_seq(tmp_path: Path) -> None:
    seed(tmp_path)
    proc = run_cli(["export", "--after-seq", str(logs.MAX_SEQ)], tmp_path)
    assert (proc.returncode, proc.stdout) == (0, "")


# --- R10/R11/R12: streaming ------------------------------------------------------------------


def context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(logs, "default_directory", lambda env=None: tmp_path / "ticket-queue")
    return SimpleNamespace(
        args=Namespace(since=None, after_seq=None),
        cfg=SimpleNamespace(log=SimpleNamespace(max_bytes="10MiB", keep=3)),
    )


def test_the_export_handler_streams_instead_of_joining(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = context(tmp_path, monkeypatch)
    log = LogFile(tmp_path / "ticket-queue", 10**9, 3)
    for _ in range(50):
        log.append(rec())
    parsed: list[int] = []
    real = logs._parse_line

    def spy(raw: bytes) -> Any:
        parsed.append(1)
        return real(raw)

    monkeypatch.setattr(logs, "_parse_line", spy)
    out = cli._export(ctx)
    assert out.text == "" and out.data is None and out.stream is not None
    assert parsed == []  # opened, nothing read yet
    first = next(out.stream)
    assert json.loads(first)["seq"] == 1 and first.endswith("\n")
    assert len(parsed) == 1  # one record produced, not the whole log
    out.stream.close()  # type: ignore[attr-defined]


def test_the_export_handler_opens_before_the_first_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = context(tmp_path, monkeypatch)
    log = LogFile(tmp_path / "ticket-queue", 10**9, 3)
    log.append(rec())
    os.chmod(log.directory / "log.jsonl", 0o644)
    with pytest.raises(TqError):
        cli._export(ctx)  # the refusal is raised by the handler, before any output exists


def test_a_text_only_outcome_of_another_command_is_not_printed_under_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(cli.HANDLERS, "boards", lambda ctx: cli.Outcome(text="raw\n"))
    assert run_main(["boards", "--json"], capsys) == (0, "", "")
    assert run_main(["boards"], capsys) == (0, "raw\n", "")


def test_a_stream_prints_under_json_and_quiet(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(
        cli.HANDLERS, "boards", lambda ctx: cli.Outcome(stream=iter(["a\n", "b\n"]))
    )
    for extra in ([], ["--json"], ["--quiet"]):
        assert run_main(["boards", *extra], capsys) == (0, "a\nb\n", "")


def test_a_stream_is_closed_after_a_closed_stdout_and_after_an_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    closed: list[str] = []

    def gen(name: str, fail: bool) -> Iterator[str]:
        try:
            yield "a\n"
            if fail:
                raise OSError("disk")
            yield "b\n"
        finally:
            closed.append(name)

    monkeypatch.setitem(cli.HANDLERS, "boards", lambda ctx: cli.Outcome(stream=gen("ok", False)))
    run_main(["boards"], capsys)
    monkeypatch.setitem(cli.HANDLERS, "boards", lambda ctx: cli.Outcome(stream=gen("bad", True)))
    code, out, err = run_main(["boards"], capsys)
    assert closed == ["ok", "bad"]
    assert (code, out) == (1, "a\n") and "internal error" in err


def _export_peak_kib(home: Path, lines: int) -> int:
    state = home / "state" / "ticket-queue"
    state.mkdir(parents=True, mode=0o700)
    one = line(1)
    with open(state / "log.jsonl", "wb") as f:
        os.fchmod(f.fileno(), 0o600)
        for i in range(1, lines + 1):
            f.write(one.replace(b'"seq":1,', b'"seq":%d,' % i, 1))
    script = (
        "import resource, sys\n"
        "from ticket_queue.cli import main\n"
        "rc = main(['export'])\n"
        "sys.stderr.write(str(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss))\n"
        "sys.exit(rc)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=clean_env(home),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return int(proc.stderr.strip())


def test_export_memory_stays_flat_on_a_large_log(tmp_path: Path) -> None:
    # Compare against a one-line log so the interpreter and import baseline
    # (which grows as the package grows) does not count against the export.
    baseline = _export_peak_kib(tmp_path / "small", 1)
    peak = _export_peak_kib(tmp_path / "large", (32 * 1024 * 1024) // len(line(1)))
    assert peak - baseline < 40 * 1024  # KiB; a joined 32 MiB output would add ~70 MiB


def test_export_to_a_closed_pipe_exits_zero_quietly(tmp_path: Path) -> None:
    log = LogFile(tmp_path / "state" / "ticket-queue", 10**9, 3)
    for _ in range(30000):
        log.append(rec())
    proc = subprocess.Popen(
        [sys.executable, "-m", "ticket_queue", "export"],
        env=clean_env(tmp_path),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdout.readline()
        proc.stdout.close()
        assert proc.wait(timeout=60) == 0
        assert proc.stderr.read() == b""
    finally:
        proc.stderr.close()
        if proc.poll() is None:  # only the process this test started
            proc.kill()


def test_parse_since_leading_zeros_are_a_value_not_a_length() -> None:
    assert logs.parse_since("0000001d", NOW) == NOW - timedelta(days=1)
    with pytest.raises(TqError):
        logs.parse_since("1000000d", NOW)
    with pytest.raises(TqError):
        logs.parse_since("999999d", NOW)


def test_files_and_directory_are_born_private_without_the_fchmod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = make(tmp_path)
    log.directory.parent.mkdir()
    monkeypatch.setattr(os, "fchmod", lambda fd, mode: None)
    old = os.umask(0o277)
    try:
        log.append(rec())
    finally:
        os.umask(old)
    assert stat.S_IMODE((log.directory / "log.jsonl").stat().st_mode) == 0o600
    assert stat.S_IMODE((log.directory / "log.lock").stat().st_mode) == 0o600
    assert stat.S_IMODE(log.directory.stat().st_mode) == 0o700


def _current_umask() -> int:
    current = os.umask(0)
    os.umask(current)
    return current


def test_the_umask_is_restored_after_success(tmp_path: Path) -> None:
    log = make(tmp_path)
    log.directory.parent.mkdir()
    old = os.umask(0o027)
    try:
        log.append(rec())
        assert _current_umask() == 0o027
    finally:
        os.umask(old)


def test_the_umask_is_restored_after_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = make(tmp_path)
    log.directory.parent.mkdir()

    def boom(fd: int, mode: int) -> None:
        raise OSError(errno.EIO, "boom")

    monkeypatch.setattr(os, "fchmod", boom)
    old = os.umask(0o027)
    try:
        with pytest.raises((OSError, TqError)):
            log.append(rec())
        assert _current_umask() == 0o027
    finally:
        os.umask(old)
