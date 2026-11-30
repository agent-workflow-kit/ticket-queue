"""The re-rank output document: strict validation of untrusted model output.

Implements the Validation steps 1 to 8 of docs/interface.md (Slot contract) in code; the schema
``schemas/rerank-output.json`` is not read at run time (a test compares the two). Every byte of the
input may have been steered by a hostile ticket, so:

- the size is checked before anything is decoded or parsed, the nesting depth before parsing;
- decoding is strict UTF-8 (no BOM, no surrogates), parsing rejects duplicate keys at every level,
  ``NaN``, ``Infinity``, overflowing numbers and trailing data, and any exception raised while
  doing so is the document's failure, never the caller's;
- the key set, the types (a bool is not an integer) and the entry shapes are exact;
- ticket keys are compared as exact strings with the keys that were given: no case folding,
  stripping or normalization, so a lookalike key is simply an invented key;
- each ``reason`` is sanitized (``render``) and cut to 200 characters;
- error messages are fixed text and never echo document content.

The result is complete: ``ranking`` plus ``excluded`` equals the given key set exactly. A partial
result is ``keys_mismatch`` (the interface has no partial-output rule).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, Literal

from .. import render
from .errors import DocumentError

MAX_BYTES = 32 * 1024
MAX_DEPTH = 64
MAX_REASON = 200
MAX_ENTRIES = 30  # per list (schemas/rerank-output.json maxItems)

_TOP_REQUIRED = frozenset({"schema_version", "run_id", "ranking"})
_TOP_ALLOWED = _TOP_REQUIRED | {"excluded", "skill_marker"}
_MARKER = re.compile(r"[A-Za-z0-9._-]{1,128}")  # the schema pattern
_ENTRY_KEYS = frozenset({"key", "reason"})

Source = Literal["artifact", "command"]


@dataclass(frozen=True)
class Entry:
    key: str
    reason: str  # sanitized and cut to ``MAX_REASON`` characters


@dataclass(frozen=True)
class Output:
    ranking: tuple[Entry, ...]  # best first
    excluded: tuple[Entry, ...]
    skill_marker: str | None


def _scan_depth(text: str) -> int:
    """The deepest nesting of ``[`` and ``{`` outside strings, in one pass without recursion."""
    depth = deepest = 0
    in_string = escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            if depth > deepest:
                deepest = depth
                if deepest > MAX_DEPTH:
                    return deepest
        elif ch in "]}" and depth:
            depth -= 1
    return deepest


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _no_constant(_name: str) -> Any:
    raise ValueError("non-finite number")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("overflowing number")
    return value


def _entries(value: Any, invalid: str) -> list[tuple[str, str]]:
    if not isinstance(value, list) or len(value) > MAX_ENTRIES:
        raise DocumentError(invalid, "ranking and excluded must be lists of at most 30 entries")
    out: list[tuple[str, str]] = []
    for item in value:
        if not isinstance(item, dict) or item.keys() != _ENTRY_KEYS:
            raise DocumentError(invalid, "an entry must have exactly the keys key and reason")
        key, reason = item["key"], item["reason"]
        if not isinstance(key, str) or not isinstance(reason, str):
            raise DocumentError(invalid, "an entry's key and reason must be strings")
        out.append((key, reason))
    return out


def parse_output(
    data: bytes,
    *,
    run_id: str,
    keys: Collection[str],
    marker: str | None,
    source: Source = "command",
) -> Output:
    """Validate ``data`` (untrusted bytes): the checked result, or ``DocumentError``.

    ``keys`` are the candidate keys actually given (after any drops); ``marker`` is the effective
    marker (None when none is expected, always None for a custom command). ``source`` picks the
    reason of a document that is unreadable or malformed: ``artifact_invalid`` for the bundled
    implementation's artifact, ``output_invalid`` for a custom command's stdout. Run id, key set
    and marker failures have their own reasons.
    """
    if not isinstance(data, bytes):
        raise TypeError("the output document is bytes")
    if source not in ("artifact", "command"):
        raise ValueError(f"unknown source: {source!r}")
    given = list(keys)
    given_set = set(given)
    if len(given_set) != len(given):
        raise ValueError("the given keys are not distinct")
    invalid = "artifact_invalid" if source == "artifact" else "output_invalid"

    if len(data) > MAX_BYTES:  # step 1: before decoding or parsing anything
        raise DocumentError(invalid, "the document is larger than 32 KiB")
    try:  # step 2
        text: str | None = data.decode("utf-8")
    except UnicodeDecodeError:
        text = None  # raised below: an exception raised here would keep the document as context
    if text is None:
        raise DocumentError(invalid, "the document is not strict UTF-8")
    if _scan_depth(text) > MAX_DEPTH:  # step 3
        raise DocumentError(invalid, f"the JSON nesting is deeper than {MAX_DEPTH}")
    parsed = True
    doc: Any = None
    try:  # step 4
        doc = json.loads(
            text,
            object_pairs_hook=_no_duplicates,
            parse_constant=_no_constant,
            parse_float=_finite_float,
        )
    except Exception:  # noqa: BLE001 - every decoder failure is the document's (RecursionError too)
        parsed = False
    if not parsed:
        raise DocumentError(invalid, "the document is not valid JSON")
    if not isinstance(doc, dict):
        raise DocumentError(invalid, "the document is not a JSON object")

    # step 5: exact key set, schema_version, run_id, then entries and the marker's type
    if not _TOP_REQUIRED <= doc.keys() <= _TOP_ALLOWED:
        raise DocumentError(invalid, "the document does not have exactly the documented keys")
    version = doc["schema_version"]
    if type(version) is not int or version != 1:
        raise DocumentError(invalid, "schema_version must be the integer 1")
    echoed = doc["run_id"]
    if not isinstance(echoed, str):
        raise DocumentError(invalid, "run_id must be a string")
    if echoed != run_id:
        raise DocumentError("run_id_mismatch", "the echoed run_id is not this run's")
    ranking = _entries(doc["ranking"], invalid)
    excluded = _entries(doc.get("excluded", []), invalid)
    if "skill_marker" in doc:
        value = doc["skill_marker"]
        if not isinstance(value, str) or _MARKER.fullmatch(value) is None:
            raise DocumentError(invalid, "skill_marker must match the marker grammar")

    # step 6: exactly the given keys, each once
    got = [k for k, _ in ranking] + [k for k, _ in excluded]
    if len(got) != len(given) or set(got) != given_set:
        raise DocumentError("keys_mismatch", "ranking and excluded are not the candidate keys")

    # step 8 (step 7, sanitizing, is applied below to the accepted entries only)
    seen = doc.get("skill_marker")
    if seen != marker:
        raise DocumentError("marker_mismatch", "skill_marker breaks the marker rule")

    def clean(pairs: list[tuple[str, str]]) -> tuple[Entry, ...]:
        return tuple(Entry(k, render.sanitize_line(r, max_chars=MAX_REASON)) for k, r in pairs)

    return Output(clean(ranking), clean(excluded), seen)
