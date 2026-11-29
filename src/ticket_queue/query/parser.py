"""Recursive-descent parser: ``expr := term (OR term)*`` and so on (docs/interface.md).

Bounds: nesting 20 (each parenthesis and each ``NOT``), 50 conditions, an ``IN`` list of 50, a
``LIKE`` pattern of 64 characters with at most 4 ``%``. Nothing is evaluated here and no query
text reaches anything but the tokenizer. Types are checked here, so the evaluator can trust them.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from ..exitcodes import TqError
from .ast import (
    ME,
    And,
    BoolField,
    Cmp,
    In,
    IsNull,
    Like,
    Node,
    Not,
    Op,
    Or,
    OrderKey,
    Query,
    Value,
    compile_like,
)
from .fields import FIELDS, PERSON_FIELDS, Field, Kind
from .lexer import Token, fail, snippet, tokenize

MAX_NESTING = 20
MAX_CONDITIONS = 50
MAX_IN_LIST = 50
MAX_LIKE_PATTERN = 64
MAX_LIKE_PERCENT = 4
MAX_ORDER_KEYS = 8

_KEYWORDS = frozenset(
    {
        "and",
        "or",
        "not",
        "in",
        "is",
        "null",
        "like",
        "order",
        "by",
        "asc",
        "desc",
        "me",
        "true",
        "false",
    }
)


def parse(text: str) -> Query:
    """Parse query text; ``TqError`` exit 2, reason ``bad_query``, with ``details.position``."""
    return _Parser(tokenize(text)).query()


class _Parser:
    def __init__(self, tokens: list[Token]) -> None:
        self.toks = tokens
        self.i = 0
        self.depth = 0
        self.conditions = 0

    # -- token helpers --
    @property
    def tok(self) -> Token:
        return self.toks[self.i]

    def advance(self) -> Token:
        t = self.toks[self.i]
        if t.kind != "end":
            self.i += 1
        return t

    def is_word(self, *words: str) -> bool:
        return self.tok.kind == "word" and self.tok.value in words

    def expect_word(self, word: str) -> None:
        if not self.is_word(word):
            self.unexpected(f"expected {word.upper()}")
        self.advance()

    def unexpected(self, expected: str) -> None:
        t = self.tok
        if t.kind == "end":
            fail(f"{expected}, found the end of the query", t.pos)
        shown = snippet(str(t.value)) if t.kind in ("word", "op") else t.kind
        fail(f"{expected}, found '{shown}' at position {t.pos}", t.pos)

    # -- grammar --
    def query(self) -> Query:
        where: Node | None = None
        if self.tok.kind != "end" and not self.is_word("order"):
            where = self.or_expr()
        order_by: tuple[OrderKey, ...] = ()
        if self.is_word("order"):
            order_by = self.order_by()
        if self.tok.kind != "end":
            self.unexpected("expected AND, OR or the end of the query")
        return Query(where, order_by)

    def order_by(self) -> tuple[OrderKey, ...]:
        """``ORDER BY key [ASC|DESC] (',' key [ASC|DESC])*``: at most 8 keys, none repeated."""
        self.advance()
        self.expect_word("by")
        keys: list[OrderKey] = []
        while True:
            t = self.tok
            if t.kind != "word":
                self.unexpected("expected a sort key")
            name = str(t.value)
            field = FIELDS.get(name)
            if field is None:
                raise TqError(
                    "invalid_argument",
                    f"'{snippet(name)}' is not a field (position {t.pos})",
                    reason="unknown_field",
                    details={"position": t.pos},
                )
            if len(keys) >= MAX_ORDER_KEYS:
                fail(f"ORDER BY takes at most {MAX_ORDER_KEYS} keys", t.pos)
            if not field.orderable:
                fail(f"ORDER BY cannot sort by '{field.name}'", t.pos)
            if any(k.field == name for k in keys):
                fail(f"ORDER BY names '{name}' twice", t.pos)
            self.advance()
            desc = False
            if self.is_word("asc", "desc"):
                desc = self.advance().value == "desc"
            keys.append(OrderKey(name, desc))
            if self.tok.kind != ",":
                return tuple(keys)
            self.advance()

    def or_expr(self) -> Node:
        items = [self.and_expr()]
        while self.is_word("or"):
            self.advance()
            items.append(self.and_expr())
        return items[0] if len(items) == 1 else Or(tuple(items))

    def and_expr(self) -> Node:
        items = [self.factor()]
        while self.is_word("and"):
            self.advance()
            items.append(self.factor())
        return items[0] if len(items) == 1 else And(tuple(items))

    def enter(self) -> None:
        self.depth += 1
        if self.depth > MAX_NESTING:
            fail(f"nesting is deeper than {MAX_NESTING}", self.tok.pos)

    def factor(self) -> Node:
        t = self.tok
        if t.kind == "word" and t.value == "not":
            self.advance()
            self.enter()
            node = Not(self.factor())
            self.depth -= 1
            return node
        if t.kind == "(":
            self.advance()
            self.enter()
            node = self.or_expr()
            if self.tok.kind != ")":
                self.unexpected("expected ')'")
            self.advance()
            self.depth -= 1
            return node
        return self.condition()

    def count(self, pos: int) -> None:
        self.conditions += 1
        if self.conditions > MAX_CONDITIONS:
            fail(f"more than {MAX_CONDITIONS} conditions", pos)

    # -- conditions --
    def condition(self) -> Node:
        t = self.tok
        if t.kind != "word":
            self.unexpected("expected a field")
        name = str(t.value)
        field = FIELDS.get(name)
        if field is None:
            if name in _KEYWORDS:
                self.unexpected("expected a field")
            fail(f"unknown word '{snippet(name)}' at position {t.pos}", t.pos)
        self.count(t.pos)
        self.advance()
        nxt = self.tok
        if nxt.kind == "op":
            return self.compare(field, t.pos)
        if nxt.kind == "word":
            if nxt.value == "in":
                self.advance()
                return self.in_list(field, False, nxt.pos)
            if nxt.value == "like":
                self.advance()
                return self.like(field, False, nxt.pos)
            if nxt.value == "is":
                self.advance()
                return self.is_null(field, nxt.pos)
            if nxt.value == "not":
                self.advance()
                if self.is_word("in"):
                    self.advance()
                    return self.in_list(field, True, nxt.pos)
                if self.is_word("like"):
                    self.advance()
                    return self.like(field, True, nxt.pos)
                self.unexpected("expected IN or LIKE after NOT")
        if field.kind is Kind.BOOL:
            return self.bool_node(field, True)
        self.unexpected(f"expected an operator after '{field.name}'")
        raise AssertionError  # unreachable: unexpected() raises

    def bool_node(self, field: Field, truth: bool) -> Node:
        node: Node
        if field.name == "mine":
            node = Cmp("assignee", "=", ME)
        elif field.name == "overdue":
            node = Cmp("due", "<", timedelta(0))
        else:
            node = BoolField(field.name)
        return node if truth else Not(node)

    def compare(self, field: Field, pos: int) -> Node:
        op_tok = self.advance()
        op: Op = op_tok.value  # type: ignore[assignment]
        value, vpos = self.value()
        self.check_value(field, value, vpos, relational=op not in ("=", "!="))
        if field.kind is Kind.BOOL:
            assert isinstance(value, bool)
            return self.bool_node(field, value if op == "=" else not value)
        return Cmp(field.name, op, value)

    def value(self) -> tuple[Value, int]:
        t = self.advance()
        if t.kind in ("string", "number", "duration"):
            assert isinstance(t.value, str | Decimal | timedelta)
            return t.value, t.pos
        if t.kind == "word":
            if t.value == "me":
                return ME, t.pos
            if t.value in ("true", "false"):
                return t.value == "true", t.pos
            fail(
                f"expected a value, found the word '{snippet(str(t.value))}' at position {t.pos}",
                t.pos,
            )
        if t.kind == "end":
            fail("expected a value, found the end of the query", t.pos)
        fail(f"expected a value at position {t.pos}", t.pos)

    def check_value(self, field: Field, value: Value, pos: int, *, relational: bool) -> None:
        kind = field.kind
        if kind is Kind.FREE_TEXT:
            fail("the field 'text' supports only LIKE", pos)
        if relational and kind not in (Kind.NUMBER, Kind.DURATION):
            fail(f"'{field.name}' cannot be compared with <, <=, > or >=", pos)
        ok: bool
        if kind is Kind.TEXT:
            ok = isinstance(value, str) or (value is ME and field.name in PERSON_FIELDS)
        elif kind is Kind.SET:
            ok = isinstance(value, str)
        elif kind is Kind.NUMBER:
            ok = isinstance(value, Decimal)
        elif kind is Kind.DURATION:
            if isinstance(value, Decimal):
                fail(
                    f"a number cannot be compared with the duration '{field.name}'; "
                    "add a unit such as 7d",
                    pos,
                )
            ok = isinstance(value, timedelta)
        else:
            ok = isinstance(value, bool)
        if not ok:
            fail(f"the value does not fit the {kind.value} field '{field.name}'", pos)

    def in_list(self, field: Field, negated: bool, pos: int) -> Node:
        if field.kind in (Kind.BOOL, Kind.FREE_TEXT):
            fail(f"'{field.name}' does not support IN", pos)
        if self.tok.kind != "(":
            self.unexpected("expected '(' after IN")
        self.advance()
        values: list[Value] = []
        while True:
            value, vpos = self.value()
            self.check_value(field, value, vpos, relational=False)
            values.append(value)
            if len(values) > MAX_IN_LIST:
                fail(f"an IN list holds at most {MAX_IN_LIST} entries", vpos)
            if self.tok.kind == ",":
                self.advance()
                continue
            break
        if self.tok.kind != ")":
            self.unexpected("expected ',' or ')'")
        self.advance()
        return In(field.name, tuple(values), negated)

    def like(self, field: Field, negated: bool, pos: int) -> Node:
        if field.kind in (Kind.NUMBER, Kind.DURATION, Kind.BOOL):
            fail(f"'{field.name}' does not support LIKE", pos)
        t = self.advance()
        if t.kind != "string":
            fail(f"LIKE needs a quoted pattern at position {t.pos}", t.pos)
        pattern = str(t.value)
        if len(pattern) > MAX_LIKE_PATTERN:
            fail(f"a LIKE pattern is longer than {MAX_LIKE_PATTERN} characters", t.pos)
        try:
            tokens = compile_like(pattern)
        except ValueError as e:
            fail(f"{e} (position {t.pos})", t.pos)
        if sum(1 for kind, _ in tokens if kind == "many") > MAX_LIKE_PERCENT:
            fail(f"a LIKE pattern holds at most {MAX_LIKE_PERCENT} '%'", t.pos)
        return Like(field.name, pattern, tokens, negated)

    def is_null(self, field: Field, pos: int) -> Node:
        if field.kind is Kind.FREE_TEXT or field.derived:
            fail(f"'{field.name}' does not support IS NULL", pos)
        negated = False
        if self.is_word("not"):
            self.advance()
            negated = True
        self.expect_word("null")
        return IsNull(field.name, negated)
