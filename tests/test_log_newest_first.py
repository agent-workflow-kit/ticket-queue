"""``LogFile.records_newest_first`` and the detail pane's bounded history scan (#89)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.test_logs import T0
from ticket_queue import logs
from ticket_queue.logs import LogFile, OutOfOrder
from ticket_queue.tui import detail

SMALL = 4096  # bytes per file: rotation after a few dozen records


def pin(key: str, n: int = 1, site: str = "main") -> dict[str, Any]:
    return {
        "event": "pin", "actor": "human:t", "actor_source": "flag", "decision_ids": [],
        "key": key, "site": site, "requested_keys": [], "labels": [], "tty": False,
        "pin_position": n + 1, "expires_at": None,
    }  # fmt: skip


def make(tmp_path: Path, keep: int = 100) -> LogFile:
    return LogFile(directory=tmp_path / "log", max_bytes=SMALL, keep=keep)


def newest_first(log: LogFile, **kw: Any) -> list[dict[str, Any]]:
    it = log.records_newest_first(**kw)
    try:
        return list(it)
    finally:
        it.close()  # type: ignore[attr-defined]


def test_it_is_the_forward_read_reversed_across_rotated_files(tmp_path: Path) -> None:
    log = make(tmp_path)
    for i in range(150):
        log.append(pin(f"AB-{i % 7}", i), now=T0)
    assert len(list(log.directory.glob("log.jsonl.*"))) >= 2  # rotated
    forward = list(log.records())
    assert [r["seq"] for r in newest_first(log)] == [r["seq"] for r in reversed(forward)]


def test_containing_parses_only_the_lines_that_hold_the_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = make(tmp_path)
    for i in range(120):
        log.append(pin(f"AB-{i % 10}", i), now=T0)
    parsed = [0]
    inner = logs._parse_line

    def counting(line: bytes) -> dict[str, Any] | None:
        parsed[0] += 1
        return inner(line)

    monkeypatch.setattr(logs, "_parse_line", counting)
    got = newest_first(log, containing=b'"AB-3"')
    assert len(got) == 12 and all(r["key"] == "AB-3" for r in got)
    assert parsed[0] == 12  # no other line was parsed


def test_a_partial_last_line_and_overlong_lines_are_skipped_like_the_forward_read(
    tmp_path: Path,
) -> None:
    log = make(tmp_path)
    for i in range(5):
        log.append(pin("AB-1", i), now=T0)
    path = log.directory / "log.jsonl"
    with open(path, "ab") as f:
        f.write(b"x" * (logs.MAX_RECORD_BYTES + 100) + b"\n")  # an oversized line
        f.write(b'{"v":1,"seq":99999,"half a record')  # a crash's partial line, no newline
    got = newest_first(log)
    assert [r["seq"] for r in got] == [r["seq"] for r in reversed(list(log.records()))]
    assert len(got) == 5


def test_a_window_boundary_inside_a_line_loses_nothing(tmp_path: Path) -> None:
    big = LogFile(directory=tmp_path / "log", max_bytes=10 * 1024 * 1024, keep=1)
    for i in range(700):  # more than one 64 KiB window
        big.append(pin("AB-1", i), now=T0)
    assert os.path.getsize(big.directory / "log.jsonl") > 2 * logs._CHUNK
    assert [r["seq"] for r in newest_first(big)] == [
        r["seq"] for r in reversed(list(big.records()))
    ]


def test_an_out_of_order_seq_is_reported(tmp_path: Path) -> None:
    log = make(tmp_path)
    for i in range(4):
        log.append(pin("AB-1", i), now=T0)
    path = log.directory / "log.jsonl"
    lines = path.read_text().splitlines()
    record = json.loads(lines[1])
    record["seq"] = 10_000  # larger than every later record
    lines[1] = json.dumps(record, separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(OutOfOrder):
        newest_first(log)


def test_a_missing_log_is_empty(tmp_path: Path) -> None:
    assert newest_first(make(tmp_path)) == []


# -- the detail pane ---------------------------------------------------------------------------


class Cfg:
    class log:  # noqa: N801
        max_bytes = "4096B"
        keep = 100


def history_cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Cfg:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return Cfg()


def fill(cfg: Cfg, n: int) -> LogFile:
    log = LogFile.from_config(cfg)
    for i in range(n):
        log.append(pin(f"AB-{i % 5}", i), now=T0)
    return log


def forward_lines(cfg: Cfg, key: str, site: str = "main") -> list[str]:
    kept = [
        r
        for r in LogFile.from_config(cfg).records()
        if r.get("event") in detail.HISTORY_EVENTS and r.get("site") == site and r.get("key") == key
    ][-detail.HISTORY_MAX :]
    return [detail.history_line(r) for r in kept] or ["(nothing recorded)"]


def test_history_equals_the_whole_log_scan_for_every_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = history_cfg(tmp_path, monkeypatch)
    fill(cfg, 400)  # 80 records per key: more than the 30 shown, over several files
    for key in ("AB-0", "AB-3", "AB-4", "AB-9", "AB-"):
        assert detail.history(cfg, "main", key) == forward_lines(cfg, key)
    assert detail.history(cfg, "other", "AB-0") == ["(nothing recorded)"]
    assert len(detail.history(cfg, "main", "AB-0")) == detail.HISTORY_MAX


def test_history_stops_after_thirty_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = history_cfg(tmp_path, monkeypatch)
    fill(cfg, 400)
    parsed = [0]
    inner = logs._parse_line

    def counting(line: bytes) -> dict[str, Any] | None:
        parsed[0] += 1
        return inner(line)

    monkeypatch.setattr(logs, "_parse_line", counting)
    assert len(detail.history(cfg, "main", "AB-0")) == detail.HISTORY_MAX
    assert parsed[0] == detail.HISTORY_MAX  # a log of 400 lines, 30 of them parsed


def test_history_falls_back_to_the_whole_scan_when_seq_order_is_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = history_cfg(tmp_path, monkeypatch)
    log = fill(cfg, 60)
    path = log.directory / "log.jsonl"
    lines = path.read_text().splitlines()
    record = json.loads(lines[-3])
    record["seq"] = 10_000_000  # every later record would be dropped by the forward read
    lines[-3] = json.dumps(record, separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n")
    assert detail.history(cfg, "main", "AB-0") == forward_lines(cfg, "AB-0")


def test_history_without_a_match_stops_within_a_few_chunk_reads_when_asked_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = history_cfg(tmp_path, monkeypatch)
    fill(cfg, 300)
    monkeypatch.setattr(logs, "_CHUNK", 256)
    reads = [0]
    inner = os.pread

    def counting(fd: int, length: int, offset: int) -> bytes:
        reads[0] += 1
        return inner(fd, length, offset)

    monkeypatch.setattr(logs.os, "pread", counting)
    assert detail.history(cfg, "main", "ZZ-99", should_stop=lambda: True) == []
    assert reads[0] <= 3
    reads[0] = 0
    assert detail.history(cfg, "main", "ZZ-99") == ["(nothing recorded)"]
    assert reads[0] > 20  # the same scan without the request does read the whole log


def test_history_excludes_a_record_that_only_mentions_the_key_in_another_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = history_cfg(tmp_path, monkeypatch)
    log = LogFile.from_config(cfg)
    log.append(pin("AB-1", 1), now=T0)
    other = pin("AB-2", 2)
    other["requested_keys"] = ["AB-1"]  # compact JSON holds "AB-1", but the record is AB-2's
    log.append(other, now=T0)
    assert detail.history(cfg, "main", "AB-1") == forward_lines(cfg, "AB-1")
    assert len(detail.history(cfg, "main", "AB-1")) == 1


def test_two_records_with_the_same_seq_read_as_the_whole_log_scan_reads_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = history_cfg(tmp_path, monkeypatch)
    log = LogFile.from_config(cfg)
    for i in range(3):
        log.append(pin("AB-1", i), now=T0)
    path = log.directory / "log.jsonl"
    lines = path.read_text().splitlines()
    last = json.loads(lines[-1])
    last["seq"] = json.loads(lines[-2])["seq"]  # the same seq twice: forward drops the second
    lines[-1] = json.dumps(last, separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(OutOfOrder):
        newest_first(log, containing=b'"AB-1"')
    assert len(forward_lines(cfg, "AB-1")) == 2
    assert detail.history(cfg, "main", "AB-1") == forward_lines(cfg, "AB-1")
