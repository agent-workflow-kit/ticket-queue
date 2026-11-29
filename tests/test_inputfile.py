"""The input file reader: no links, regular files only, size caps, strict UTF-8."""

from __future__ import annotations

import io
import os
import signal
import stat
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from ticket_queue import inputfile
from ticket_queue.exitcodes import TqError


@pytest.fixture(autouse=True)
def _alarm() -> Iterator[None]:
    """A reader that blocks (a FIFO opened without O_NONBLOCK) fails the test, not the run."""
    signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(TimeoutError("reader blocked")))
    signal.alarm(10)
    yield
    signal.alarm(0)


def _fds() -> int:
    return len(os.listdir("/proc/self/fd"))


def _refused(path: object, cap: int = 100, reason: str | None = None) -> TqError:
    before = _fds()
    with pytest.raises(TqError) as info:
        inputfile.read_text_file(path, cap=cap, what="--query-file")  # type: ignore[arg-type]
    assert info.value.code == "invalid_argument" and info.value.exit_code == 2
    if reason is not None:
        assert info.value.reason == reason
    assert _fds() == before, "a descriptor leaked"
    return info.value


def test_reads_a_regular_file(tmp_path: Path) -> None:
    f = tmp_path / "q.txt"
    f.write_text("status = 'Open'\nnaïve 日本", encoding="utf-8")
    assert inputfile.read_text_file(str(f), cap=100, what="--query-file") == (
        "status = 'Open'\nnaïve 日本"
    )


def test_accepts_a_path_object_and_empty_file(tmp_path: Path) -> None:
    f = tmp_path / "empty"
    f.write_bytes(b"")
    assert inputfile.read_text_file(f, cap=10, what="--reason-file") == ""


def test_size_cap_is_inclusive(tmp_path: Path) -> None:
    f = tmp_path / "f"
    f.write_bytes(b"a" * 100)
    assert inputfile.read_text_file(f, cap=100, what="x") == "a" * 100
    f.write_bytes(b"a" * 101)
    err = _refused(f, cap=100)
    assert "100" in err.message


def test_cap_counts_bytes_not_characters(tmp_path: Path) -> None:
    f = tmp_path / "f"
    f.write_text("é" * 51, encoding="utf-8")  # 102 bytes
    _refused(f, cap=100)


def test_oversize_file_is_not_read_whole(tmp_path: Path) -> None:
    f = tmp_path / "sparse"
    with open(f, "wb") as fh:
        fh.truncate(10 * 1024**3)  # a sparse 10 GiB file: reading it would take forever
    _refused(f, cap=1024)


@pytest.mark.parametrize(
    "data",
    [
        b"\xff",
        b"abc\xff",
        b"\xc0\xaf",  # overlong slash
        b"\xed\xa0\x80",  # encoded surrogate
        b"\xf4\x90\x80\x80",  # above U+10FFFF
        b"\xe2\x82",  # truncated sequence
        b"\xef\xbf\xbe\xff",
    ],
)
def test_invalid_utf8_is_refused(tmp_path: Path, data: bytes) -> None:
    f = tmp_path / "f"
    f.write_bytes(b"SECRET" + data)
    err = _refused(f)
    assert "SECRET" not in err.message and "UTF-8" in err.message


def test_nul_and_controls_pass_through_for_the_caller_to_judge(tmp_path: Path) -> None:
    f = tmp_path / "f"
    f.write_bytes(b"a\x00b\x1b[2J")
    assert inputfile.read_text_file(f, cap=100, what="x") == "a\x00b\x1b[2J"


def test_bom_is_kept_not_stripped(tmp_path: Path) -> None:
    f = tmp_path / "f"
    f.write_bytes(b"\xef\xbb\xbfa")
    assert inputfile.read_text_file(f, cap=100, what="x") == "﻿a"


def test_symlink_is_refused_and_named(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_text("x")
    link = tmp_path / "link"
    link.symlink_to(target)
    err = _refused(link, reason="unsafe_path")
    assert "symbolic link" in err.message and "link" in err.message


def test_dangling_and_looping_symlinks_are_refused(tmp_path: Path) -> None:
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere")
    _refused(tmp_path / "dangling")
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    _refused(tmp_path / "loop")


def test_symlink_to_proc_is_refused(tmp_path: Path) -> None:
    link = tmp_path / "l"
    link.symlink_to("/proc/version")
    _refused(link)


def test_symlinked_parent_into_proc_is_refused(tmp_path: Path) -> None:
    # O_NOFOLLOW covers only the last component; the resolved descriptor path catches this.
    (tmp_path / "p").symlink_to("/proc")
    _refused(tmp_path / "p" / "version", reason="unsafe_path")


def test_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    err = _refused(fifo, reason="unsafe_path")
    assert "regular file" in err.message


def test_directory_is_refused(tmp_path: Path) -> None:
    _refused(tmp_path, reason="unsafe_path")


@pytest.mark.parametrize("path", ["/proc/version", "/proc/self/status", "/proc/self/environ"])
def test_proc_is_refused(path: str) -> None:
    if not os.path.exists(path):
        pytest.skip("no /proc")
    _refused(path, reason="unsafe_path")


@pytest.mark.parametrize("path", ["/dev/null", "/dev/zero", "/dev/urandom", "/dev/stdin"])
def test_devices_are_refused_and_never_read(path: str) -> None:
    if not os.path.exists(path):
        pytest.skip("no such device")
    _refused(path, cap=1 << 30, reason="unsafe_path")


def test_sys_is_refused() -> None:
    path = "/sys/kernel/uevent_seqnum"
    if not os.path.exists(path):
        pytest.skip("no /sys")
    _refused(path, reason="unsafe_path")


def test_regular_file_under_dev_is_refused() -> None:
    shm = Path("/dev/shm")
    if not shm.is_dir() or not os.access(shm, os.W_OK):
        pytest.skip("no writable /dev/shm")
    f = shm / f"tq-test-{os.getpid()}"
    f.write_text("x")
    try:
        _refused(f, reason="unsafe_path")
    finally:
        f.unlink()


@pytest.mark.parametrize(
    ("resolved", "refused"),
    [
        ("/proc", True),
        ("/proc/self/status", True),
        ("/sys/x", True),
        ("/dev/shm/x", True),
        ("/dev", True),
        ("/procfs/x", False),
        ("/home/u/proc/x", False),
        ("/tmp/dev/x", False),
        ("/devices", False),
        ("/", False),
    ],
)
def test_refused_prefixes(resolved: str, refused: bool) -> None:
    assert inputfile.is_refused_location(resolved) is refused


def test_missing_file(tmp_path: Path) -> None:
    err = _refused(tmp_path / "nope")
    assert "cannot be read" in err.message


def test_empty_path_nul_and_overlong_path() -> None:
    _refused("")
    _refused("a\x00b")
    _refused("a" * 5000)
    _refused("/" + "a/" * 3000 + "f")


def test_unreadable_file(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads anything")
    f = tmp_path / "f"
    f.write_text("x")
    f.chmod(0)
    _refused(f)


def test_error_never_echoes_content_but_sanitizes_the_path(tmp_path: Path) -> None:
    f = tmp_path / "bad\x1b[31mname"
    f.write_bytes(b"TOPSECRET\xff")
    err = _refused(f)
    assert "\x1b" not in err.message and "TOPSECRET" not in err.message
    assert "<U+001B>" in err.message


def test_open_flags_do_not_follow_or_block() -> None:
    flags = inputfile.OPEN_FLAGS
    for name in ("O_RDONLY", "O_NONBLOCK", "O_NOFOLLOW", "O_CLOEXEC"):
        assert flags & getattr(os, name) == getattr(os, name)


def test_descriptor_is_blocking_again_after_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = tmp_path / "f"
    f.write_text("hi")
    seen: list[bool] = []
    real = os.read

    def spy(fd: int, n: int) -> bytes:
        seen.append(os.get_blocking(fd))
        return real(fd, n)

    monkeypatch.setattr(os, "read", spy)
    assert inputfile.read_text_file(f, cap=10, what="x") == "hi"
    assert seen and all(seen)


def test_file_growing_while_read_is_still_capped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = tmp_path / "f"
    f.write_bytes(b"a" * 50)
    real = os.read
    calls = {"n": 0}

    def growing(fd: int, n: int) -> bytes:
        calls["n"] += 1
        return b"b" * n  # an endless regular file as far as the reader can tell

    monkeypatch.setattr(os, "read", growing)
    _refused(f, cap=50)
    monkeypatch.setattr(os, "read", real)
    assert calls["n"] < 100


def test_no_second_open_of_the_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = tmp_path / "f"
    f.write_text("x")
    opened: list[object] = []
    real = os.open

    def spy(path: object, *a: object, **k: object) -> int:
        opened.append(path)
        return real(path, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", spy)
    inputfile.read_text_file(f, cap=10, what="x")
    assert opened == [str(f)]


def test_mode_of_a_regular_file_does_not_matter(tmp_path: Path) -> None:
    f = tmp_path / "f"
    f.write_text("ok")
    f.chmod(stat.S_IRUSR)
    assert inputfile.read_text_file(f, cap=10, what="x") == "ok"


# --- stdin ----------------------------------------------------------------------------------------


class _Recording(io.RawIOBase):
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.asked: list[int] = []

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        self.asked.append(size)
        chunk, self.data = self.data[:size], self.data[size:]
        return chunk


def test_dash_reads_stdin() -> None:
    assert (
        inputfile.read_text_file("-", cap=10, what="x", stdin=io.BytesIO(b"hi \xc3\xa9")) == "hi é"
    )


def test_stdin_cap_reads_at_most_cap_plus_one() -> None:
    src = _Recording(b"a" * 10_000_000)
    with pytest.raises(TqError):
        inputfile.read_text_file("-", cap=100, what="--query-file", stdin=src)  # type: ignore[arg-type]
    assert sum(src.asked) <= 101 + 8192 and len(src.data) > 9_000_000


def test_stdin_exactly_cap_is_accepted() -> None:
    assert inputfile.read_text_file("-", cap=5, what="x", stdin=io.BytesIO(b"abcde")) == "abcde"
    with pytest.raises(TqError):
        inputfile.read_text_file("-", cap=5, what="x", stdin=io.BytesIO(b"abcdef"))


def test_stdin_invalid_utf8_refused() -> None:
    with pytest.raises(TqError) as info:
        inputfile.read_text_file("-", cap=50, what="x", stdin=io.BytesIO(b"SECRET\xff"))
    assert "SECRET" not in info.value.message


def test_stdin_closed_or_missing_is_an_error() -> None:
    class Broken(io.RawIOBase):
        def readable(self) -> bool:
            return True

        def read(self, size: int = -1) -> bytes:
            raise OSError("closed")

    with pytest.raises(TqError):
        inputfile.read_text_file("-", cap=5, what="x", stdin=Broken())  # type: ignore[arg-type]


def test_caps_match_the_interface() -> None:
    assert inputfile.QUERY_CAP == 4096
    assert inputfile.REASON_CAP == 4096
    assert inputfile.GOALS_CAP == 16 * 1024
    assert inputfile.CONFIG_CAP == 256 * 1024


def test_non_blocking_stdin_without_data_is_not_eof() -> None:
    r, w = os.pipe()
    os.set_blocking(r, False)
    reader = open(r, "rb")  # noqa: SIM115 - closed below
    try:
        os.write(w, b"partial")  # the writer stays open: more may come
        with pytest.raises(TqError) as info:
            inputfile.read_text_file("-", cap=100, what="--query-file", stdin=reader)
        assert info.value.code == "invalid_argument" and info.value.exit_code == 2
        assert "not ready" in info.value.message
        assert "partial" not in info.value.message
    finally:
        reader.close()
        os.close(w)


def test_failed_proc_readlink_refuses_on_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = tmp_path / "f"
    f.write_text("x")
    monkeypatch.setattr(sys, "platform", "linux")

    def boom(path: object) -> str:
        raise OSError("no /proc")

    monkeypatch.setattr(os, "readlink", boom)
    monkeypatch.setattr(os.path, "realpath", lambda p: pytest.fail("realpath must not be used"))
    _refused(f, reason="unsafe_path")


def _fake_getpath(monkeypatch: pytest.MonkeyPatch, result: bytes | OSError) -> None:
    import fcntl

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(fcntl, "F_GETPATH", 50, raising=False)

    def fake(fd: int, cmd: int, arg: bytes = b"") -> bytes:
        assert cmd == 50
        if isinstance(result, OSError):
            raise result
        return result + b"\0" * (1024 - len(result))

    monkeypatch.setattr(fcntl, "fcntl", fake)


def test_darwin_uses_f_getpath(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = tmp_path / "f"
    f.write_text("hello")
    _fake_getpath(monkeypatch, os.fsencode(f))
    monkeypatch.setattr(os, "readlink", lambda p: pytest.fail("readlink is the Linux branch"))
    assert inputfile.read_text_file(f, cap=10, what="x") == "hello"


def test_darwin_refuses_a_path_under_dev(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = tmp_path / "f"
    f.write_text("hello")
    _fake_getpath(monkeypatch, b"/dev/shm/f")
    _refused(f, reason="unsafe_path")


def test_darwin_f_getpath_failure_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = tmp_path / "f"
    f.write_text("hello")
    _fake_getpath(monkeypatch, OSError("nope"))
    monkeypatch.setattr(os.path, "realpath", lambda p: pytest.fail("realpath must not be used"))
    _refused(f, reason="unsafe_path")


def test_other_platforms_fall_back_to_realpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = tmp_path / "f"
    f.write_text("hello")
    monkeypatch.setattr(sys, "platform", "freebsd14")
    monkeypatch.setattr(os, "readlink", lambda p: pytest.fail("readlink is the Linux branch"))
    assert inputfile.read_text_file(f, cap=10, what="x") == "hello"


def test_fd_path_other_platforms_without_a_path_uses_dev_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "f.txt").write_text("x")
    dir_fd = os.open(tmp_path, os.O_RDONLY)
    try:
        fd = os.open("f.txt", os.O_RDONLY, dir_fd=dir_fd)
        try:
            monkeypatch.setattr(sys, "platform", "freebsd14")
            assert inputfile.fd_path(fd) == os.path.realpath(f"/dev/fd/{fd}")
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)


def test_fd_path_resolves_a_descriptor_without_a_path(tmp_path: Path) -> None:
    target = tmp_path / "f.txt"
    target.write_text("x")
    fd = os.open(target, os.O_RDONLY)
    try:
        assert inputfile.fd_path(fd) == os.path.realpath(target)
    finally:
        os.close(fd)
