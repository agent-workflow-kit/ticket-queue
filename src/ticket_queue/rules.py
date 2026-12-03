"""Eligibility rules and verdicts (docs/interface.md, Eligibility rules).

Pure functions over a stored ticket, the configured rule settings and a few facts the caller reads
from tables this module does not own (live claim, live skip, pin). There is no clock read in here:
the caller decides "live" with ``is_live(expires_at, now)`` at the command's one ``now``.

Public surface (kept small on purpose; #17-#25 build on it):

- ``RULES`` (the table order), ``HARD``, ``REASONS`` (the closed set of verdict reasons);
- ``RuleInputs`` (settings: ``for_board`` / ``default``), ``StoreFacts`` (claim, skip, pin);
- ``evaluate(ticket, inputs, facts) -> Eligibility``; ``Eligibility.to_json()`` is the ``verdicts``
  object of ``schemas/defs.json``.

Rules are evaluated all at once (``why`` prints every verdict). The exclusion reason is the first
verdict, in table order, that is not a pass: its reason is the rule name for a fail and the rule's
unknown reason for an unknown. Verdict reasons are machine strings from a closed set; no ticket
text is ever put in one.

Reading stored data: a field that is absent from the stored fields was never read; a field named in
``incomplete`` was cut off. Both are *unknown*. A rule with an unknown reason reports ``unknown``;
a rule without one (``status``, ``parent``, ``hidden``) fails closed. ``done`` passes unless the
category is known to be ``done``: the soft ``status`` rule is what excludes a ticket whose category
is unknown (so a tombstone, which has no ``gone_at``, reports ``hidden``; a row that carries both
``hidden_at`` and ``gone_at`` reports ``gone``, the earlier rule).

Query evaluation is not part of eligibility: ``eligible`` is computed here first and then offered
to the query engine as a field, so a row that exhausts the query budget (``too_expensive``) has
already been given its verdicts. The caller that runs a query must let that error abort the command
(never silently drop or keep the row) and may add the ticket key to the message.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from .config_model import Board, Rules
from .hiddenrules import HiddenRules
from .model import StoredTicket

Rule = Literal[
    "done",
    "gone",
    "hidden",
    "claimed",
    "skipped",
    "status",
    "pointed",
    "sprint",
    "unblocked",
    "assignee",
    "parent",
]
Result = Literal["pass", "fail", "unknown"]

RULES: tuple[Rule, ...] = (
    "done",
    "gone",
    "hidden",
    "claimed",
    "skipped",
    "status",
    "pointed",
    "sprint",
    "unblocked",
    "assignee",
    "parent",
)
HARD: frozenset[str] = frozenset({"done", "gone", "hidden", "claimed", "skipped"})
UNKNOWN_REASONS = (
    "estimate_unknown",
    "sprint_unknown",
    "blocked_unknown",
    "assignee_unknown",
    "me_unknown",
)
REASONS: tuple[str, ...] = (*RULES, *UNKNOWN_REASONS)

_TS = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class Verdict:
    result: Result
    reason: str | None  # None for a pass; the rule name for a fail; an unknown reason otherwise
    overridden_by_pin: bool = False


@dataclass(frozen=True)
class RuleInputs:
    """The settings the rules read: one board's, or the built-in defaults."""

    rules: Rules
    parent_allow: tuple[str, ...]
    parent_deny: tuple[str, ...]
    hidden: HiddenRules
    account_id: str | None  # the stored ``whoami`` account of the ticket's site, or None

    @classmethod
    def for_board(cls, board: Board, hidden: HiddenRules, account_id: str | None) -> RuleInputs:
        return cls(
            board.rules, tuple(board.parent_allow), tuple(board.parent_deny), hidden, account_id
        )

    @classmethod
    def default(cls, hidden: HiddenRules, account_id: str | None) -> RuleInputs:
        """For a ticket in no pool (``show``, ``why``, ``claim``): the built-in default rules."""
        return cls(Rules(), (), (), hidden, account_id)


@dataclass(frozen=True)
class StoreFacts:
    """What the store says about the ticket at ``now`` (the caller applies ``is_live``).

    ``pinned`` is true for a live pin only. ``named_claim`` is true when a named claim holds the
    ticket: it overrides the soft rules like a pin does but is not a pin (it is never
    ``pinned_blocked``). The module does not know about the claims, pins or skips tables.
    """

    claimed: bool = False
    skipped: bool = False
    pinned: bool = False
    named_claim: bool = False


@dataclass(frozen=True)
class Eligibility:
    verdicts: dict[Rule, Verdict]
    eligible: bool  # every rule passes (pinned or named claim: every hard rule passes)
    reason: str | None  # first non-pass verdict's reason in table order; None when eligible
    pinned_blocked: bool  # pinned and a hard rule does not pass
    overridden: tuple[Rule, ...]  # non-pass soft rules a pin or named claim overrode

    def to_json(self) -> dict[str, dict[str, Any]]:
        return {
            rule: {
                "result": v.result,
                "reason": v.reason,
                "overridden_by_pin": v.overridden_by_pin,
            }
            for rule, v in self.verdicts.items()
        }


def is_live(expires_at: str | None, now: datetime) -> bool:
    """Whether a claim, pin or skip ending at ``expires_at`` is live at ``now``.

    No end means live until removed. A claim ends at the instant (not live at ``now == end``).
    An unreadable value fails closed: it stays live. ``now`` must be timezone-aware (ValueError).
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if expires_at is None:
        return True
    try:
        end = datetime.strptime(expires_at, _TS).replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return True
    return end > now


_PASS = Verdict("pass", None)


def _fail(rule: str) -> Verdict:
    return Verdict("fail", rule)


def _unknown(reason: str) -> Verdict:
    return Verdict("unknown", reason)


class _View:
    """One stored ticket's fields as the rules read them (wrong shapes read as unknown)."""

    def __init__(self, ticket: StoredTicket) -> None:
        self.fields: Mapping[str, Any] = ticket.fields if isinstance(ticket.fields, dict) else {}
        inc = self.fields.get("incomplete")
        # A present but malformed ``incomplete`` cannot say what was read: everything is unknown.
        self.all_unknown = inc is not None and not isinstance(inc, list)
        self.incomplete: frozenset[str] = (
            frozenset(x for x in inc if isinstance(x, str))
            if isinstance(inc, list)
            else frozenset()
        )

    def known(self, name: str, *also: str) -> bool:
        """Whether ``name`` was read and is not named in ``incomplete`` (nor any ``also``)."""
        return (
            not self.all_unknown
            and name in self.fields
            and name not in self.incomplete
            and not any(a in self.incomplete for a in also)
        )


def _done(v: _View) -> Verdict:
    status = v.fields.get("status")
    # Reads the stored category even when ``incomplete`` names ``status``: a known done stays done.
    if isinstance(status, dict) and status.get("category") == "done":
        return _fail("done")
    return _PASS


def _hidden(t: StoredTicket, v: _View, ri: RuleInputs) -> Verdict:
    return _hidden_by(t, v, ri.hidden)


def _hidden_by(t: StoredTicket, v: _View, hidden: HiddenRules) -> Verdict:
    """The ``hidden`` verdict: the one definition, shared by ``evaluate`` and ``is_hidden``."""
    if t.tombstone:
        return _fail("hidden")
    labels = v.fields.get("labels")
    if not isinstance(labels, list):
        # Labels unreadable: with label patterns configured the writer would have tombstoned the
        # row; a row that slipped through fails closed.
        labels = None
    elif not all(isinstance(x, str) for x in labels):
        labels = None
    if labels is None:
        if hidden.labels:
            return _fail("hidden")
        labels = []
    return _fail("hidden") if hidden.hides(t.key, labels) else _PASS


def is_hidden(ticket: StoredTicket, hidden: HiddenRules) -> bool:
    """Whether the ``hidden`` rule fails for ``ticket`` (a tombstone, or the config hides it)."""
    return _hidden_by(ticket, _View(ticket), hidden).result != "pass"


def _status(v: _View, ri: RuleInputs) -> Verdict:
    allowed = ri.rules.status_category
    if allowed is False:
        return _PASS
    status = v.fields.get("status")
    if v.known("status") and isinstance(status, dict) and status.get("category") in allowed:
        return _PASS
    return _fail("status")


def _pointed(v: _View, ri: RuleInputs) -> Verdict:
    if not ri.rules.pointed:
        return _PASS
    if not v.known("estimate"):
        return _unknown("estimate_unknown")
    return _fail("pointed") if v.fields["estimate"] is None else _PASS


def _sprint(v: _View, ri: RuleInputs) -> Verdict:
    setting = ri.rules.sprint
    if setting is False or setting == "any":
        return _PASS
    sprints = v.fields.get("sprints")
    if not v.known("sprints") or not isinstance(sprints, list):
        return _unknown("sprint_unknown")
    wanted = {"active"} if setting == "open" else {"active", "future"}
    states = [s.get("state") for s in sprints if isinstance(s, dict)]
    if any(isinstance(st, str) and st in wanted for st in states):
        return _PASS
    return _fail("sprint")


def _unblocked(v: _View, ri: RuleInputs) -> Verdict:
    if not ri.rules.unblocked:
        return _PASS
    blocked = v.fields.get("blocked")
    value = blocked.get("value") if isinstance(blocked, dict) else None
    if value is True:
        return _fail("unblocked")  # known blocked, even when the rest was cut off
    if value is False and v.known("blocked"):
        return _PASS
    return _unknown("blocked_unknown")


def _assignee(v: _View, ri: RuleInputs) -> Verdict:
    setting = ri.rules.assignee
    if setting is False or setting == "any":
        return _PASS
    if not v.known("assignee"):
        return _unknown("assignee_unknown")
    who = v.fields["assignee"]
    if who is not None and not isinstance(who, dict):
        return _unknown("assignee_unknown")
    if who is None:
        return _fail("assignee") if setting == "me" else _PASS
    if setting == "none":
        return _fail("assignee")
    if not ri.account_id:
        return _unknown("me_unknown")
    their = who.get("account_id")
    if isinstance(their, str) and their and their == ri.account_id:
        return _PASS
    return _fail("assignee")


def _parent(v: _View, ri: RuleInputs) -> Verdict:
    if not ri.parent_allow and not ri.parent_deny:
        return _PASS
    keys: list[str] = []
    unreadable = False
    for name in ("epic", "parent"):
        value = v.fields.get(name)
        if not v.known(name) or not (value is None or isinstance(value, dict)):
            unreadable = True
        elif value is not None:
            if isinstance(value.get("key"), str):
                keys.append(value["key"])
            else:
                unreadable = True
    if any(k in ri.parent_deny for k in keys):
        return _fail("parent")
    if unreadable:
        return _fail("parent")  # fails closed: the unread link could be a denied or allowed one
    if ri.parent_allow and not any(k in ri.parent_allow for k in keys):
        return _fail("parent")
    return _PASS


def evaluate(ticket: StoredTicket, inputs: RuleInputs, facts: StoreFacts) -> Eligibility:
    """Every rule's verdict for ``ticket``, and the eligibility they add up to."""
    v = _View(ticket)
    # one verdict per rule, computed in the table order
    raw: dict[Rule, Verdict] = {
        "done": _done(v),
        "gone": _fail("gone") if ticket.gone_at is not None else _PASS,
        "hidden": _hidden(ticket, v, inputs),
        "claimed": _fail("claimed") if facts.claimed else _PASS,
        "skipped": _fail("skipped") if facts.skipped else _PASS,
        "status": _status(v, inputs),
        "pointed": _pointed(v, inputs),
        "sprint": _sprint(v, inputs),
        "unblocked": _unblocked(v, inputs),
        "assignee": _assignee(v, inputs),
        "parent": _parent(v, inputs),
    }
    overrides = facts.pinned or facts.named_claim
    verdicts: dict[Rule, Verdict] = {}
    overridden: list[Rule] = []
    for rule in RULES:
        verdict = raw[rule]
        if overrides and rule not in HARD and verdict.result != "pass":
            verdict = Verdict(verdict.result, verdict.reason, True)
            overridden.append(rule)
        verdicts[rule] = verdict
    blocking: list[Rule] = [
        r for r in RULES if raw[r].result != "pass" and not (overrides and r not in HARD)
    ]
    first = raw[blocking[0]] if blocking else None
    return Eligibility(
        verdicts=verdicts,
        eligible=not blocking,
        reason=None if first is None else first.reason,
        pinned_blocked=facts.pinned and any(r in HARD for r in blocking),
        overridden=tuple(overridden),
    )
