import importlib
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from ticket_queue import gateway

from .fakes import FakeBins

ROOT = Path(__file__).parent.parent

# The module map of docs/design.md (Modules); packages end in "/".
MODULES = [
    "cli",
    "gateway",
    "config",
    "store",
    "model",
    "rules",
    "scoring",
    "ordering",
    "ticketfields",
    "query",
    "refresh",
    "claims",
    "manual",
    "rerank",
    "hooks",
    "logs",
    "cron",
    "render",
    "tui",
]


@pytest.mark.parametrize("name", MODULES)
def test_module_map_module_imports(name: str) -> None:
    importlib.import_module(f"ticket_queue.{name}")


_TEXTUAL_GUARD = """
import importlib.abc, sys

attempts = []

class Recorder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "textual" or name.startswith("textual."):
            attempts.append(name)
            # Raise so nothing from textual ever lands in sys.modules (which
            # would hide later imports from this finder).
            raise ImportError(name, name=name)
        return None

sys.meta_path.insert(0, Recorder())

# The recorder itself must work: a probe import is recorded.
try:
    import textual  # noqa: F401
except ImportError:
    pass
assert attempts, "recorder did not see a probe import of textual"
del attempts[:]
"""


def test_importing_everything_never_attempts_to_import_textual() -> None:
    code = (
        _TEXTUAL_GUARD
        + f"for n in {MODULES!r}:\n"
        + "    __import__('ticket_queue.' + n)\n"
        + "assert not attempts, f'textual import attempted: {attempts}'\n"
    )
    result = gateway.run([sys.executable, "-I", "-c", code])
    assert result.returncode == 0, result.stderr


def test_textual_guard_records_a_guarded_import(tmp_path: Path) -> None:
    (tmp_path / "guarded_mod.py").write_text(
        "try:\n    import textual\nexcept ImportError:\n    pass\n", encoding="utf-8"
    )
    code = (
        _TEXTUAL_GUARD
        + f"sys.path.insert(0, {str(tmp_path)!r})\n"
        + "import guarded_mod\n"
        + "assert attempts == ['textual'], attempts\n"
    )
    result = gateway.run([sys.executable, "-I", "-c", code])
    assert result.returncode == 0, result.stderr


def pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_tui_extra_is_optional_textual() -> None:
    extras = pyproject()["project"]["optional-dependencies"]
    assert [d.split(">")[0].split("=")[0] for d in extras["tui"]] == ["textual"]
    assert "textual" not in " ".join(pyproject()["project"]["dependencies"])


def test_live_marker_registered_and_deselected_by_default() -> None:
    opts = pyproject()["tool"]["pytest"]["ini_options"]
    assert any(m.startswith("live:") for m in opts["markers"])
    assert "not live" in opts["addopts"]


def _collect(tmp_path: Path, *extra: str) -> list[str]:
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg-config"),
        "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
        "XDG_STATE_HOME": str(tmp_path / "xdg-state"),
        "XDG_CACHE_HOME": str(tmp_path / "xdg-cache"),
    }
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *extra],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return [line for line in result.stdout.splitlines() if "::" in line]


def test_live_tests_are_deselected_by_default_and_selected_by_m_live(tmp_path: Path) -> None:
    default = _collect(tmp_path)
    live = _collect(tmp_path, "-m", "live")
    assert default, "default collection selected nothing"
    assert not any("test_live_marker_smoke" in item for item in default)
    assert live, "-m live selected nothing"
    assert any("test_live_marker_smoke" in item for item in live)
    assert not set(default) & set(live)


def test_verify_target_never_depends_on_live() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    match = re.search(r"^verify:(.*)$", makefile, re.MULTILINE)
    assert match, "no verify target"
    assert "live" not in match.group(1).split()
    assert "test" in match.group(1).split()


def test_wheel_maps_schemas_and_plugin_as_package_data() -> None:
    force = pyproject()["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert force["plugin"] == "ticket_queue/plugin"
    assert force["schemas"] == "ticket_queue/schemas"
    assert (ROOT / "schemas" / "config.json").is_file()
    assert (ROOT / "plugin" / "skills" / "rank-tickets" / "SKILL.md").is_file()


def test_fakebin_directory_exists(fakebin: FakeBins) -> None:
    assert fakebin.path.is_dir()
    assert (fakebin.path / "ticketctl").is_file()


@pytest.mark.live
def test_live_marker_smoke() -> None:
    """Runs only under `make live`; proves the marker selects something."""
    assert sys.version_info >= (3, 12)


def test_version_matches_pyproject() -> None:
    import ticket_queue

    assert ticket_queue.__version__ == pyproject()["project"]["version"]
