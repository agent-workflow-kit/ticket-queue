"""One logical field, one bound: the schemas, the runtime grammars and docs/interface.md agree.

Walks every schema under ``schemas/`` (not the pinned third-party copies), so a new schema is
covered without an edit here. Two kinds of "the same field" are compared: a ``$defs`` entry of the
same name in two files (``config.json`` embeds its own copies of some of ``defs.json``), and
string nodes that carry the same pattern (the key grammar is declared in several places).
"""

from __future__ import annotations

import json
import posixpath
import re
from collections import defaultdict
from typing import Any, get_args

import pytest
from pydantic import TypeAdapter, ValidationError

from tests.helpers import ROOT, SCHEMAS
from ticket_queue import config_model, grammars

# Keywords that bound a value; a difference in any of them is a disagreement. ``description`` and
# friends are prose and never compared.
BOUNDS = (
    "type",
    "pattern",
    "enum",
    "const",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minItems",
    "maxItems",
    "format",
)


def _schemas() -> dict[str, Any]:
    out = {
        str(p.relative_to(SCHEMAS)): json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(SCHEMAS.rglob("*.json"))
    }
    assert out, "no schemas found"
    return out


def _resolve(node: Any, fname: str, docs: dict[str, Any]) -> Any:
    """Follow ``$ref`` (``#/...`` or a path relative to the file) until a non-reference node."""
    seen = 0
    while isinstance(node, dict) and "$ref" in node:
        seen += 1
        assert seen < 20, f"$ref loop at {node}"
        file_part, _, pointer = node["$ref"].partition("#")
        if file_part:
            fname = posixpath.normpath(posixpath.join(posixpath.dirname(fname), file_part))
            assert fname in docs, f"unresolvable $ref {node['$ref']}"
        target = docs[fname]
        for part in [p for p in pointer.split("/") if p]:
            target = target[part]
        node = target
    return node


def _bounds(node: dict[str, Any]) -> dict[str, Any]:
    return {k: node[k] for k in BOUNDS if k in node}


def _normalize(pattern: str) -> str:
    """Make ``[A-Za-z]`` and ``[A-Z]`` compare equal: letter case is not a bound of the grammar."""
    return pattern.replace("A-Za-z", "A-Z")


def _walk(node: Any, path: str = "#"):
    if isinstance(node, dict):
        yield path, node
        for k, v in node.items():
            yield from _walk(v, f"{path}/{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _walk(v, f"{path}/{i}")


def test_every_ref_resolves() -> None:
    docs = _schemas()
    count = 0
    for name, doc in docs.items():
        for _path, node in _walk(doc):
            if "$ref" in node:
                _resolve(node, name, docs)
                count += 1
    assert count > 20


def test_same_named_defs_have_the_same_bounds_in_every_file() -> None:
    docs = _schemas()
    by_name: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for fname, doc in docs.items():
        for def_name, node in doc.get("$defs", {}).items():
            by_name[def_name][fname] = _bounds(_resolve(node, fname, docs))
    shared = {n: v for n, v in by_name.items() if len(v) > 1}
    assert {"key_input", "project_key", "site_name", "board_name", "duration"} <= set(shared)
    bad = {
        n: v
        for n, v in shared.items()
        if len({json.dumps(b, sort_keys=True) for b in v.values()}) > 1
    }
    assert not bad, f"definitions of the same name disagree: {json.dumps(bad, indent=1)}"


def test_string_nodes_with_the_same_pattern_have_the_same_length_bounds() -> None:
    docs = _schemas()
    groups: dict[str, dict[tuple[Any, Any], list[str]]] = defaultdict(lambda: defaultdict(list))
    for fname, doc in docs.items():
        for path, raw in _walk(doc):
            node = _resolve(raw, fname, docs)
            if node.get("type") != "string" or "pattern" not in node:
                continue
            lens = (node.get("minLength"), node.get("maxLength"))
            groups[_normalize(node["pattern"])][lens].append(f"{fname}{path}")
    assert any("-[0-9]+$" in p for p in groups), "the key grammar was not found"
    bad = {p: {str(k): v[:3] for k, v in g.items()} for p, g in groups.items() if len(g) > 1}
    assert not bad, f"one pattern, different length bounds: {json.dumps(bad, indent=1)}"


def _key_defs() -> dict[str, dict[str, Any]]:
    """Every ticket-key typed definition: the key grammar, in either letter case."""
    docs = _schemas()
    out: dict[str, dict[str, Any]] = {}
    for fname, doc in docs.items():
        for def_name, node in doc.get("$defs", {}).items():
            node = _resolve(node, fname, docs)
            if _normalize(node.get("pattern", "")) == "^[A-Z][A-Z0-9_]*-[0-9]+$":
                out[f"{fname}:{def_name}"] = node
    return out


def test_key_definitions_are_bounded_by_the_runtime_key_max() -> None:
    defs = _key_defs()
    assert {"defs.json:key", "defs.json:key_input", "config.json:key_input"} <= set(defs)
    for where, node in defs.items():
        assert node.get("maxLength") == grammars.KEY_MAX, where


def test_site_qualified_ref_bound_is_site_plus_key() -> None:
    ref = _schemas()["defs.json"]["$defs"]["ref"]
    assert ref["maxLength"] == grammars.SITE_MAX + 1 + grammars.KEY_MAX


def test_runtime_key_input_bound_is_the_runtime_key_max() -> None:
    meta = [m for m in get_args(config_model.KeyInput)[1:] if hasattr(m, "max_length")]
    assert [m.max_length for m in meta] == [grammars.KEY_MAX]


def test_docs_state_the_runtime_key_max() -> None:
    text = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
    m = re.search(r"A key matches `[^`]*` \(at most (\d+) characters\)", text)
    assert m, "docs/interface.md no longer states the key length"
    assert int(m.group(1)) == grammars.KEY_MAX


def _quoted_max(pattern: str) -> int:
    m = re.search(r"\{0,(\d+)\}\$$", pattern)
    assert m, pattern
    return int(m.group(1)) + 1


def test_site_and_board_patterns_match_the_runtime_limits() -> None:
    docs = _schemas()["defs.json"]["$defs"]
    assert _quoted_max(docs["site_name"]["pattern"]) == grammars.SITE_MAX
    assert _quoted_max(docs["board_name"]["pattern"]) == grammars.BOARD_MAX


def test_project_key_bound_matches_the_runtime_model() -> None:
    docs = _schemas()
    meta = [m for m in get_args(config_model.ProjectKey)[1:] if hasattr(m, "max_length")]
    assert [m.max_length for m in meta] == [docs["defs.json"]["$defs"]["project_key"]["maxLength"]]


def _key(length: int) -> str:
    return "A" * (length - 2) + "-1"


@pytest.mark.parametrize("length", [63, 64, 65, 127, 128])
def test_runtime_key_input_accepts_up_to_the_max(length: int) -> None:
    assert TypeAdapter(config_model.KeyInput).validate_python(_key(length)) == _key(length)


@pytest.mark.parametrize("length", [129, 130, 1000])
def test_runtime_key_input_rejects_over_the_max(length: int) -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(config_model.KeyInput).validate_python(_key(length))


def test_runtime_key_input_counts_code_points_and_ascii_only() -> None:
    adapter = TypeAdapter(config_model.KeyInput)
    # A full-width letter is a single code point but never matches the ASCII grammar.
    with pytest.raises(ValidationError):
        adapter.validate_python("Ａ" * 10 + "-1")
    # Multi-byte text cannot slip under a length bound by being short in code points.
    with pytest.raises(ValidationError):
        adapter.validate_python("é" * 10 + "-1")


def _board_doc(field: str, key: str) -> dict[str, Any]:
    return {"boards": {"main": {"source": {"query": "q"}, "site": "s", field: [key]}}}


@pytest.mark.parametrize("field", ["prioritized_epics", "parent_allow", "parent_deny"])
@pytest.mark.parametrize("length", [63, 64, 65, 128, 129])
def test_config_schema_and_runtime_agree_on_key_length(field: str, length: int) -> None:
    from jsonschema import Draft202012Validator

    from ticket_queue.config import validate_config
    from ticket_queue.exitcodes import TqError

    raw = _board_doc(field, _key(length))
    schema = json.loads((SCHEMAS / "config.json").read_text(encoding="utf-8"))
    schema_ok = Draft202012Validator(schema).is_valid(raw)
    try:
        validate_config(raw)
        runtime_ok = True
    except TqError:
        runtime_ok = False
    assert schema_ok == runtime_ok == (length <= grammars.KEY_MAX)
