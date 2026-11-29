"""The query engine's ``TicketFields`` accessor over a stored ticket (``query/accessor.py``).

``StoredTicketFields(ticket, facts, now=...)`` answers ``get(field)`` for every name of
``query.FIELDS`` and ``is_me(field)``, reading the ticket's stored fields plus the facts joined
from outside the row (``JoinedFacts``: owner board, eligibility, effective score, position, live
claim, pin, skip, re-rank position, failures, the site's account id). ``fields_for`` builds one
from a ``Ranked`` candidate. No clock read, no store: ``now`` is the command's one instant (aware,
ValueError otherwise); its UTC date is "today".

Which fields come from where:

- Identity (always known): ``key``, ``project`` (the key up to its last ``-`` when a number
  follows, else known absent).
- Ticket content, read from the stored fields: ``title``, ``status`` (name), ``category``,
  ``type`` (name), ``priority`` (name), ``assignee`` and ``reporter`` (display name), ``epic`` and
  ``parent`` (key), ``sprint`` (names), ``labels``, ``estimate``, ``age`` (``now - created``),
  ``updated`` (``now - updated``), ``due`` (whole days to ``due_date``, by UTC dates), ``pointed``,
  ``blocked`` (the raw fields with the rules' unknown cases, as in ``rules.py``), ``mine``,
  ``overdue`` (computed as the parser's rewrites would; the engine never asks for them).
- Joined (never from the row): ``board``, ``eligible``, ``score`` (the effective score),
  ``position``,
  ``rerank_position``, ``failures``, ``claimed``, ``holder``, ``claim_label`` (``k=v``), ``pinned``,
  ``skipped``.

Unknown versus known absent. A content field is ``UNKNOWN`` when the row is a tombstone or degraded
(it has no readable content), when it was never read or is named in ``incomplete``, and when the
stored value has a shape ticketctl never produces (a wrong type never reaches the evaluator, which
would raise ``TypeError``). A null that ticketctl does produce is known absent (``None``): no
priority, assignee, epic, parent or due date, an empty ``sprints`` or ``labels``, a null
``estimate``. A null ``created`` or ``updated`` is ``UNKNOWN`` (as in scoring). A non-finite or
non-numeric ``estimate`` is ``UNKNOWN``. The joined facts are known for every row, a tombstone
included (``eligible`` is never unknown); ``position`` is None for an ineligible ticket and for
one in
no pool, ``board`` None for a ticket in no pool.

Text is returned as stored (the engine compares its first 512 characters); nothing here prints.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from .model import StoredTicket
from .ordering import Ranked
from .query import FIELDS, UNKNOWN, Unknown
from .scoring import FieldsView, estimate_of, parse_date, parse_ts

_MAX_ITEMS = 10_000  # a stored list is read up to this many elements; a longer one is unknown


@dataclass(frozen=True)
class ClaimFacts:
    """A live claim: its holder and labels as ``k=v`` strings."""

    holder: str | None
    labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class JoinedFacts:
    """What the store, the config and the order say about the ticket (not in its row)."""

    board: str | None
    eligible: bool
    score: Decimal | None  # the effective score
    position: int | None
    account_id: str | None  # the stored account of the ticket's site
    claim: ClaimFacts | None = None  # a live claim
    pinned: bool = False
    skipped: bool = False
    rerank_position: int | None = None
    failures: int = 0


Value = object | Unknown


class StoredTicketFields:
    def __init__(self, ticket: StoredTicket, facts: JoinedFacts, *, now: datetime) -> None:
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        self.ticket = ticket
        self.facts = facts
        self.now = now.astimezone(UTC)
        self.today: date = self.now.date()
        self.f = FieldsView(ticket)
        self._getters: dict[str, Callable[[], Value]] = {
            "key": lambda: ticket.key,
            "project": self._project,
            "title": lambda: self._text("title"),
            "status": lambda: self._inner("status", "name"),
            "category": lambda: self._inner("status", "category"),
            "type": lambda: self._inner("type", "name"),
            "priority": lambda: self._inner("priority", "name", nullable=True),
            "assignee": lambda: self._inner("assignee", "display_name", nullable=True),
            "reporter": lambda: self._inner("reporter", "display_name", nullable=True),
            "epic": lambda: self._inner("epic", "key", nullable=True),
            "parent": lambda: self._inner("parent", "key", nullable=True),
            "sprint": self._sprint,
            "labels": self._labels,
            "text": lambda: UNKNOWN,  # LIKE reads title, key and labels; never asked for itself
            "estimate": self._estimate,
            "age": lambda: self._since("created"),
            "updated": lambda: self._since("updated"),
            "due": self._due,
            "pointed": self._pointed,
            "blocked": self._blocked,
            "mine": self._mine,
            "overdue": self._overdue,
            "board": lambda: facts.board,
            "score": lambda: facts.score,
            "position": lambda: facts.position,
            "rerank_position": lambda: facts.rerank_position,
            "failures": lambda: facts.failures,
            "eligible": lambda: facts.eligible,
            "claimed": lambda: facts.claim is not None,
            "holder": lambda: None if facts.claim is None else facts.claim.holder,
            "claim_label": lambda: frozenset(facts.claim.labels) if facts.claim else frozenset(),
            "pinned": lambda: facts.pinned,
            "skipped": lambda: facts.skipped,
        }
        missing = set(FIELDS) - set(self._getters)
        if missing:  # a new query field without an answer here is a bug caught at once
            raise AssertionError(f"no accessor for {sorted(missing)}")

    # -- the protocol ------------------------------------------------------------------------

    def get(self, field: str) -> object:
        return self._getters[field]()  # KeyError for a name that is not a query field

    def is_me(self, field: str) -> bool | None:
        if field not in ("assignee", "reporter") or not self.facts.account_id:
            return None
        if not self.f.known(field):
            return None
        who = self.f.get(field)
        if who is None:
            return False
        if not isinstance(who, dict):
            return None
        theirs = who.get("account_id")
        return isinstance(theirs, str) and theirs == self.facts.account_id

    # -- content -----------------------------------------------------------------------------

    def _project(self) -> str | None:
        project, sep, number = self.ticket.key.rpartition("-")
        return project if sep and project and number.isascii() and number.isdigit() else None

    def _text(self, name: str) -> Value:
        if not self.f.known(name):
            return UNKNOWN
        value = self.f.get(name)
        return value if isinstance(value, str) else UNKNOWN

    def _inner(self, name: str, inner: str, *, nullable: bool = False) -> Value:
        if not self.f.known(name):
            return UNKNOWN
        value = self.f.get(name)
        if value is None and nullable:
            return None
        text = value.get(inner) if isinstance(value, dict) else None
        return text if isinstance(text, str) else UNKNOWN

    def _strings(self, name: str, inner: str | None) -> Value:
        if not self.f.known(name):
            return UNKNOWN
        items = self.f.get(name)
        if not isinstance(items, list) or len(items) > _MAX_ITEMS:
            return UNKNOWN
        out: set[str] = set()
        for item in items:
            text = item if inner is None else item.get(inner) if isinstance(item, dict) else None
            if not isinstance(text, str):
                return UNKNOWN
            out.add(text)
        return frozenset(out)

    def _sprint(self) -> Value:
        return self._strings("sprints", "name")

    def _labels(self) -> Value:
        return self._strings("labels", None)

    def _estimate(self) -> Value:
        if not self.f.known("estimate"):
            return UNKNOWN
        raw = self.f.get("estimate")
        if raw is None:
            return None
        exact = estimate_of(self.f)
        if exact is None:
            return UNKNOWN
        return raw if isinstance(raw, int) else Decimal(repr(raw))

    def _since(self, name: str) -> Value:
        if not self.f.known(name):
            return UNKNOWN
        moment = parse_ts(self.f.get(name))
        return UNKNOWN if moment is None else self.now - moment

    def _due(self) -> Value:
        if not self.f.known("due_date"):
            return UNKNOWN
        raw = self.f.get("due_date")
        if raw is None:
            return None
        due = parse_date(raw)
        return UNKNOWN if due is None else timedelta(days=(due - self.today).days)

    def _pointed(self) -> Value:
        if not self.f.known("estimate"):
            return UNKNOWN
        return self.f.get("estimate") is not None

    def _blocked(self) -> Value:
        blocked = self.f.get("blocked")
        value = blocked.get("value") if isinstance(blocked, dict) else None
        if value is True:
            return True  # known blocked, even when the rest was cut off
        if value is False and self.f.known("blocked"):
            return False
        return UNKNOWN

    def _mine(self) -> Value:
        who = self.is_me("assignee")
        return UNKNOWN if who is None else who

    def _overdue(self) -> Value:
        due: Any = self._due()
        if due is UNKNOWN:
            return UNKNOWN
        return False if due is None else due < timedelta(0)


def fields_for(
    ranked: Ranked,
    *,
    now: datetime,
    account_id: str | None,
    claim: ClaimFacts | None = None,
    skipped: bool = False,
    rerank_position: int | None = None,
    failures: int = 0,
) -> StoredTicketFields:
    """The accessor of a ranked candidate: its owner board, eligibility, effective score, position
    and pin come from ``ranked``; the claim, skip, re-rank and failure facts from the caller."""
    c = ranked.candidate
    facts = JoinedFacts(
        board=c.board,
        eligible=c.eligibility.eligible,
        score=c.effective,
        position=ranked.position,
        account_id=account_id,
        claim=claim,
        pinned=c.pin_index is not None,
        skipped=skipped,
        rerank_position=rerank_position,
        failures=failures,
    )
    return StoredTicketFields(c.ticket, facts, now=now)
