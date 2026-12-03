"""The leftovers of crashed re-ranks (issue #32): run directories by lock file, sessions."""

from __future__ import annotations

import fcntl
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from ticket_queue import statedir
from ticket_queue.config import validate_config
from ticket_queue.rerank import sweep

from .fakes import FakeBins
from .prunehelpers import CONFIG, config_file, prune, removed

RUN_A = "a" * 32
RUN_B = "b" * 32
RUN_C = "c" * 32
ENABLED = CONFIG + "rerank:\n  enabled: true\n"


def tmp_dir() -> Path:
    path = statedir.state_directory() / "tmp"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def leftover(run: str, *, files: int = 2) -> Path:
    """A crashed run: its lock file (nobody holds it) and its directory with files."""
    tmp = tmp_dir()
    (tmp / f"{run}.lock").write_text("")
    directory = tmp / run
    directory.mkdir(mode=0o700)
    for n in range(files):
        (directory / f"input{n}.md").write_text("secret ticket text")
    (directory / "sub").mkdir()
    (directory / "sub" / "deep.txt").write_text("x")
    return directory


@contextmanager
def live_run(run: str) -> Iterator[Path]:
    """A run that holds its lock for its whole life (its own open file description)."""
    directory = leftover(run)
    fd = os.open(tmp_dir() / f"{run}.lock", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        yield directory
    finally:
        os.close(fd)


def test_a_killed_runs_directory_and_lock_are_gone_after_prune(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    prune(capsys, cfg)  # creates the state directory
    directory = leftover(RUN_A)
    body = prune(capsys, cfg)
    assert body["removed"]["tmp_dirs"] == 1
    assert not directory.exists() and not (tmp_dir() / f"{RUN_A}.lock").exists()


def test_a_live_run_is_never_touched(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = config_file(tmp_path)
    prune(capsys, cfg)
    with live_run(RUN_A) as live:
        dead = leftover(RUN_B)
        assert removed(prune(capsys, cfg)) == {"tmp_dirs": 1}
        assert live.is_dir() and (live / "input0.md").exists()
        assert not dead.exists()
    assert removed(prune(capsys, cfg)) == {"tmp_dirs": 1}  # the run ended: now it is a leftover


def test_a_run_between_its_lock_and_its_directory_is_skipped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    prune(capsys, cfg)
    fd = os.open(tmp_dir() / f"{RUN_A}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert removed(prune(capsys, cfg)) == {}
        assert (tmp_dir() / f"{RUN_A}.lock").exists()  # its lock is still there for it
    finally:
        os.close(fd)
    prune(capsys, cfg)
    assert not (tmp_dir() / f"{RUN_A}.lock").exists()  # no directory ever came: the lock goes


def test_a_directory_without_a_lock_and_foreign_names_stay(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    prune(capsys, cfg)
    tmp = tmp_dir()
    (tmp / RUN_A).mkdir()
    (tmp / "notes.lock").write_text("")
    (tmp / ("A" * 32)).mkdir()
    (tmp / f"{'A' * 32}.lock").write_text("")
    assert removed(prune(capsys, cfg)) == {}
    assert (tmp / RUN_A).is_dir() and (tmp / "notes.lock").exists()
    assert (tmp / f"{'A' * 32}.lock").exists()


def test_symlinks_are_never_followed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = config_file(tmp_path)
    prune(capsys, cfg)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("mine")
    tmp = tmp_dir()
    # the run name is a link to a directory elsewhere: only the link goes
    (tmp / f"{RUN_A}.lock").write_text("")
    (tmp / RUN_A).symlink_to(outside)
    # a link inside a run directory
    directory = leftover(RUN_B, files=1)
    (directory / "link").symlink_to(outside)
    # the lock itself is a link: it is not ours
    (tmp / f"{RUN_C}.lock").symlink_to(outside / "keep.txt")
    prune(capsys, cfg)
    assert (outside / "keep.txt").read_text() == "mine"
    assert not (tmp / RUN_A).exists() and not directory.exists()
    assert (tmp / f"{RUN_C}.lock").is_symlink()


def test_a_symlinked_tmp_directory_is_not_followed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    prune(capsys, cfg)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / f"{RUN_A}.lock").write_text("")
    (elsewhere / RUN_A).mkdir()
    (statedir.state_directory() / "tmp").symlink_to(elsewhere)
    assert removed(prune(capsys, cfg)) == {}
    assert (elsewhere / RUN_A).is_dir()


def test_dry_run_counts_and_deletes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    prune(capsys, cfg)
    directory = leftover(RUN_A)
    assert prune(capsys, cfg, "--dry-run")["removed"]["tmp_dirs"] == 1
    assert directory.is_dir() and (tmp_dir() / f"{RUN_A}.lock").exists()


def test_an_undeletable_leftover_is_a_note_not_a_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from .cmdhelpers import run

    cfg = config_file(tmp_path)
    prune(capsys, cfg)
    stuck = leftover(RUN_A)
    leftover(RUN_B)
    stuck.chmod(0o500)  # its files cannot be unlinked
    try:
        code, out, err = run(capsys, cfg, "prune", "--json")
        if os.geteuid() != 0:
            assert code == 0 and "re-rank run" in err
            assert not (tmp_dir() / RUN_B).exists()  # the others still went
    finally:
        stuck.chmod(0o700)


# --- sessions --------------------------------------------------------------------------------


def session(
    sid: str, labels: list[str], *, live: bool = False, state: str = "exited"
) -> dict[str, object]:
    return {"csession_id": sid, "labels": labels, "live": live, "state": state}


def canned(fakebin: FakeBins, sessions: list[dict[str, object]]) -> None:
    ok = {"unchecked": True, "stdout": {}}
    fakebin.scenario(
        "claude-session",
        responses=[
            {"match": ["list"], "unchecked": True, "stdout": {"sessions": sessions}},
            {"match": ["stop"], **ok},
            {"match": ["forget"], **ok},
        ],
    )


def calls(fakebin: FakeBins) -> list[list[str]]:
    return [a[:2] for a in fakebin.argvs("claude-session") if a[0] in ("stop", "forget")]


def labels(run: str | None, until: int | None, *, extra: list[str] | None = None) -> list[str]:
    out = ["kind=rank", "owner=ticket-queue", *(extra or [])]
    if run is not None:
        out.append(f"rerank={run}")
    if until is not None:
        out.append(f"rerank_until={until}")
    return out


def test_expired_sessions_are_stopped_if_live_and_forgotten(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = config_file(tmp_path, ENABLED)
    past, future = int(time.time()) - 60, int(time.time()) + 600
    canned(
        fakebin,
        [
            session("s-live-past", labels(RUN_A, past), live=True, state="working"),
            session("s-done-past", labels(RUN_B, past)),
            session("s-future", labels(RUN_C, future), live=True),
            session("s-nolabel", labels(None, past)),
            session("s-nountil", labels(RUN_A, None)),
            session("s-badrun", labels("XYZ", past)),
            session("s-badunt", [*labels(RUN_A, None), "rerank_until=12ab"]),
            session("s-twice", labels(RUN_A, past, extra=[f"rerank={RUN_B}"])),
        ],
    )
    body = prune(capsys, cfg)
    assert body["removed"]["sessions"] == 2
    assert calls(fakebin) == [
        ["stop", "s-live-past"],
        ["forget", "s-live-past"],
        ["forget", "s-done-past"],
    ]
    stop = next(a for a in fakebin.argvs("claude-session") if a[0] == "stop")
    assert stop[stop.index("--grace") + 1] == "2s"


def test_a_session_whose_lock_is_held_is_kept(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = config_file(tmp_path, ENABLED)
    prune(capsys, cfg)
    past = int(time.time()) - 60
    canned(fakebin, [session("s-held", labels(RUN_A, past), live=True)])
    with live_run(RUN_A):
        assert prune(capsys, cfg)["removed"]["sessions"] == 0
    assert calls(fakebin) == []


def test_dry_run_stops_and_forgets_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = config_file(tmp_path, ENABLED)
    canned(fakebin, [session("s-1", labels(RUN_A, int(time.time()) - 60), live=True)])
    assert prune(capsys, cfg, "--dry-run")["removed"]["sessions"] == 1
    assert calls(fakebin) == []


def test_a_disabled_rerank_calls_no_claude_session(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    canned(fakebin, [session("s-1", labels(RUN_A, 1))])
    assert prune(capsys, config_file(tmp_path))["removed"]["sessions"] == 0
    assert fakebin.argvs("claude-session") == []


def test_the_sweep_helpers_directly(tmp_path: Path) -> None:
    directory, notes = sweep.sweep_tmp(tmp_path)
    assert (directory, notes) == (0, [])  # no tmp directory: nothing to do
    assert validate_config({"ticketctl": {"default_site": "main"}}).rerank.enabled is False


def test_prune_counts_stale_scratch_directories_with_the_run_directories(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_file(tmp_path)
    root = Path(os.environ["TMPDIR"])
    old = root / "tq-probe-dead0000"
    old.mkdir(mode=0o700)
    os.utime(old, (946684800, 946684800))  # the year 2000
    young = root / "tq-rerank-live0000"
    young.mkdir(mode=0o700)
    assert prune(capsys, cfg, "--dry-run")["removed"]["tmp_dirs"] == 1
    assert old.exists()
    assert prune(capsys, cfg)["removed"]["tmp_dirs"] == 1
    assert not old.exists() and young.exists()
    assert prune(capsys, cfg)["removed"]["tmp_dirs"] == 0
