"""The query panel's form and the query line, converted both ways (no Textual).

The form is the conjunction of a few simple conditions plus one ``ORDER BY`` key. ``to_text``
writes it as query text (always a valid query unless a value holds a character the language
refuses, which the parser then reports); ``from_text`` reads text back into a form, or returns
None when the text says more than the form can (``OR``, ``NOT``, ``IN``, numbers, two keys, ...):
the panel then keeps the line as the only editor. Values are quoted with ``''`` and the free-text
pattern escapes ``\\``, ``%`` and ``_``, so no form value can change the shape of the query.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from ..exitcodes import TqError
from ..query import ME, And, BoolField, Cmp, Like, Node, parse

FLAGS = ("mine", "blocked", "claimed", "pinned", "skipped", "overdue")
TEXT_FIELDS = ("project", "status", "assignee", "sprint")  # ``field = 'value'`` (one each)

# The quick presets of the query panel (docs/interface.md, Query language).
PRESETS: dict[str, str] = {"m": "mine", "d": "due < 7d", "b": "blocked", "c": "claimed"}


@dataclass(frozen=True)
class Form:
    text: str = ""  # title, key or label contains
    project: str = ""
    status: str = ""
    assignee: str = ""
    label: str = ""
    sprint: str = ""
    flags: frozenset[str] = frozenset()
    order: str = ""  # an ORDER BY field, or none
    desc: bool = False


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def like_literal(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return _quote(f"%{escaped}%")


def to_text(form: Form) -> str:
    parts: list[str] = []
    if form.text:
        parts.append(f"text LIKE {like_literal(form.text)}")
    for name in TEXT_FIELDS[:3]:
        value = getattr(form, name)
        if value:
            parts.append(f"{name} = {_quote(value)}")
    if form.label:
        parts.append(f"labels = {_quote(form.label)}")
    if form.sprint:
        parts.append(f"sprint = {_quote(form.sprint)}")
    parts.extend(f for f in FLAGS if f in form.flags)
    text = " AND ".join(parts)
    if form.order:
        order = f"ORDER BY {form.order}{' DESC' if form.desc else ''}"
        text = f"{text} {order}" if text else order
    return text


def _unlike(pattern: str) -> str | None:
    """The text a ``%text%`` pattern of ``like_literal`` stands for (None: not such a pattern)."""
    if len(pattern) < 3 or not (pattern.startswith("%") and pattern.endswith("%")):
        return None
    body = pattern[1:-1]
    out: list[str] = []
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "\\":
            if i + 1 >= len(body):
                return None
            out.append(body[i + 1])
            i += 2
            continue
        if ch in "%_":
            return None
        out.append(ch)
        i += 1
    return "".join(out)


def _items(where: Node | None) -> list[Node]:
    if where is None:
        return []
    if isinstance(where, And):
        out: list[Node] = []
        for item in where.items:
            out.extend(_items(item))
        return out
    return [where]


def from_text(text: str) -> Form | None:
    try:
        query = parse(text)
    except TqError:
        return None
    if len(query.order_by) > 1:
        return None
    values: dict[str, str] = {}
    flags: set[str] = set()
    for node in _items(query.where):
        if isinstance(node, BoolField) and node.field in FLAGS:
            flags.add(node.field)
        elif isinstance(node, Cmp) and node.op == "=" and node.value is ME:
            if node.field != "assignee":
                return None
            flags.add("mine")
        elif (
            isinstance(node, Cmp)
            and node.field == "due"
            and node.op == "<"
            and node.value == timedelta(0)
        ):
            flags.add("overdue")
        elif isinstance(node, Cmp) and node.op == "=" and isinstance(node.value, str):
            name = "label" if node.field == "labels" else node.field
            if name not in (*TEXT_FIELDS, "label") or name in values:
                return None
            values[name] = node.value
        elif isinstance(node, Like) and node.field == "text" and not node.negated:
            found = _unlike(node.pattern)
            if found is None or "text" in values:
                return None
            values["text"] = found
        else:
            return None
    order = query.order_by[0] if query.order_by else None
    return Form(
        flags=frozenset(flags),
        order="" if order is None else order.field,
        desc=False if order is None else order.desc,
        **values,
    )
