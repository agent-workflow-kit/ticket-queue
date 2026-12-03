"""The query of ``list`` (and later ``next``): its text, the default query and the evaluation.

``compile_query`` reads ``--query`` / ``--query-file``, parses it, and joins ``browse.query`` when
``--default-query`` is given (an invalid default query is a warning and is not applied). The
evaluation runs over ``readview`` rows through the accessor of ``ticketfields``; a row that
exhausts the query budget aborts the command with the ticket's key added to the message (never
silently dropped or kept).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from . import inputfile, render
from .cli import Context
from .exitcodes import TqError
from .ordering import Ranked, sort_ranked
from .query import OrderKey, Query, evaluate, order_by_allowed, parse
from .query import join as join_queries
from .query.lexer import tokenize
from .readview import View
from .ticketfields import ClaimFacts, StoredTicketFields, fields_for


@dataclass(frozen=True)
class Compiled:
    query: Query
    text: str | None  # the effective query text that was applied (default and user, joined)
    warnings: list[dict[str, Any]] = field(default_factory=list)


def _user_text(ctx: Context) -> str | None:
    args = ctx.args
    if args.query_file is not None:
        return inputfile.read_text_file(
            args.query_file, cap=inputfile.QUERY_CAP, what="--query-file"
        )
    return args.query  # type: ignore[no-any-return]


def _split(text: str) -> tuple[str, str]:
    """The WHERE part and the ORDER BY part of parsed query text (either may be empty)."""
    for tok in tokenize(text):
        if tok.kind == "word" and tok.value == "order":
            return text[: tok.pos].strip(), text[tok.pos :].strip()
    return text.strip(), ""


def _has_order_by(text: str) -> bool:
    """Whether the text has the keywords ORDER BY outside string literals."""
    toks = tokenize(text)
    return any(
        t.kind == "word" and t.value == "order" and nxt.kind == "word" and nxt.value == "by"
        for t, nxt in zip(toks, toks[1:], strict=False)
    )


def effective_text(default_text: str | None, user_text: str | None) -> str | None:
    """The text of the query as applied: both filters ANDed, the user's ORDER BY winning."""
    parts = [_split(t) for t in (default_text, user_text) if t is not None]
    if not parts:
        return None
    filters = [f"({w})" if len(parts) > 1 else w for w, _ in parts if w]
    order = next((o for _, o in reversed(parts) if o), "")
    return " ".join(x for x in (" AND ".join(filters), order) if x)


def _warn_default(message: str) -> dict[str, Any]:
    return {
        "code": "browse_query_invalid",
        "message": render.sanitize_line(message, max_chars=1000),
    }


def compile_query(ctx: Context, *, filters_only: bool = False) -> Compiled:
    """The query of the command; ``filters_only`` (``next``) refuses a user ORDER BY and drops the
    default query's (``browse_query_invalid`` warning, the filter still applies)."""
    user_text = _user_text(ctx)
    if filters_only and user_text is not None and _has_order_by(user_text):
        order_by_allowed(Query(None, (OrderKey("position"),)))  # the one refusal, worded once
    user = None if user_text is None else parse(user_text)
    default_text = ctx.cfg.browse.query
    warnings: list[dict[str, Any]] = []
    default = None
    if ctx.args.default_query and default_text is not None:
        try:
            default = parse(default_text)
        except TqError as exc:
            warnings.append(_warn_default(f"browse.query was not applied: {exc.message}"))
        else:
            if filters_only and default.order_by:
                warnings.append(
                    _warn_default(
                        "browse.query has an ORDER BY: it was dropped, the filter applies"
                    )
                )
                default = Query(default.where)
    if default is not None and user is not None:
        query = join_queries(default, user)
    else:
        query = default or user or Query(None)
    text = effective_text(default_text if default is not None else None, user_text)
    return Compiled(query, text, warnings)


def accessor(view: View, r: Ranked) -> StoredTicketFields:
    j = view.of(r)
    claim = None if j.claim is None else ClaimFacts(j.claim.holder, j.claim.labels)
    return fields_for(
        r,
        now=view.now,
        account_id=j.account_id,
        claim=claim,
        skipped=j.skip is not None,
        failures=j.failures,
    )


def partition(view: View, items: Iterable[Ranked], compiled: Compiled) -> tuple[list[Ranked], int]:
    """The items the query is true for (in the given order) and how many it leaves unknown."""
    if compiled.query.where is None:  # no condition: every item is kept (no accessor is built)
        return list(items), 0
    kept: list[Ranked] = []
    unknown = 0
    for r in items:
        try:
            verdict = evaluate(compiled.query, accessor(view, r))
        except TqError as exc:
            if exc.reason != "too_expensive":
                raise
            key = r.candidate.ticket.key
            raise TqError(
                exc.code, f"{exc.message} (ticket {key})", reason=exc.reason, details=exc.details
            ) from None
        if verdict is True:
            kept.append(r)
        elif verdict is None:
            unknown += 1
    return kept, unknown


def apply(view: View, items: Iterable[Ranked], compiled: Compiled) -> list[Ranked]:
    """The items the query keeps, in the order it asks for."""
    kept, _ = partition(view, items, compiled)
    return sort_ranked(kept, compiled.query, fields=lambda r: accessor(view, r))
