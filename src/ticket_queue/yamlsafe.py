"""The hardened YAML loader (interface.md, Trust boundary).

The text is scanned as an event stream first and only then built into Python objects. The scan
refuses an anchor, an alias, any tag other than the YAML core ones, a scalar key ``<<``, a
duplicate mapping key, a key that is not a string, more than one document and nesting deeper than
20. The resolver is the YAML 1.2 core schema: a scalar resolves to str, int, float, bool or null
and nothing else (no ``.nan``, ``.inf``, timestamps, binary, sets, sexagesimal numbers or
``yes``/``no`` booleans). Messages carry a line and column but never the text, so hostile content
is not echoed.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import yaml
from yaml.events import (
    AliasEvent,
    CollectionEndEvent,
    CollectionStartEvent,
    DocumentStartEvent,
    Event,
    MappingStartEvent,
    NodeEvent,
    ScalarEvent,
)
from yaml.nodes import Node, ScalarNode

MAX_DEPTH = 20
INT_LIMIT = 2**63  # an integer must be smaller in absolute value, whatever its radix
_LINE_BREAKS = re.compile("[\u0085\u2028\u2029]")  # YAML line breaks no other reader agrees on
_STR = "tag:yaml.org,2002:str"
_CORE_TAGS = frozenset(
    f"tag:yaml.org,2002:{name}" for name in ("str", "int", "float", "bool", "null", "map", "seq")
)
_NONFINITE = re.compile(r"[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)")


class YamlRefused(ValueError):
    """The text is not acceptable config YAML; the message never contains the text."""


def _where(event: Event) -> str:
    mark = event.start_mark
    return f"line {mark.line + 1}, column {mark.column + 1}" if mark is not None else "unknown line"


class _CoreLoader(yaml.SafeLoader):
    """SafeLoader with the YAML 1.2 core-schema scalar resolution."""

    yaml_implicit_resolvers: dict[Any, Any] = {}  # not the inherited YAML 1.1 table

    def construct_core_int(self, node: Node) -> int:
        value = str(self.construct_scalar(node))  # type: ignore[arg-type]
        sign = -1 if value.startswith("-") else 1
        digits = value.lstrip("+-")
        if digits.startswith("0o"):
            radix, body = 8, digits[2:]
        elif digits.startswith("0x"):
            radix, body = 16, digits[2:]
        else:
            radix, body = 10, digits
        if len(body.lstrip("0")) > 40:  # far past INT_LIMIT in any radix; do not build the number
            raise YamlRefused("an integer outside the 64-bit range is not allowed")
        number = int(body, radix)
        if number >= INT_LIMIT:
            raise YamlRefused("an integer outside the 64-bit range is not allowed")
        return sign * number


_RESOLVERS = (
    ("bool", r"(?:true|True|TRUE|false|False|FALSE)", "tTfF"),
    ("int", r"(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)", "-+0123456789"),
    ("float", r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?", "-+.0123456789"),
    ("null", r"(?:~|null|Null|NULL|)", "~nN"),
)
for _name, _pattern, _first in _RESOLVERS:
    _CoreLoader.add_implicit_resolver(
        f"tag:yaml.org,2002:{_name}",
        re.compile(f"^{_pattern}$"),
        [*_first, ""] if _name == "null" else list(_first),
    )
_CoreLoader.add_constructor("tag:yaml.org,2002:int", _CoreLoader.construct_core_int)
# What each explicit core tag accepts: exactly what the implicit resolver would have resolved.
_TAG_GRAMMAR = {
    f"tag:yaml.org,2002:{name}": re.compile(f"(?:{pattern})")
    for name, pattern, _first in _RESOLVERS
}


@dataclass
class _Open:
    """One open collection during the scan."""

    is_map: bool
    expect_key: bool = True
    keys: set[str] = field(default_factory=set)


def _scan(events: Iterator[Event], resolver: _CoreLoader) -> None:
    stack: list[_Open] = []
    documents = 0
    for event in events:
        if isinstance(event, DocumentStartEvent):
            documents += 1
            if documents > 1:
                raise YamlRefused(f"more than one YAML document ({_where(event)})")
            continue
        if isinstance(event, AliasEvent):
            raise YamlRefused(f"an alias is not allowed ({_where(event)})")
        if isinstance(event, CollectionEndEvent):
            stack.pop()
            if stack and stack[-1].is_map:
                stack[-1].expect_key = True
            continue
        if not isinstance(event, (ScalarEvent, CollectionStartEvent)):
            continue
        if isinstance(event, NodeEvent) and event.anchor is not None:
            raise YamlRefused(f"an anchor is not allowed ({_where(event)})")
        if event.tag is not None and event.tag not in _CORE_TAGS:
            raise YamlRefused(f"a YAML tag is not allowed ({_where(event)})")
        parent = stack[-1] if stack else None
        at_key = parent is not None and parent.is_map and parent.expect_key
        if isinstance(event, ScalarEvent):
            _check_scalar(event, resolver, parent if at_key else None)
            if parent is not None and parent.is_map:
                parent.expect_key = not at_key  # a key is followed by its value
            continue
        if at_key:
            raise YamlRefused(f"a mapping key must be a string ({_where(event)})")
        if parent is not None and parent.is_map:
            parent.expect_key = False
        stack.append(_Open(is_map=isinstance(event, MappingStartEvent)))
        if len(stack) > MAX_DEPTH:
            raise YamlRefused(f"nesting deeper than {MAX_DEPTH} ({_where(event)})")


def _check_scalar(event: ScalarEvent, resolver: _CoreLoader, key_of: _Open | None) -> None:
    grammar = _TAG_GRAMMAR.get(event.tag or "")
    if grammar is not None and not grammar.fullmatch(event.value):
        raise YamlRefused(f"a tagged value does not match its type ({_where(event)})")
    if event.tag is None and event.style is None and _NONFINITE.fullmatch(event.value):
        raise YamlRefused(f".nan and .inf are not allowed ({_where(event)})")
    if key_of is None:
        return
    resolved = event.tag or resolver.resolve(ScalarNode, event.value, event.implicit)
    if resolved != _STR:
        raise YamlRefused(f"a mapping key must be a string; quote it ({_where(event)})")
    if event.value == "<<":
        raise YamlRefused(f"a '<<' merge key is not allowed ({_where(event)})")
    if event.value in key_of.keys:
        raise YamlRefused(f"duplicate mapping key ({_where(event)})")
    key_of.keys.add(event.value)


def _check_values(value: Any) -> None:
    """Refuse a float that is not finite (``1e999``); the walk is shallow by the depth cap."""
    if isinstance(value, float) and not math.isfinite(value):
        raise YamlRefused("a number outside the float range is not allowed")
    if isinstance(value, dict):
        for item in value.values():
            _check_values(item)
    elif isinstance(value, list):
        for item in value:
            _check_values(item)


def load_yaml(text: str) -> Any:
    """Load one YAML document under the rules above; an empty document is ``None``.

    Every failure is a ``YamlRefused`` (a ``ValueError``): parser errors, ``RecursionError`` and
    the like are mapped here so a caller has one exception to translate.
    """
    if _LINE_BREAKS.search(text):
        raise YamlRefused("a Unicode line separator is not allowed")
    try:
        _scan(yaml.parse(text, Loader=_CoreLoader), _CoreLoader(""))
        loader = _CoreLoader(text)
        try:
            doc = loader.get_single_data()
        finally:
            loader.dispose()
        _check_values(doc)
        return doc
    except YamlRefused:
        raise
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark or exc.context_mark
        where = f" (line {mark.line + 1}, column {mark.column + 1})" if mark is not None else ""
        raise YamlRefused(f"the YAML is malformed{where}") from None
    except Exception:  # noqa: BLE001 - any other parser failure must not escape or echo text
        raise YamlRefused("the YAML is malformed or not acceptable") from None
