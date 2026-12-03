"""The TUI's actions as plain functions (no Textual): the commands' own code, run in process.

Every action builds the arguments the way the command line would (``cli.build_parser``, so the
same grammars apply) and calls the command's handler through ``cli.HANDLERS``; nothing here
writes the store, so a claim, release, pin, move, skip or re-rank cannot differ from its CLI
command. The context carries actor ``human:<me.name>`` and ``actor_source: tui``; the holder of a
claim is ``browse:<me.name>``.

Each function runs in a worker thread (the caller binds the cancel event to the gateway) and
returns a ``Result`` whose message is built from codes, references and numbers only (never ticket
text) and passed through ``render.sanitize_line``. A ticket that the config hides, or that the
store no longer holds, is never acted on: the answer is the one note ``<ref> is no longer listed``
for both. ``gateway.Cancelled`` (a quit or a signal) is never caught here.

``U`` is the only caller of ``release --force``: ``force_release`` takes the ``ClaimInfo`` the
confirmation dialog showed (there is no ``force`` parameter, flag, variable or config key) and
passes it to ``release`` as an in-process ``expect_claim``, which the release transaction checks,
so a claim that replaced the shown one after the re-read is never released.
"""

from __future__ import annotations

import dataclasses
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .. import claims, cli, gateway, manual, render
from ..cli import Context, Outcome
from ..exitcodes import TqError
from ..model import load_readable, load_ticket
from ..store import Store
from ..store import exists as store_exists

HOLDER_PREFIX = "browse:"
MAX_LISTED = 3


def holder(ctx: Context) -> str:
    return f"{HOLDER_PREFIX}{ctx.cfg.me_name}"


def actor(ctx: Context) -> str:
    return f"human:{ctx.cfg.me_name}"


def _safe(text: str) -> str:
    return render.sanitize_line(text, max_chars=300)


@dataclass(frozen=True)
class Target:
    """The ticket a key acts on and what the user saw of it when pressing the key."""

    site: str
    key: str
    board: str | None
    pinned: bool = False
    skipped: bool = False
    claimed: bool = False
    holder: str | None = None

    @property
    def ref(self) -> str:
        return f"{self.site}:{self.key}"

    @classmethod
    def from_row(cls, row: Any) -> Target:
        return cls(row.site, row.key, row.board, row.pinned, row.skipped, row.claimed, row.holder)


@dataclass(frozen=True)
class Result:
    message: str
    ok: bool = True
    gone: bool = False  # the ticket is hidden or no longer stored
    target: str | None = None  # the ref the action was for (the pane closes only for its own)
    cancelled: bool = False


@dataclass(frozen=True)
class ClaimInfo:
    """What the ``U`` dialog shows: the live claim's holder and labels."""

    holder: str | None
    labels: tuple[str, ...]


@dataclass(frozen=True)
class Picked:
    result: Result
    selected: dict[str, Any] | None = None


@dataclass(frozen=True)
class Opened:
    result: Result
    url: str | None = None
    selected: dict[str, Any] | None = None


class NotListed(Exception):
    """The ticket is hidden or no longer stored (the two are never told apart)."""

    def __init__(self, ref: str) -> None:
        super().__init__(ref)
        self.ref = ref


class _Refused(Exception):
    """A refusal the action itself decided; its text is the message."""


def gone_message(ref: str) -> str:
    return f"{ref} is no longer listed"


# -- running a command ---------------------------------------------------------------------


def command_context(
    ctx: Context,
    command: str,
    argv: list[str],
    *,
    force: bool = False,
    expect_claim: tuple[str | None, tuple[str, ...]] | None = None,
) -> Context:
    """``ctx`` for ``command argv``: parsed like the command line, run as the TUI's human."""
    args = cli.build_parser().parse_args([command, *argv])
    if force:  # in process only: the command line's own --force test is the dialog's job here
        vars(args)["force"] = True
    if expect_claim is not None:  # in process only: ``release`` checks it inside its transaction
        vars(args)["expect_claim"] = expect_claim
    return dataclasses.replace(
        ctx,
        command=command,
        args=args,
        json=False,
        quiet=True,
        verbose=False,
        yes=False,
        dry_run=False,
        actor=actor(ctx),
        actor_source="tui",
        decision_ids=[],
    )


def call(
    ctx: Context,
    command: str,
    argv: list[str],
    *,
    force: bool = False,
    expect_claim: tuple[str | None, tuple[str, ...]] | None = None,
) -> Outcome:
    built = command_context(ctx, command, argv, force=force, expect_claim=expect_claim)
    return cli.HANDLERS[command](built)


def _reader(ctx: Context) -> Any:
    """A read transaction of the store, or ``None`` when there is no store."""
    if not store_exists():
        return None
    return Store.open(now=datetime.now(UTC))


def _require_listed(ctx: Context, t: Target) -> None:
    store = _reader(ctx)
    if store is None:
        raise NotListed(t.ref)
    with store, store.read() as conn:
        ticket = load_readable(conn, t.site, t.key)
        if ticket is None or claims.is_hidden(conn, ctx, t.site, t.key):
            raise NotListed(t.ref)


def _guard(ctx: Context, t: Target, verb: str, work: Callable[[], str]) -> Result:
    """Run ``work`` on a listed ticket; every failure is one sanitized message."""
    try:
        _require_listed(ctx, t)
        return Result(_safe(work()))
    except NotListed:
        return Result(_safe(gone_message(t.ref)), ok=False, gone=True, target=t.ref)
    except _Refused as exc:
        return Result(_safe(str(exc)), ok=False)
    except TqError as exc:
        if exc.code == "refused" and exc.reason == "hidden":
            return Result(_safe(gone_message(t.ref)), ok=False, gone=True, target=t.ref)
        return Result(_safe(f"{verb} {t.ref} failed: {exc.message}"), ok=False)
    except gateway.Cancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - a failed action never ends the UI
        return Result(f"{verb} {t.ref} failed: internal error ({type(exc).__name__})", ok=False)


def _ref(data: dict[str, Any], t: Target) -> str:
    return f"{data.get('site') or t.site}:{data.get('key') or t.key}"


# -- pin, move, skip --------------------------------------------------------------------------


def _pin(ctx: Context, t: Target) -> str:
    data = call(ctx, "pin", [t.ref]).data or {}
    ref, pos = _ref(data, t), (data.get("pin") or {}).get("pin_position")
    if data.get("unchanged"):
        return f"{ref} is already pinned at position {pos}"
    return f"pinned {ref} at position {pos}"


def toggle_pin(ctx: Context, t: Target) -> Result:
    """``p``: unpin what the row showed pinned, else pin (at the end)."""

    def work() -> str:
        if not t.pinned:
            return _pin(ctx, t)
        data = call(ctx, "unpin", [t.ref]).data or {}
        ref = _ref(data, t)
        return f"{ref} is not pinned" if data.get("unchanged") else f"unpinned {ref}"

    return _guard(ctx, t, "pin", work)


def _visible_pins(ctx: Context) -> list[tuple[str, str]]:
    store = _reader(ctx)
    if store is None:
        return []
    with store, store.read() as conn:
        return [(p["site"], p["key"]) for p in manual._pin_list(conn, ctx)]


def move_pin(ctx: Context, t: Target, step: int) -> Result:
    """``K`` (-1) and ``J`` (+1): one place in the pin list, relative to a visible neighbour.

    An unpinned ticket is pinned at the end (as ``pin``) and not moved further.
    """

    def work() -> str:
        order = _visible_pins(ctx)
        me = (t.site, t.key)
        if me not in order:
            return _pin(ctx, t)
        at = order.index(me)
        if (step < 0 and at == 0) or (step > 0 and at == len(order) - 1):
            return f"{t.ref} is already {'first' if step < 0 else 'last'} in the pin list"
        site, key = order[at + step]
        flag = "--before" if step < 0 else "--after"
        data = call(ctx, "move", [t.ref, flag, f"{site}:{key}"]).data or {}
        ref, pos = _ref(data, t), (data.get("pin") or {}).get("pin_position")
        if data.get("unchanged"):
            return f"{ref} is already at pin position {pos}"
        return f"moved {ref} to pin position {pos}"

    return _guard(ctx, t, "move", work)


def toggle_skip(ctx: Context, t: Target) -> Result:
    """``x``: skip with no time, or unskip what the row showed skipped."""

    def work() -> str:
        if t.skipped:
            data = call(ctx, "unskip", [t.ref]).data or {}
            ref = _ref(data, t)
            return f"{ref} is not skipped" if data.get("unchanged") else f"unskipped {ref}"
        data = call(ctx, "skip", [t.ref]).data or {}
        until = (data.get("skip") or {}).get("until") or "until unskip"
        return f"skipped {_ref(data, t)} ({until})"

    return _guard(ctx, t, "skip", work)


# -- claim and release ----------------------------------------------------------------------


def claim(ctx: Context, t: Target) -> Result:
    """``c``: claim (or renew) with the holder ``browse:<me.name>``; the default TTL."""

    def work() -> str:
        data = call(ctx, "claim", [t.ref, "--holder", holder(ctx)]).data or {}
        verb = "renewed" if data.get("renewed") else "claimed"
        until = (data.get("claim") or {}).get("expires_at")
        return f"{verb} {_ref(data, t)} until {until}"

    return _guard(ctx, t, "claim", work)


def release_own(ctx: Context, t: Target) -> Result:
    """``u``: release the TUI's own claim (another holder's is refused by the command)."""

    def work() -> str:
        data = call(ctx, "release", [t.ref, "--holder", holder(ctx)]).data or {}
        ref = _ref(data, t)
        return f"{ref} is not claimed" if data.get("unchanged") else f"released {ref}"

    return _guard(ctx, t, "release", work)


def _live_claim(conn: Any, ctx: Context, t: Target, now: datetime) -> claims.ClaimRecord | None:
    record = claims.get(conn, t.site, t.key)
    return record if record is not None and record.live(now) else None


def claim_info(ctx: Context, t: Target) -> ClaimInfo | None:
    """The live claim of ``t`` as the ``U`` dialog shows it; ``NotListed`` for a hidden ticket."""
    store = _reader(ctx)
    if store is None:
        raise NotListed(t.ref)
    with store, store.read() as conn:
        if load_readable(conn, t.site, t.key) is None or claims.is_hidden(conn, ctx, t.site, t.key):
            raise NotListed(t.ref)
        record = _live_claim(conn, ctx, t, datetime.now(UTC))
    return None if record is None else ClaimInfo(record.holder, tuple(record.labels))


def force_release(ctx: Context, t: Target, seen: ClaimInfo) -> Result:
    """``U`` after the dialog: release the claim the dialog showed, whoever holds it."""

    def work() -> str:
        now = claim_info(ctx, t)
        if now is None:
            return f"{t.ref} is not claimed"
        if now != seen:
            raise _Refused(f"{t.ref}: the claim changed; look again")
        expect = (seen.holder, seen.labels)  # checked again inside the release transaction
        try:
            outcome = call(
                ctx, "release", [t.ref, "--holder", holder(ctx)], force=True, expect_claim=expect
            )
        except TqError as exc:
            if exc.reason == "holder_mismatch":  # only the expect_claim check can raise it here
                raise _Refused(f"{t.ref}: the claim changed; look again") from exc
            raise
        data = outcome.data or {}
        ref = _ref(data, t)
        if data.get("unchanged"):
            return f"{ref} is not claimed"
        who = _safe(seen.holder) if seen.holder else "no holder"
        return f"force-released {ref} (was held by {who})"

    return _guard(ctx, t, "release", work)


# -- S and o ---------------------------------------------------------------------------------


def _ids(ctx: Context, conn: Any, site: str, key: str) -> dict[str, Any]:
    return {"key": key, "site": site, "board": claims.owner_board(conn, ctx, site, key)}


def select(ctx: Context, t: Target) -> Picked:
    """``S``: refuse a ticket that fails a hard rule (its own claim aside); release that claim."""
    picked: dict[str, Any] = {}

    def work() -> str:
        store = _reader(ctx)
        assert store is not None  # _require_listed found the store
        with store, store.read() as conn:
            now = datetime.now(UTC)
            ticket = load_ticket(conn, t.site, t.key)
            assert ticket is not None
            live = _live_claim(conn, ctx, t, now)
            mine = live is not None and live.holder == holder(ctx)
            eligibility = claims.evaluate_named(
                conn,
                ctx,
                ticket,
                now,
                claimed=live is not None and not mine,
                board=claims.owner_board(conn, ctx, t.site, t.key),
            )
            failing = claims.first_hard_failure(eligibility)
            ids = _ids(ctx, conn, t.site, t.key)
        if failing is not None:
            raise _Refused(f"{t.ref} cannot be started: it is {failing}")
        if mine:
            call(ctx, "release", [t.ref, "--holder", holder(ctx)])
        picked.update(ids)
        return f"starting {t.ref}"

    result = _guard(ctx, t, "select", work)
    return Picked(result, dict(picked) if result.ok and picked else None)


def open_target(ctx: Context, t: Target) -> Opened:
    """``o``: the stored URL and ids of a listed ticket (the caller validates and opens it)."""
    got: dict[str, Any] = {}

    def work() -> str:
        store = _reader(ctx)
        assert store is not None
        with store, store.read() as conn:
            ticket = load_ticket(conn, t.site, t.key)
            assert ticket is not None
            fields = ticket.fields if isinstance(ticket.fields, dict) else {}
            got["url"] = fields.get("url")
            got.update(_ids(ctx, conn, t.site, t.key))
        return f"opening {t.ref}"

    result = _guard(ctx, t, "open", work)
    if not result.ok:
        return Opened(result)
    url = got.pop("url", None)
    return Opened(result, url if isinstance(url, str) else None, got)


# -- ctrl+r --------------------------------------------------------------------------------------


def _rerank_message(outcome: Outcome) -> Result:
    results = [r for r in (outcome.data or {}).get("results", []) if isinstance(r, dict)]
    failed = [r for r in results if r.get("outcome") == "failed"]
    if failed:
        parts = []
        for r in failed[:MAX_LISTED]:
            reason = r.get("reason")
            parts.append(f"{r.get('board')} failed" + (f" ({reason})" if reason else ""))
        more = "; ..." if len(failed) > MAX_LISTED else ""
        return Result(_safe(f"re-rank partial: {'; '.join(parts)}{more}"), ok=False)
    done = [r for r in results if r.get("outcome") == "ok"]
    skipped = len(results) - len(done)
    text = f"re-ranked {len(done)} board" + ("" if len(done) == 1 else "s")
    if skipped:
        text += f"; {skipped} skipped"
    return Result(_safe(text))


def rerank(ctx: Context, cancel: threading.Event) -> Result:
    """``ctrl+r``: the ``rerank`` command for every enabled board of the selected site."""
    previous = gateway.bind_cancel(cancel)
    try:
        outcome = call(ctx, "rerank", [])
    except gateway.Cancelled:
        return Result("re-rank cancelled", ok=False, cancelled=True)
    except TqError as exc:
        return Result(_safe(f"re-rank failed: {exc.message}"), ok=False)
    except Exception as exc:  # noqa: BLE001 - a failed re-rank never ends the UI
        return Result(f"re-rank failed: internal error ({type(exc).__name__})", ok=False)
    finally:
        gateway.bind_cancel(previous)
    return _rerank_message(outcome)
