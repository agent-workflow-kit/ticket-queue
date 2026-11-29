"""The built wheel carries the bundled plugin (issue #37; interface.md, Slot contract).

The wheel is built for real (``uv build --wheel``, from the cache when offline) and unpacked; the
unpacked ``ticket_queue/plugin`` must hold the four sandbox placeholders, the skill, the marker
and the profile, and pass the same structural check as a custom plugin directory.
"""

from __future__ import annotations

import os
import shutil
import zipfile
from pathlib import Path

import pytest

from tests.helpers import ROOT
from ticket_queue import gateway
from ticket_queue.config import validate_config
from ticket_queue.plugin_check import (
    DEFAULT_SKILL,
    check_launch_dir,
    check_plugin_dir,
    read_marker,
)

# Captured at import, before the autouse fixture points HOME at a scratch directory.
_UV_CACHE = os.environ.get("UV_CACHE_DIR") or str(
    Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "uv"
)
EXPECTED = (
    ".claude/.gitkeep",
    ".mcp.json",
    "CLAUDE.md",
    "CLAUDE.local.md",
    ".claude-plugin/plugin.json",
    "profiles/rank.yaml",
    "skills/rank-tickets/SKILL.md",
    "skills/rank-tickets/references/marker.md",
)


@pytest.fixture(scope="module")
def wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed; the wheel cannot be built here")
    out = tmp_path_factory.mktemp("wheel")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(out),
        "UV_CACHE_DIR": _UV_CACHE,
    }
    for extra in (["--offline"], []):
        done = gateway.run(
            [uv, "build", "--wheel", *extra, "-o", str(out), str(ROOT)],
            env=env,
            timeout=300,
        )
        if done.returncode == 0:
            break
    assert done.returncode == 0, "the wheel did not build"
    return next(out.glob("ticket_queue-*.whl"))


@pytest.fixture(scope="module")
def installed(wheel: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    target = tmp_path_factory.mktemp("site")
    with zipfile.ZipFile(wheel) as zf:
        zf.extractall(target)
    return target / "ticket_queue" / "plugin"


def test_a_wheel_unpacked_under_umask_002_passes_the_launch_check(
    wheel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No chmod: dirs 775 and files 664, as an installed wheel under a group-writable umask.
    old = os.umask(0o002)
    try:
        with zipfile.ZipFile(wheel) as zf:
            zf.extractall(tmp_path)
    finally:
        os.umask(old)
    plugin = tmp_path / "ticket_queue" / "plugin"
    assert (plugin / "CLAUDE.md").stat().st_mode & 0o020
    monkeypatch.setattr("ticket_queue.plugin_check.bundled_plugin_dir", lambda: plugin)
    rerank = validate_config(
        {"boards": {"main": {"source": {"query": "q"}, "site": "s"}}, "rerank": {}}
    ).rerank
    assert check_launch_dir(rerank) == plugin


@pytest.mark.parametrize("name", EXPECTED)
def test_the_wheel_contains_the_plugin_file(installed: Path, name: str) -> None:
    assert (installed / name).is_file()


def test_the_installed_plugin_passes_the_structural_check(installed: Path) -> None:
    # No chmod: an unzip's modes follow the umask, and the bundled rule is world-writable only.
    assert check_plugin_dir(installed, DEFAULT_SKILL, custom=True, world_only=True) == []


def test_the_installed_files_equal_the_source(installed: Path) -> None:
    for name in EXPECTED:
        assert (installed / name).read_bytes() == (ROOT / "plugin" / name).read_bytes()


def test_the_installed_marker_is_readable(installed: Path) -> None:
    assert read_marker(installed, DEFAULT_SKILL).startswith("tq-marker-")


def test_the_wheel_holds_no_stray_plugin_files(installed: Path) -> None:
    on_disk = {p.relative_to(installed).as_posix() for p in installed.rglob("*") if p.is_file()}
    assert on_disk == set(EXPECTED)
