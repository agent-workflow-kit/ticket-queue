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
from ticket_queue.rerank import input_doc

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
        for raw_part in [p for p in pointer.split("/") if p]:
            part = raw_part.replace("~1", "/").replace("~0", "~")  # RFC 6901 unescape
            assert isinstance(target, dict) and part in target, (
                f"unresolvable $ref {node['$ref']}: no {part!r}"
            )
            target = target[part]
        node = target
    return node


def _bounds(node: dict[str, Any]) -> dict[str, Any]:
    return {k: node[k] for k in BOUNDS if k in node}


# The two spellings of the key grammar: stored upper-case, and as typed in config (any case).
KEY_PATTERN = "^[A-Z][A-Z0-9_]*-[0-9]+$"
KEY_INPUT_PATTERN = "^[A-Za-z][A-Za-z0-9_]*-[0-9]+$"
KEY_SPELLINGS = (KEY_PATTERN, KEY_INPUT_PATTERN)


def _looks_like_key(pattern: str) -> bool:
    """A pattern that ends in the key grammar's number tail, bare or anchored.

    The site-qualified ``ref`` ends the same way but is bounded separately (site + 1 + key).
    """
    return re.search(r"-\[0-9\]\+\$?$", pattern) is not None and ":" not in pattern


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
                # _resolve ignores siblings of $ref, so a bound written next to one would never
                # be compared anywhere: forbid it.
                assert not [k for k in BOUNDS if k in node], f"{name}: bound beside $ref {node}"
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
            groups[node["pattern"]][lens].append(f"{fname}{path}")
    assert any("-[0-9]+$" in p for p in groups), "the key grammar was not found"
    bad = {p: {str(k): v[:3] for k, v in g.items()} for p, g in groups.items() if len(g) > 1}
    assert not bad, f"one pattern, different length bounds: {json.dumps(bad, indent=1)}"


def _key_nodes() -> dict[str, dict[str, Any]]:
    """Every string node, inline or behind a ``$ref``, whose pattern looks like a ticket key."""
    docs = _schemas()
    out: dict[str, dict[str, Any]] = {}
    for fname, doc in docs.items():
        for path, raw in _walk(doc):
            node = _resolve(raw, fname, docs)
            if node.get("type") == "string" and _looks_like_key(node.get("pattern", "")):
                out[f"{fname}{path}"] = node
    return out


def test_every_key_node_has_a_known_grammar_and_the_runtime_key_max() -> None:
    nodes = _key_nodes()
    assert len(nodes) > 10, "the key nodes were not found"
    for where, node in nodes.items():
        assert node["pattern"] in KEY_SPELLINGS, f"{where}: {node['pattern']}"
        assert node.get("maxLength") == grammars.KEY_MAX, where
    assert {n["pattern"] for n in nodes.values()} == set(KEY_SPELLINGS)
    named = {f"{f}:{k}" for f, d in _schemas().items() for k in d.get("$defs", {})}
    assert {"defs.json:key", "defs.json:key_input", "config.json:key_input"} <= named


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
    """The first ``{0,N}`` of the pattern, plus the leading character."""
    m = re.search(r"\{0,(\d+)\}", pattern)
    assert m, pattern
    return int(m.group(1)) + 1


def test_site_and_board_patterns_match_the_runtime_limits() -> None:
    docs = _schemas()["defs.json"]["$defs"]
    assert _quoted_max(docs["site_name"]["pattern"]) == grammars.SITE_MAX
    assert _quoted_max(docs["board_name"]["pattern"]) == grammars.BOARD_MAX
    # the site part of the qualified ref carries the same bound
    assert _quoted_max(docs["ref"]["pattern"]) == grammars.SITE_MAX


@pytest.mark.parametrize("text", ["A-1\n", " A-1", "A-1 ", "a-1"])
def test_schema_key_patterns_and_runtime_reject_stray_characters(text: str) -> None:
    # re.fullmatch, not jsonschema's `$`, which a trailing newline would satisfy.
    assert re.fullmatch(KEY_PATTERN, text) is None
    assert input_doc.is_key(text) is False
    if text != "a-1":  # key_input takes any letter case
        assert re.fullmatch(KEY_INPUT_PATTERN, text) is None
        with pytest.raises(ValidationError):
            TypeAdapter(config_model.KeyInput).validate_python(text)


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
    # Non-ASCII letters never match, whatever the length (12 code points here, 128 below).
    with pytest.raises(ValidationError):
        adapter.validate_python("é" * 10 + "-1")
    with pytest.raises(ValidationError):
        adapter.validate_python("A" * 125 + "é-1")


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
