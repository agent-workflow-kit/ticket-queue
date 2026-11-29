"""The siblings' JSON schemas, pinned to release tags (``tests/pinned/MANIFEST.json``).

The files are copied unchanged from the tags the manifest names and are the contract the fake
binaries' canned output is validated against. Nothing is imported from a sibling repository.
"""

from __future__ import annotations

import hashlib
import json
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

PINNED = Path(__file__).parent / "pinned"
TOOLS = ("ticketctl", "claude-session")


def manifest() -> dict[str, Any]:
    return json.loads((PINNED / "MANIFEST.json").read_text(encoding="utf-8"))


def file_hashes(tool: str) -> dict[str, str]:
    root = PINNED / tool
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*.json"))
    }


@cache
def registry() -> Registry[Any]:
    resources: list[tuple[str, Resource[Any]]] = []
    for path in sorted(p for t in TOOLS for p in (PINNED / t).rglob("*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        resources.append((doc["$id"], Resource.from_contents(doc)))
    return Registry().with_resources(resources)


def format_checker() -> Any:
    """The draft 2020-12 format checker (``date-time`` and ``uri`` need the dev dependencies)."""
    return Draft202012Validator.FORMAT_CHECKER


def validate(instance: Any, schema_id: str) -> None:
    """Raise ``jsonschema.ValidationError`` unless ``instance`` matches ``schema_id``.

    ``schema_id`` is a pinned ``$id`` such as ``ticketctl/cli/get.json`` or
    ``ticketctl/defs.json#/$defs/ticket``.
    """
    schema: Any = {"$ref": schema_id}
    Draft202012Validator(schema, registry=registry(), format_checker=format_checker()).validate(
        instance
    )
