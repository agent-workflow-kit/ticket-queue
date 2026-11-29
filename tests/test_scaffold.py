import importlib
import sys
import tomllib
from pathlib import Path

import pytest

from ticket_queue import gateway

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


def test_importing_everything_never_imports_textual() -> None:
    code = (
        "import sys\n"
        f"for n in {MODULES!r}:\n"
        "    __import__('ticket_queue.' + n)\n"
        "assert 'textual' not in sys.modules, 'textual imported'\n"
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


def test_makefile_has_live_target_and_verify_never_selects_live() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    lines = makefile.splitlines()
    assert "live:" in lines
    live_recipe = lines[lines.index("live:") + 1]
    assert "-m live" in live_recipe
    assert "-m live" not in makefile.replace(live_recipe, "")


def test_wheel_maps_schemas_and_plugin_as_package_data() -> None:
    force = pyproject()["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert force["plugin"] == "ticket_queue/plugin"
    assert force["schemas"] == "ticket_queue/schemas"
    assert (ROOT / "schemas" / "config.json").is_file()
    assert (ROOT / "plugin" / "skills" / "rank-tickets" / "SKILL.md").is_file()


def test_fakebin_directory_exists(fakebin: Path) -> None:
    assert fakebin.is_dir()


@pytest.mark.live
def test_live_marker_smoke() -> None:
    """Runs only under `make live`; proves the marker selects something."""
    assert True
