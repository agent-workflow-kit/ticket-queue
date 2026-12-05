"""The evaluated pools the read commands print (``list``, ``show``, ``boards`` counts; issue #23).

``load`` reads, inside the caller's one read transaction, every stored ticket that a selected board
owns (plus any extra keys, a ticket in no pool for ``show``), joins the claim, pin, skip, failure
and account rows, evaluates the rules and the deterministic score with the owner board's settings,
and returns the ``ordering.rank`` of them. Nothing is written: a claim, pin or skip past its end is
simply not live (``rules.is_live`` at the command's one ``now``).

Ownership is computed when read: the first enabled board, in config order, with a member row.
Member rows of an excluded or removed board are ignored. A ticket the ``hidden`` rule fails (a
tombstone, or a row the current config hides) is never part of a view: it is not printed and not
counted; ``View.hidden`` names the extra keys that were dropped so ``show`` can refuse them.

A pin is "pinned" (``StoreFacts.pinned``, the pin tier, the query field) only when it is live and
an enabled board owns the ticket; a live pin of a ticket in no pool is dormant, reported by the
pin object (``manual._pin_object``) and nothing else (coordinator decision of the #22 review).

A board's stored, unexpired re-rank result (``rerank.apply``; only when the re-rank is enabled for
the board) sets ``Candidate.effective_score`` and ``rerank_index`` of the tickets it covers before
the order is computed, so ``list``, ``show``, ``why``, ``next`` and ``claim`` all see one order.
``load(..., rerank=False)`` is the deterministic view a re-rank run selects its candidates from.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from typing import Any

from . import accounts, model
from .cli import Context
from .exitcodes import TqError
from .hiddenrows import hidden_among
from .hiddenrules import HiddenRules
from .ordering import Candidate, Ranked, make_candidate, rank_head, rank_tail
from .rerank import apply as rerank_apply
from .rerank import results as rerank_results
from .rules import RuleInputs, StoreFacts, is_live
from .scoring import ScoreSettings

Ident = tuple[str, str]


@dataclass(frozen=True)
class ClaimRow:
    claimed_key: str | None
    holder: str | None
    labels: tuple[str, ...]  # ``k=v`` strings
    claimed_at: str
    renewed_at: str
    expires_at: str
    ttl_s: int


@dataclass(frozen=True)
class PinRow:
    position: int  # 1-based rank among the live pins, by stored ``pin_position``
    created_at: str
    expires_at: str | None


@dataclass(frozen=True)
class SkipRow:
    source: str
    reason: str | None
    until: str | None
    created_at: str


@dataclass(frozen=True)
class Joined:
    """What the store says about one ticket outside its row (live rows only)."""

    claim: ClaimRow | None
    pin: PinRow | None
    skip: SkipRow | None
    failures: int
    account_id: str | None


@dataclass(frozen=True)
class BoardRerank:
    """A board's stored result as this view applied it (only for a board the re-rank is on for)."""

    stored: rerank_results.Stored
    refs: dict[Ident, rerank_apply.Ref]
    covered: int  # tickets of the loaded set the result applied to


@dataclass
class View:
    """The loaded set, ordered.

    ``head`` is the candidates (the tickets that have a ``position``) in their order; ``rest`` is
    every other ticket of the set, not yet sorted. Both orders need scores (the candidates' for the
    head, every ticket's deterministic score for the rest), which a reader of the counts or of one
    ticket never needs, so each is built on first use: ``boards`` scores nothing, ``list`` scores
    the candidates, ``list --all`` scores everything. ``ranked`` is the head, then the sorted rest.
    """

    now: datetime
    candidates: list[Candidate]  # every ticket of the set, in no order
    joined: dict[Ident, Joined]
    hidden: set[Ident]  # requested extra keys that the hidden rule dropped
    rerank: dict[str, BoardRerank] = field(default_factory=dict)  # by owner board
    # The ``hidden`` verdict (True: hidden) of every ticket this load evaluated, the dropped ones
    # included: the one ``rules`` answer, so a board's pool count need not decide it again.
    hidden_of: dict[Ident, bool] = field(default_factory=dict)
    # The loaded set's stored rows that cannot be read (D-34): never listed, ranked or counted as
    # tickets (a claim or pin on one is treated like a hidden ticket's); the commands say so once,
    # generically (``unreadable_note``).
    unreadable: set[Ident] = field(default_factory=set)

    @cached_property
    def head(self) -> list[Ranked]:
        return rank_head(self.candidates)[0]

    @cached_property
    def rest(self) -> list[Candidate]:
        return [c for c in self.candidates if not c.positioned]

    @cached_property
    def ranked(self) -> list[Ranked]:
        """The full order of the loaded set, the ineligible tail included."""
        return self.head + rank_tail(len(self.head), self.rest)

    def ranked_where(self, keep: Callable[[Joined], bool]) -> list[Ranked]:
        """The part of ``ranked`` whose ticket's store facts ``keep`` accepts, in the same order.

        The tail is filtered before it is sorted, so only the kept tickets are scored and sorted
        (``list --skipped`` and ``--claimed`` keep a few of a large pool). A live claim or skip
        fails a hard rule, so those tickets have no position and the head is neither scored nor
        sorted for them; a ``keep`` that accepts a candidate takes the full head instead (same
        result, only slower). The kept tail entries start their ``order`` at the size of the head,
        so ``order`` still rises along the list (it is not the index in the full ``ranked``).
        """
        kept_rest = [c for c in self.rest if keep(self.joined[(c.ticket.site, c.ticket.key)])]
        positioned = len(self.candidates) - len(self.rest)
        if any(
            c.positioned and keep(self.joined[(c.ticket.site, c.ticket.key)])
            for c in self.candidates
        ):
            head = [r for r in self.head if keep(self.of(r))]
        else:
            head = []
        return head + rank_tail(positioned, kept_rest)

    def rerank_ref(self, r: Ranked) -> tuple[rerank_apply.Ref, rerank_results.Stored] | None:
        """The result's say about this ticket (and the result), when it names it."""
        board = r.candidate.board
        info = None if board is None else self.rerank.get(board)
        if info is None:
            return None
        t = r.candidate.ticket
        ref = info.refs.get((t.site, t.key))
        return None if ref is None else (ref, info.stored)

    def of(self, r: Ranked) -> Joined:
        t = r.candidate.ticket
        return self.joined[(t.site, t.key)]

    def find(self, site: str, key: str) -> Ranked | None:
        """The ticket's place in the order. A ticket that has no position gets its tail entry with
        ``order`` the size of the head: neither the head nor the tail is sorted to answer this."""
        for c in self.candidates:
            if (c.ticket.site, c.ticket.key) != (site, key):
                continue
            if not c.positioned:
                return Ranked(c, len(self.candidates) - len(self.rest), None)
            for r in self.head:
                if r.candidate is c:
                    return r
        return None

    def by_ident(self) -> dict[Ident, Ranked]:
        """Every ticket of the set by ``(site, key)``, as ``find`` returns it (no tail sort)."""
        out = {(r.candidate.ticket.site, r.candidate.ticket.key): r for r in self.head}
        for c in self.rest:
            out[(c.ticket.site, c.ticket.key)] = Ranked(c, len(self.head), None)
        return out

    def counts(self) -> dict[str, dict[str, int]]:
        """Per owner board: the ``eligible``, ``claimed``, ``pinned``, ``pinned_blocked`` and
        ``skipped`` numbers of ``board_state`` (``pinned``: a live pin no hard rule blocks)."""
        out: dict[str, dict[str, int]] = {}
        for c in self.candidates:
            if c.board is None:
                continue
            n = out.setdefault(
                c.board,
                {"eligible": 0, "claimed": 0, "pinned": 0, "pinned_blocked": 0, "skipped": 0},
            )
            j = self.joined[(c.ticket.site, c.ticket.key)]
            n["eligible"] += c.positioned
            n["claimed"] += j.claim is not None
            n["skipped"] += j.skip is not None
            if c.eligibility.pinned_blocked:
                n["pinned_blocked"] += 1
            elif c.pin_index is not None:
                n["pinned"] += 1
        return out


def select_boards(ctx: Context) -> list[str]:
    """The boards a ``--board`` / ``--site`` selection names (enabled ones, in config order)."""
    cfg = ctx.cfg
    wanted: str | None = ctx.args.board
    if wanted is not None:
        found = cfg.boards.get(wanted)
        if found is None:
            raise TqError("not_found", f"board {wanted} is not configured")
        if not found.enabled:
            raise TqError("not_found", f"board {wanted} is excluded (enabled: false)")
        if ctx.site is not None and found.site != ctx.site:
            raise TqError("not_found", f"board {wanted} is not on site {ctx.site}")
        return [wanted]
    return [
        n for n, b in cfg.boards.items() if b.enabled and (ctx.site is None or b.site == ctx.site)
    ]


def _labels(raw: Any) -> tuple[str, ...]:
    return model.decode_labels(raw) or ()


def _owners(conn: sqlite3.Connection, order: Sequence[str]) -> dict[Ident, str]:
    rank_of = {name: i for i, name in enumerate(order)}
    best: dict[Ident, str] = {}
    for site, key, board in conn.execute("SELECT site, key, board FROM board_members"):
        if board not in rank_of:
            continue
        held = best.get((site, key))
        if held is None or rank_of[board] < rank_of[held]:
            best[(site, key)] = board
    return best


def live_pins(conn: sqlite3.Connection, now: datetime, hidden: HiddenRules) -> dict[Ident, PinRow]:
    """The live pins of tickets that are not hidden, ranked 1..n by stored ``pin_position``.

    A lapsed, unswept pin leaves no gap, and neither does the pin of a hidden ticket: a
    ``pin_position`` never tells how many hidden tickets are pinned (#95).
    """
    rows = [
        r
        for r in conn.execute(
            "SELECT site, key, pin_position, created_at, expires_at FROM pins ORDER BY pin_position"
        )
        if is_live(r[4], now)
    ]
    gone = hidden_among(conn, hidden, [(r[0], r[1]) for r in rows])
    live = [r for r in rows if (r[0], r[1]) not in gone]
    return {(r[0], r[1]): PinRow(rank_, r[3], r[4]) for rank_, r in enumerate(live, start=1)}


def live_claims(conn: sqlite3.Connection, now: datetime) -> dict[Ident, ClaimRow]:
    """The claims live at ``now`` (a lapsed row is simply not live; nothing is written)."""
    claims: dict[Ident, ClaimRow] = {}
    for r in conn.execute(
        "SELECT site, key, claimed_key, holder, CAST(labels_json AS BLOB), claimed_at, renewed_at, "
        "expires_at, ttl_s FROM claims"
    ):
        if is_live(r[7], now):
            claims[(r[0], r[1])] = ClaimRow(r[2], r[3], _labels(r[4]), r[5], r[6], r[7], r[8])
    return claims


def _skips_and_failures(
    conn: sqlite3.Connection, now: datetime
) -> tuple[dict[Ident, SkipRow], dict[Ident, int]]:
    skips: dict[Ident, SkipRow] = {}
    for r in conn.execute('SELECT site, key, source, reason, "until", created_at FROM skips'):
        if is_live(r[4], now):
            skips[(r[0], r[1])] = SkipRow(r[2], r[3], r[4], r[5])
    failures = {
        (r[0], r[1]): int(r[2])
        for r in conn.execute("SELECT site, key, consecutive_failures FROM ticket_state")
    }
    return skips, failures


def load(
    conn: sqlite3.Connection,
    ctx: Context,
    now: datetime,
    scope: Iterable[str],
    extra: Iterable[Ident] = (),
    *,
    rerank: bool = True,
) -> View:
    """The evaluated and ranked tickets owned by the boards of ``scope`` and the ``extra`` keys.

    With ``rerank`` (the default) each board of ``scope`` that has the re-rank on and a stored
    result gets that result applied; ``rerank=False`` is the deterministic order.
    """
    cfg = ctx.cfg
    order = [n for n, b in cfg.boards.items() if b.enabled]
    owners = _owners(conn, order)
    chosen = set(scope)
    extra_keys = set(extra)
    wanted = {k for k, b in owners.items() if b in chosen} | extra_keys
    hidden = HiddenRules(projects=cfg.hidden.projects, labels=cfg.hidden.labels)
    claims = live_claims(conn, now)
    pins = live_pins(conn, now, hidden)
    skips, failures = _skips_and_failures(conn, now)
    sites = {site for site, _ in wanted}
    account_of = accounts.account_ids(conn, sorted(sites))
    settings = {n: ScoreSettings.from_board(cfg.boards[n]) for n in order}
    default_settings = ScoreSettings.default()
    candidates = []
    joined: dict[Ident, Joined] = {}
    dropped: set[Ident] = set()
    hidden_of: dict[Ident, bool] = {}
    junk: list[Ident] = []
    hidden_junk: list[Ident] = []
    for t in model.load_all(conn, junk, hidden_junk):
        ident = (t.site, t.key)
        if ident not in wanted:
            continue
        board = owners.get(ident)
        account_id = account_of.get(t.site)
        inputs = (
            RuleInputs.for_board(cfg.boards[board], hidden, account_id)
            if board is not None
            else RuleInputs.default(hidden, account_id)
        )
        pin = pins.get(ident)
        facts = StoreFacts(
            claimed=ident in claims,
            skipped=ident in skips,
            pinned=pin is not None and board is not None,
        )
        c = make_candidate(
            t,
            board=board,
            inputs=inputs,
            facts=facts,
            settings=settings[board] if board is not None else default_settings,
            account_id=account_id,
            now=now,
            pin_index=None if pin is None else pin.position - 1,
            defer_score=True,
        )
        is_dropped = c.eligibility.verdicts["hidden"].result != "pass"
        hidden_of[ident] = is_dropped
        if is_dropped:
            dropped.add(ident)
            continue
        candidates.append(c)
        joined[ident] = Joined(
            claims.get(ident), pin, skips.get(ident), failures.get(ident, 0), account_id
        )
    for ident in hidden_junk:  # a damaged tombstone is hidden like a healthy one, and silent
        if ident in wanted:
            dropped.add(ident)
            hidden_of[ident] = True
    applied: dict[str, BoardRerank] = {}
    if rerank:
        candidates, applied = _apply_results(conn, ctx, now, chosen, candidates)
    unreadable = {ident for ident in junk if ident in wanted}
    return View(now, candidates, joined, dropped & extra_keys, applied, hidden_of, unreadable)


def _unreadable_text(n: int) -> str:
    return (
        f"{n} stored ticket row{'s' if n != 1 else ''} cannot be read and "
        f"{'are' if n != 1 else 'is'} ignored"
    )


def unreadable_note(view: View) -> list[str]:
    """The one stderr note of a command whose view skipped unreadable rows (empty otherwise).

    Generic on purpose (D-34): no key, title, project or hidden-ness, only how many rows.
    """
    n = len(view.unreadable)
    if n == 0:
        return []
    return [f"note: {_unreadable_text(n)}; a refresh rewrites a row when its ticket is read again"]


def unreadable_warnings(view: View) -> list[dict[str, Any]]:
    """The ``unreadable_rows`` warning of the same rows as ``unreadable_note`` (D-40).

    Only the count, so it is the same for a hidden and a visible ticket; absent when zero.
    """
    n = len(view.unreadable)
    if n == 0:
        return []
    return [{"code": "unreadable_rows", "message": _unreadable_text(n), "count": n}]


def _apply_results(
    conn: sqlite3.Connection,
    ctx: Context,
    now: datetime,
    scope: set[str],
    candidates: list[Candidate],
) -> tuple[list[Candidate], dict[str, BoardRerank]]:
    """Apply each scoped board's stored result to its candidates (hidden ones are already gone)."""
    out = list(candidates)
    info: dict[str, BoardRerank] = {}
    for board in [n for n in ctx.cfg.boards if n in scope]:
        if not ctx.cfg.rerank_enabled(board):
            continue
        stored = rerank_results.latest(conn, board)
        if stored is None:
            continue
        positions = [i for i, c in enumerate(out) if c.board == board]
        owned = [out[i] for i in positions]
        applied = rerank_apply.apply_result(stored, owned, now)
        for i in positions:
            out[i] = rerank_apply.with_result(out[i], applied)
        info[board] = BoardRerank(
            stored, rerank_apply.references(stored, owned, now), len(applied.effective)
        )
    return out, info
