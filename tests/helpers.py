"""Shared test helpers: schema validation of CLI output and running the CLI in a clean process."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

ROOT = Path(__file__).parent.parent
SCHEMAS = ROOT / "schemas"


def _registry() -> Registry:
    registry: Registry = Registry()
    for path in SCHEMAS.rglob("*.json"):
        doc = json.loads(path.read_text(encoding="utf-8"))
        if "$id" in doc:
            registry = registry.with_resource(doc["$id"], Resource.from_contents(doc))
    return registry


def validate_against(schema_file: str, instance: Any) -> None:
    """Validate ``instance`` against ``schemas/<schema_file>`` (shared defs resolved by $id)."""
    schema = json.loads((SCHEMAS / schema_file).read_text(encoding="utf-8"))
    Draft202012Validator(schema, registry=_registry()).validate(instance)


def clean_env(home: Path) -> dict[str, str]:
    """An environment with HOME and the XDG dirs inside ``home``; never the user's config."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_STATE_HOME": str(home / "state"),
        "LC_ALL": "C.UTF-8",
    }


def run_cli(
    args: list[str], home: Path, *, stdin: int | None = subprocess.DEVNULL
) -> subprocess.CompletedProcess[str]:
    """Run the CLI as a real process with no controlling terminal (own session) and piped stdio."""
    return subprocess.run(
        [sys.executable, "-m", "ticket_queue", *args],
        capture_output=True,
        text=True,
        stdin=stdin,
        env=clean_env(home),
        start_new_session=True,
        timeout=60,
        check=False,
    )
