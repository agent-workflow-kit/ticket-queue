"""Launch-time plugin handling: marker, ownership rule, hash walker (issue #37)."""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import ROOT
from ticket_queue.config import validate_config
from ticket_queue.plugin_check import (
    DEFAULT_SKILL,
    LaunchFailed,
    bundled_plugin_dir,
    check_launch_dir,
    effective_marker,
    plugin_dir_hash,
    read_marker,
)

BOARD: dict[str, Any] = {"source": {"query": "q"}, "site": "s"}
MARKER_FILE = Path("skills") / "rank-tickets" / "references" / "marker.md"
SOURCE_MARKER = (ROOT / "plugin" / MARKER_FILE).read_text(encoding="utf-8").rstrip("\n")


@pytest.fixture
def plugin(tmp_path: Path) -> Path:
    target = tmp_path / "plugin"
    shutil.copytree(ROOT / "plugin", target)
    for p in [target, *target.rglob("*")]:
        p.chmod(0o700 if p.is_dir() else 0o600)
    return target


def rerank(**keys: Any) -> Any:
    return validate_config({"boards": {"main": dict(BOARD)}, "rerank": keys}).rerank


# --- the marker file -----------------------------------------------------------------------


def test_the_bundled_marker_is_read_from_the_reference_file(plugin: Path) -> None:
    assert read_marker(plugin, DEFAULT_SKILL) == SOURCE_MARKER
    assert SOURCE_MARKER.startswith("tq-marker-")


def test_one_trailing_newline_is_stripped_and_none_is_needed(plugin: Path) -> None:
    (plugin / MARKER_FILE).write_bytes(b"abc.DEF_1-2\n")
    assert read_marker(plugin, DEFAULT_SKILL) == "abc.DEF_1-2"
    (plugin / MARKER_FILE).write_bytes(b"abc")
    assert read_marker(plugin, DEFAULT_SKILL) == "abc"


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"\n",
        b"two\nlines\n",
        b"abc\n\n",
        b"with space",
        b"abc\r\n",
        b"\xff\xfe",
        b"a" * 129,
        b"x" * 300,  # more than 256 bytes
        b"abc\x00",
        "märker".encode(),
    ],
)
def test_a_bad_marker_file_is_launch_failed(plugin: Path, content: bytes) -> None:
    (plugin / MARKER_FILE).write_bytes(content)
    with pytest.raises(LaunchFailed):
        read_marker(plugin, DEFAULT_SKILL)


def test_exactly_256_bytes_are_refused_by_the_grammar_but_257_by_the_cap(plugin: Path) -> None:
    (plugin / MARKER_FILE).write_bytes(b"a" * 128)
    assert read_marker(plugin, DEFAULT_SKILL) == "a" * 128
    (plugin / MARKER_FILE).write_bytes(b"a" * 257)
    with pytest.raises(LaunchFailed, match="256"):
        read_marker(plugin, DEFAULT_SKILL)


def test_a_missing_marker_file_is_launch_failed(plugin: Path) -> None:
    (plugin / MARKER_FILE).unlink()
    with pytest.raises(LaunchFailed):
        read_marker(plugin, DEFAULT_SKILL)


def test_a_symlinked_marker_file_is_refused(plugin: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("tq-marker-evil\n", encoding="utf-8")
    (plugin / MARKER_FILE).unlink()
    (plugin / MARKER_FILE).symlink_to(target)
    with pytest.raises(LaunchFailed):
        read_marker(plugin, DEFAULT_SKILL)


def test_a_symlinked_directory_on_the_way_is_refused(plugin: Path, tmp_path: Path) -> None:
    real = tmp_path / "real-references"
    shutil.copytree(plugin / MARKER_FILE.parent, real)
    shutil.rmtree(plugin / MARKER_FILE.parent)
    (plugin / MARKER_FILE.parent).symlink_to(real)
    with pytest.raises(LaunchFailed):
        read_marker(plugin, DEFAULT_SKILL)


def test_a_fifo_marker_file_is_refused_without_blocking(plugin: Path) -> None:
    (plugin / MARKER_FILE).unlink()
    os.mkfifo(plugin / MARKER_FILE)
    with pytest.raises(LaunchFailed):
        read_marker(plugin, DEFAULT_SKILL)


def test_a_directory_as_marker_file_is_refused(plugin: Path) -> None:
    (plugin / MARKER_FILE).unlink()
    (plugin / MARKER_FILE).mkdir()
    with pytest.raises(LaunchFailed):
        read_marker(plugin, DEFAULT_SKILL)


@pytest.mark.parametrize("skill", ["ticket-queue:../x", "ticket-queue:", "ticket-queue:a/b", ":"])
def test_a_skill_name_that_could_leave_the_directory_is_refused(plugin: Path, skill: str) -> None:
    with pytest.raises(LaunchFailed):
        read_marker(plugin, skill)


def test_the_marker_error_never_echoes_the_content(plugin: Path) -> None:
    (plugin / MARKER_FILE).write_bytes(b"secret value with spaces")
    with pytest.raises(LaunchFailed) as info:
        read_marker(plugin, DEFAULT_SKILL)
    assert "secret" not in str(info.value)


# --- the effective marker ------------------------------------------------------------------


def test_an_absent_marker_with_the_defaults_is_the_bundled_value() -> None:
    assert effective_marker(rerank()) == SOURCE_MARKER


def test_an_explicit_null_disables_the_check() -> None:
    assert effective_marker(rerank(marker=None)) is None


def test_an_explicit_value_wins_even_with_the_defaults() -> None:
    assert effective_marker(rerank(marker="mine-1")) == "mine-1"


def test_a_custom_skill_without_a_marker_has_none() -> None:
    assert effective_marker(rerank(skill="other:skill")) is None


def test_a_custom_plugin_dir_without_a_marker_has_none(tmp_path: Path) -> None:
    assert effective_marker(rerank(plugin_dir=str(tmp_path))) is None


def test_a_custom_skill_with_a_marker_uses_it() -> None:
    assert effective_marker(rerank(skill="other:skill", marker="m.1")) == "m.1"


def test_the_default_skill_with_a_broken_bundled_marker_fails_the_launch(
    monkeypatch: pytest.MonkeyPatch, plugin: Path
) -> None:
    (plugin / MARKER_FILE).write_bytes(b"")
    monkeypatch.setattr("ticket_queue.plugin_check.bundled_plugin_dir", lambda: plugin)
    with pytest.raises(LaunchFailed):
        effective_marker(rerank())
    assert effective_marker(rerank(marker=None)) is None  # null never reads the file


# --- the launch check of the directory -----------------------------------------------------


def test_the_launch_check_accepts_a_private_bundled_copy(
    monkeypatch: pytest.MonkeyPatch, plugin: Path
) -> None:
    monkeypatch.setattr("ticket_queue.plugin_check.bundled_plugin_dir", lambda: plugin)
    assert check_launch_dir(rerank()) == plugin


def test_the_launch_check_accepts_a_group_writable_bundled_dir(
    monkeypatch: pytest.MonkeyPatch, plugin: Path
) -> None:
    # An install under umask 002 (dirs 775, files 664) must launch.
    monkeypatch.setattr("ticket_queue.plugin_check.bundled_plugin_dir", lambda: plugin)
    for p in [plugin, *plugin.rglob("*")]:
        p.chmod(0o775 if p.is_dir() else 0o664)
    assert check_launch_dir(rerank()) == plugin


def test_the_launch_check_refuses_a_world_writable_bundled_file(
    monkeypatch: pytest.MonkeyPatch, plugin: Path
) -> None:
    monkeypatch.setattr("ticket_queue.plugin_check.bundled_plugin_dir", lambda: plugin)
    (plugin / "skills" / "rank-tickets" / "SKILL.md").chmod(0o666)
    with pytest.raises(LaunchFailed, match="writable by others"):
        check_launch_dir(rerank())


def test_the_launch_check_refuses_a_group_writable_custom_file(plugin: Path) -> None:
    (plugin / "skills" / "rank-tickets" / "SKILL.md").chmod(0o664)
    with pytest.raises(LaunchFailed, match="writable by group or others"):
        check_launch_dir(rerank(plugin_dir=str(plugin)))


def test_the_launch_check_applies_the_mode_rule_to_a_custom_dir(plugin: Path) -> None:
    plugin.chmod(0o770)
    with pytest.raises(LaunchFailed, match="writable by group or others"):
        check_launch_dir(rerank(plugin_dir=str(plugin)))


def test_the_launch_check_applies_the_structure_rules_to_the_bundled_dir(
    monkeypatch: pytest.MonkeyPatch, plugin: Path
) -> None:
    monkeypatch.setattr("ticket_queue.plugin_check.bundled_plugin_dir", lambda: plugin)
    (plugin / "CLAUDE.md").unlink()
    with pytest.raises(LaunchFailed, match="CLAUDE.md"):
        check_launch_dir(rerank())


def test_the_launch_check_returns_the_custom_dir(plugin: Path) -> None:
    assert check_launch_dir(rerank(plugin_dir=str(plugin))) == plugin


def test_the_bundled_dir_of_a_checkout_is_the_repository_plugin() -> None:
    assert bundled_plugin_dir().resolve() == (ROOT / "plugin").resolve()


# --- the hash walker -----------------------------------------------------------------------


def test_the_hash_is_stable_and_hex(plugin: Path) -> None:
    first = plugin_dir_hash(plugin)
    assert first == plugin_dir_hash(plugin)
    assert len(first) == 64 and int(first, 16) >= 0


def test_the_hash_follows_content(plugin: Path) -> None:
    before = plugin_dir_hash(plugin)
    skill = plugin / "skills" / "rank-tickets" / "SKILL.md"
    skill.write_bytes(skill.read_bytes() + b" ")
    assert plugin_dir_hash(plugin) != before


def test_the_hash_follows_names(plugin: Path) -> None:
    before = plugin_dir_hash(plugin)
    (plugin / "extra.md").write_bytes(b"")
    assert plugin_dir_hash(plugin) != before


def test_the_hash_does_not_confuse_where_a_name_ends(plugin: Path) -> None:
    (plugin / "a").write_bytes(b"bc")
    one = plugin_dir_hash(plugin)
    (plugin / "a").unlink()
    (plugin / "ab").write_bytes(b"c")
    assert plugin_dir_hash(plugin) != one


def _manifest_path(plugin: Path) -> Path:
    path = plugin / ".claude-plugin" / "plugin.json"
    path.parent.mkdir(exist_ok=True)
    return path


def test_the_hash_ignores_the_manifest_version_only(plugin: Path) -> None:
    path = _manifest_path(plugin)
    path.write_text('{\n  "name": "p",\n  "version": "0.1.0",\n  "description": "d"\n}\n')
    before = plugin_dir_hash(plugin)
    path.write_text('{\n  "name": "p",\n  "version": "9.9.9",\n  "description": "d"\n}\n')
    assert plugin_dir_hash(plugin) == before  # a release bump does not invalidate stored results
    path.write_text('{\n  "name": "p",\n  "version": "9.9.9",\n  "description": "e"\n}\n')
    assert plugin_dir_hash(plugin) != before  # any other manifest change still does
    path.write_text('{\n  "name": "q",\n  "version": "0.1.0",\n  "description": "d"\n}\n')
    assert plugin_dir_hash(plugin) != before


def _hash_of_manifest(plugin: Path, text: str | bytes) -> str:
    path = _manifest_path(plugin)
    path.write_bytes(text.encode() if isinstance(text, str) else text)
    return plugin_dir_hash(plugin)


def test_the_hash_ignores_key_order_and_whitespace_of_the_manifest(plugin: Path) -> None:
    one = _hash_of_manifest(plugin, '{"name": "p", "version": "1", "a": 1}')
    two = _hash_of_manifest(plugin, '{ "a":1,\n"version":"2",\n"name":"p" }')
    assert one == two


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('{"name": "p", "version": "1"}', '{"name": "p", "version": "1", "extra": 1}'),
        (
            '{"name": "p", "version": "1", "a": {"b": 1}}',
            '{"name": "p", "version": "1", "a": {"b": 2}}',
        ),
        ('{"a": {"version": "1"}, "version": "x"}', '{"a": {"version": "2"}, "version": "x"}'),
    ],
)
def test_the_hash_follows_every_other_manifest_field(plugin: Path, before: str, after: str) -> None:
    assert _hash_of_manifest(plugin, before) != _hash_of_manifest(plugin, after)


def test_a_deeply_nested_manifest_is_hashed_as_its_bytes(plugin: Path) -> None:
    deep = b"[" * 100000
    one = _hash_of_manifest(plugin, deep)
    assert one != _hash_of_manifest(plugin, deep + b" ")


def test_a_duplicate_key_manifest_is_hashed_as_its_bytes(plugin: Path) -> None:
    dup = _hash_of_manifest(plugin, '{"name": "a", "name": "b", "version": "1"}')
    deduped = _hash_of_manifest(plugin, '{"name": "b", "version": "1"}')
    assert dup != deduped
    changed = _hash_of_manifest(plugin, '{"name": "a", "name": "b", "version": "2"}')
    assert changed != dup  # raw bytes: the version is not left out


def test_a_nan_manifest_is_hashed_as_its_bytes(plugin: Path) -> None:
    one = _hash_of_manifest(plugin, '{"n": NaN, "version": "1"}')
    assert one != _hash_of_manifest(plugin, '{"n": NaN, "version": "2"}')


def test_a_raw_manifest_cannot_collide_with_the_canonical_form(plugin: Path) -> None:
    valid = _hash_of_manifest(plugin, '{"name": "p", "version": "1"}')
    forged = b'manifest-without-version:{"name": "p"}'
    assert _hash_of_manifest(plugin, forged) != valid


def test_the_hash_still_follows_a_version_line_elsewhere(plugin: Path) -> None:
    other = plugin / "skills" / "rank-tickets" / "SKILL.md"
    before = plugin_dir_hash(plugin)
    other.write_bytes(other.read_bytes() + b'"version": "1.0.0"\n')
    assert plugin_dir_hash(plugin) != before


@pytest.mark.parametrize("raw", [b"not json", b"[1]", b'{"version": 3}', b"\xff\xfe"])
def test_an_odd_manifest_is_hashed_as_its_bytes(plugin: Path, raw: bytes) -> None:
    path = _manifest_path(plugin)
    path.write_bytes(raw)
    before = plugin_dir_hash(plugin)
    path.write_bytes(raw + b" ")
    assert plugin_dir_hash(plugin) != before


def test_the_hash_ignores_modes_and_mtimes(plugin: Path) -> None:
    before = plugin_dir_hash(plugin)
    skill = plugin / "skills" / "rank-tickets" / "SKILL.md"
    os.utime(skill, (1, 1))
    skill.chmod(0o640)
    assert plugin_dir_hash(plugin) == before


def test_the_hash_does_not_depend_on_the_directory_location(plugin: Path, tmp_path: Path) -> None:
    other = tmp_path / "other-name"
    shutil.copytree(plugin, other)
    assert plugin_dir_hash(other) == plugin_dir_hash(plugin)


def test_the_hash_is_a_sha256_of_a_documented_framing(plugin: Path) -> None:
    for path in [p for p in plugin.rglob("*") if p.is_file() and p.name != "x"]:
        path.unlink()
    for sub in sorted(plugin.iterdir()):
        if sub.is_dir():
            shutil.rmtree(sub)
    (plugin / "b").write_bytes(b"2")
    (plugin / "a").write_bytes(b"1")
    digest = hashlib.sha256()
    for name, data in ((b"a", b"1"), (b"b", b"2")):
        digest.update(len(name).to_bytes(8, "big") + name)
        digest.update(len(data).to_bytes(8, "big") + data)
    assert plugin_dir_hash(plugin) == digest.hexdigest()


def test_the_walker_refuses_a_symlink(plugin: Path, tmp_path: Path) -> None:
    (plugin / "link").symlink_to(tmp_path)
    with pytest.raises(LaunchFailed, match="symbolic link"):
        plugin_dir_hash(plugin)


def test_the_walker_refuses_a_symlinked_root(plugin: Path, tmp_path: Path) -> None:
    link = tmp_path / "root-link"
    link.symlink_to(plugin)
    with pytest.raises(LaunchFailed):
        plugin_dir_hash(link)


def test_the_walker_refuses_a_fifo_without_blocking(plugin: Path) -> None:
    os.mkfifo(plugin / "pipe")
    with pytest.raises(LaunchFailed):
        plugin_dir_hash(plugin)


def test_the_walker_enforces_500_files_at_the_time_of_use(plugin: Path) -> None:
    have = sum(1 for p in plugin.rglob("*") if p.is_file())
    for i in range(500 - have):
        (plugin / f"f{i}").write_bytes(b"")
    plugin_dir_hash(plugin)
    (plugin / "one-more").write_bytes(b"")
    with pytest.raises(LaunchFailed, match="500 files"):
        plugin_dir_hash(plugin)


def test_the_walker_enforces_4_mib_by_the_bytes_it_reads(plugin: Path) -> None:
    used = sum(p.stat().st_size for p in plugin.rglob("*") if p.is_file())
    (plugin / "big").write_bytes(b"x" * (4 * 1024 * 1024 - used))
    plugin_dir_hash(plugin)
    with (plugin / "big").open("ab") as fh:
        fh.write(b"y")
    with pytest.raises(LaunchFailed, match="4 MiB"):
        plugin_dir_hash(plugin)


def test_a_missing_directory_fails(tmp_path: Path) -> None:
    with pytest.raises(LaunchFailed):
        plugin_dir_hash(tmp_path / "nope")


def test_the_walker_stops_on_a_huge_directory(plugin: Path) -> None:
    for i in range(5001):
        (plugin / f"e{i}").write_bytes(b"")
    with pytest.raises(LaunchFailed):
        plugin_dir_hash(plugin)
