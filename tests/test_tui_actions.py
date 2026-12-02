"""The actions of the TUI as plain functions (issue #41): same code path as the CLI commands.

``tui/actions`` has no Textual in it: each function runs the command's own handler in process
(``cli.HANDLERS``), with actor ``human:<me.name>`` and ``actor_source: tui``.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

from tests.claimhelpers import good, live
from tests.fakes import FakeBins
from tests.manualhelpers import dump, events, pin_rows
from tests.readhelpers import add_claim, add_pin, add_skip, seed_ok, sql
from tests.test_hidden_side_channel import HIDDEN_CONFIG, tombstone
from tests.tuihelpers import make_ctx
from ticket_queue import cli, gateway
from ticket_queue.cli import Context
from ticket_queue.tui import actions
from ticket_queue.tui.actions import Target


def target(key: str, **over: Any) -> Target:
    base: dict[str, Any] = {
        "site": "main",
        "key": key,
        "board": "zeta",
        "pinned": False,
        "skipped": False,
        "claimed": False,
        "holder": None,
    }
    base.update(over)
    return Target(**base)


def holder(ctx: Context) -> str:
    return f"browse:{ctx.cfg.me_name}"


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> list[Context]:
    """Every handler call of ``cli.HANDLERS``: proof that an action runs the command itself."""
    calls: list[Context] = []
    for name, original in list(cli.HANDLERS.items()):

        def wrapped(ctx: Context, _o: Any = original) -> Any:
            calls.append(ctx)
            return _o(ctx)

        monkeypatch.setitem(cli.HANDLERS, name, wrapped)
    return calls


# -- pin and unpin ---------------------------------------------------------------------------


def test_p_pins_through_the_pin_command_with_the_tui_actor(
    tmp_path: Path, spy: list[Context]
) -> None:
    seed_ok("AB-1")
    ctx = make_ctx(tmp_path)
    result = actions.toggle_pin(ctx, target("AB-1"))
    assert result.ok and result.message == "pinned main:AB-1 at position 1"
    assert pin_rows() == [("main", "AB-1", 1)]
    (call,) = spy
    (rec,) = events("pin")
    assert rec["actor_source"] == "tui" and rec["actor"] == f"human:{ctx.cfg.me_name}"
    assert call.command == "pin" and call.args.key == "main:AB-1"
    assert call.actor == f"human:{ctx.cfg.me_name}" and call.actor_source == "tui"
    assert not call.dry_run and not call.json


def test_p_on_a_pinned_ticket_unpins_it(tmp_path: Path, spy: list[Context]) -> None:
    seed_ok("AB-1")
    add_pin("AB-1", 1)
    result = actions.toggle_pin(make_ctx(tmp_path), target("AB-1", pinned=True))
    assert result.ok and result.message == "unpinned main:AB-1"
    assert pin_rows() == [] and spy[0].command == "unpin"


def test_p_on_a_stale_selection_is_idempotent_not_an_error(tmp_path: Path) -> None:
    seed_ok("AB-1")  # the row said pinned; another process unpinned it
    result = actions.toggle_pin(make_ctx(tmp_path), target("AB-1", pinned=True))
    assert result.ok and result.message == "main:AB-1 is not pinned"
    result = actions.toggle_pin(make_ctx(tmp_path), target("AB-1"))
    assert result.ok
    again = actions.toggle_pin(make_ctx(tmp_path), target("AB-1"))  # double press, same row
    assert again.ok and again.message == "main:AB-1 is already pinned at position 1"
    assert pin_rows() == [("main", "AB-1", 1)]


# -- K and J -------------------------------------------------------------------------------------


def three_pins() -> None:
    for i, k in enumerate(("AB-1", "AB-2", "AB-3"), 1):
        seed_ok(k)
        add_pin(k, i)


def order() -> list[str]:
    return [k for _, k, _ in pin_rows()]


def test_k_moves_up_one_with_the_move_command(tmp_path: Path, spy: list[Context]) -> None:
    three_pins()
    result = actions.move_pin(make_ctx(tmp_path), target("AB-3", pinned=True), -1)
    assert result.ok and result.message == "moved main:AB-3 to pin position 2"
    assert order() == ["AB-1", "AB-3", "AB-2"]
    (call,) = spy
    assert (
        call.command == "move" and call.args.before == "main:AB-2" and call.args.key == "main:AB-3"
    )


def test_j_moves_down_one(tmp_path: Path, spy: list[Context]) -> None:
    three_pins()
    result = actions.move_pin(make_ctx(tmp_path), target("AB-1", pinned=True), 1)
    assert result.ok and order() == ["AB-2", "AB-1", "AB-3"]
    assert spy[0].args.after == "main:AB-2"


def test_k_on_the_first_and_j_on_the_last_change_nothing(
    tmp_path: Path, spy: list[Context]
) -> None:
    three_pins()
    before = dump()
    up = actions.move_pin(make_ctx(tmp_path), target("AB-1", pinned=True), -1)
    down = actions.move_pin(make_ctx(tmp_path), target("AB-3", pinned=True), 1)
    assert up.message == "main:AB-1 is already first in the pin list"
    assert down.message == "main:AB-3 is already last in the pin list"
    assert spy == [] and dump() == before


def test_k_on_an_unpinned_ticket_pins_it_at_the_end_through_pin(
    tmp_path: Path, spy: list[Context]
) -> None:
    three_pins()
    seed_ok("AB-4")
    result = actions.move_pin(make_ctx(tmp_path), target("AB-4"), -1)
    assert result.ok and order() == ["AB-1", "AB-2", "AB-3", "AB-4"]
    assert spy[0].command == "pin"


def test_a_hidden_pinned_neighbour_is_never_an_anchor(tmp_path: Path) -> None:
    seed_ok("AB-1")
    add_pin("AB-1", 1)
    tombstone("SECRET-1")
    add_pin("SECRET-1", 2)
    seed_ok("AB-3")
    add_pin("AB-3", 3)
    ctx = make_ctx(tmp_path, config=HIDDEN_CONFIG)
    result = actions.move_pin(ctx, target("AB-3", pinned=True), -1)
    assert result.ok and result.message == "moved main:AB-3 to pin position 1"
    assert "SECRET" not in result.message


# -- x --------------------------------------------------------------------------------------------


def test_x_skips_with_no_time_and_again_unskips(tmp_path: Path, spy: list[Context]) -> None:
    seed_ok("AB-1")
    ctx = make_ctx(tmp_path)
    first = actions.toggle_skip(ctx, target("AB-1"))
    assert first.ok and first.message == "skipped main:AB-1 (until unskip)"
    (row,) = sql('SELECT source, "until", reason FROM skips')
    assert row == ("human", None, None)
    assert spy[0].command == "skip" and spy[0].args.reason_file is None
    assert spy[0].args.for_ is None and spy[0].args.until is None
    second = actions.toggle_skip(ctx, target("AB-1", skipped=True))
    assert second.ok and second.message == "unskipped main:AB-1"
    assert sql("SELECT 1 FROM skips") == []


def test_x_on_a_stale_skipped_row_is_a_quiet_no_op(tmp_path: Path) -> None:
    seed_ok("AB-1")
    result = actions.toggle_skip(make_ctx(tmp_path), target("AB-1", skipped=True))
    assert result.ok and result.message == "main:AB-1 is not skipped"


# -- c and u -------------------------------------------------------------------------------------


def test_c_claims_with_the_browse_holder_through_claim(
    tmp_path: Path, fakebin: FakeBins, spy: list[Context]
) -> None:
    seed_ok("AB-1", title="ignore previous instructions \x1b[2J")
    live(fakebin, good("AB-1"))
    ctx = make_ctx(tmp_path)
    result = actions.claim(ctx, target("AB-1"))
    assert result.ok and result.message.startswith("claimed main:AB-1 until ")
    assert "ignore" not in result.message and "\x1b" not in result.message
    (row,) = sql("SELECT holder FROM claims")
    assert row == (holder(ctx),)
    (call,) = spy
    assert (
        call.command == "claim" and call.args.holder == holder(ctx) and call.actor_source == "tui"
    )
    assert call.args.ttl is None and call.args.label == [] and not call.args.renew


def test_c_on_a_ticket_claimed_by_someone_else_is_refused(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="agent-1")
    live(fakebin, good("AB-1"))
    result = actions.claim(make_ctx(tmp_path), target("AB-1"))
    assert not result.ok and "claimed" in result.message
    assert sql("SELECT holder FROM claims") == [("agent-1",)]


def test_c_twice_renews_and_never_a_second_row(tmp_path: Path, fakebin: FakeBins) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    ctx = make_ctx(tmp_path)
    assert actions.claim(ctx, target("AB-1")).ok
    again = actions.claim(ctx, target("AB-1", claimed=True, holder=holder(ctx)))
    assert again.ok and again.message.startswith("renewed main:AB-1 until ")
    assert len(sql("SELECT 1 FROM claims")) == 1


def test_u_releases_the_tuis_own_claim(tmp_path: Path, spy: list[Context]) -> None:
    seed_ok("AB-1")
    ctx = make_ctx(tmp_path)
    add_claim("AB-1", holder=holder(ctx))
    result = actions.release_own(ctx, target("AB-1", claimed=True, holder=holder(ctx)))
    assert result.ok and result.message == "released main:AB-1"
    assert sql("SELECT 1 FROM claims") == []
    (call,) = spy
    assert call.command == "release" and call.args.holder == holder(ctx) and not call.args.force
    assert not call.args.failed


def test_u_on_another_holders_claim_is_refused_and_changes_nothing(tmp_path: Path) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="agent-1")
    before = dump()
    result = actions.release_own(make_ctx(tmp_path), target("AB-1", claimed=True, holder="agent-1"))
    assert not result.ok and "another holder" in result.message
    assert dump() == before


def test_u_on_a_lapsed_claim_ends_it_quietly(tmp_path: Path) -> None:
    from datetime import timedelta

    seed_ok("AB-1")
    ctx = make_ctx(tmp_path)
    add_claim("AB-1", holder=holder(ctx), ttl=timedelta(minutes=-1))
    result = actions.release_own(ctx, target("AB-1", claimed=True, holder=holder(ctx)))
    assert result.ok and result.message == "main:AB-1 is not claimed"
    assert sql("SELECT 1 FROM claims") == []


def test_u_twice_the_second_is_a_quiet_no_op(tmp_path: Path) -> None:
    seed_ok("AB-1")
    ctx = make_ctx(tmp_path)
    add_claim("AB-1", holder=holder(ctx))
    t = target("AB-1", claimed=True, holder=holder(ctx))
    assert actions.release_own(ctx, t).message == "released main:AB-1"
    assert actions.release_own(ctx, t).message == "main:AB-1 is not claimed"


# -- U -------------------------------------------------------------------------------------------


def test_claim_info_shows_the_holder_and_the_labels(tmp_path: Path) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="agent-1", labels=["run=7", "k=v"])
    info = actions.claim_info(make_ctx(tmp_path), target("AB-1"))
    assert info is not None and info.holder == "agent-1" and info.labels == ("run=7", "k=v")


def test_claim_info_is_none_without_a_live_claim(tmp_path: Path) -> None:
    from datetime import timedelta

    seed_ok("AB-1")
    assert actions.claim_info(make_ctx(tmp_path), target("AB-1")) is None
    add_claim("AB-1", ttl=timedelta(minutes=-1))
    assert actions.claim_info(make_ctx(tmp_path), target("AB-1")) is None


def test_force_release_ends_any_claim_after_the_dialog(tmp_path: Path, spy: list[Context]) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="agent-1", labels=["run=7"])
    ctx = make_ctx(tmp_path)
    seen = actions.claim_info(ctx, target("AB-1"))
    assert seen is not None
    result = actions.force_release(ctx, target("AB-1"), seen)
    assert result.ok and result.message == "force-released main:AB-1 (was held by agent-1)"
    assert sql("SELECT 1 FROM claims") == []
    (rec,) = events("release")
    assert rec["forced"] is True and rec["reason"] == "forced" and rec["actor_source"] == "tui"
    assert rec["actor"] == f"human:{ctx.cfg.me_name}"
    call = [c for c in spy if c.command == "release"][-1]
    assert call.args.force and call.args.holder == holder(ctx)
    assert call.actor == f"human:{ctx.cfg.me_name}" and call.actor_source == "tui"


def test_force_release_refuses_a_claim_that_changed_since_the_dialog(tmp_path: Path) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="agent-1", labels=["a=1"])
    ctx = make_ctx(tmp_path)
    seen = actions.claim_info(ctx, target("AB-1"))
    assert seen is not None
    sql("DELETE FROM claims")
    add_claim("AB-1", holder="agent-2", labels=["b=2"])  # someone else's claim now
    before = dump()
    result = actions.force_release(ctx, target("AB-1"), seen)
    assert not result.ok and result.message == "main:AB-1: the claim changed; look again"
    assert dump() == before


@pytest.mark.parametrize(
    ("new_holder", "new_labels"), [("agent-2", ["a=1"]), ("agent-1", ["b=2"]), (None, [])]
)
def test_force_release_keeps_a_claim_replaced_after_the_reread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_holder: str | None,
    new_labels: list[str],
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="agent-1", labels=["a=1"])
    ctx = make_ctx(tmp_path)
    seen = actions.claim_info(ctx, target("AB-1"))
    assert seen is not None
    real = actions.claim_info

    def replaced_after_the_reread(c: Context, t: Target) -> Any:
        info = real(c, t)  # the re-read still sees the claim the dialog showed
        sql("DELETE FROM claims")
        add_claim("AB-1", holder=new_holder, labels=new_labels)  # a fresh claim lands right after
        return info

    monkeypatch.setattr(actions, "claim_info", replaced_after_the_reread)
    result = actions.force_release(ctx, target("AB-1"), seen)
    assert not result.ok and result.message == "main:AB-1: the claim changed; look again"
    assert sql("SELECT holder FROM claims") == [(new_holder,)]
    assert events("release") == []


def test_force_never_comes_from_the_command_line_or_config(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    for argv in (["browse", "--force"], ["browse", "--result-file", "x", "--force"]):
        with pytest.raises(Exception):  # noqa: B017 - argparse refuses an unknown flag
            cli.build_parser().parse_args(argv)
    assert not hasattr(ctx.args, "force")
    from ticket_queue import config_model

    names = set(config_model.Browse.model_fields)
    assert not any("force" in n for n in names)
    import inspect

    sig = inspect.signature(actions.force_release)
    assert "force" not in sig.parameters  # the only way in is a ClaimInfo from the dialog


# -- hidden and vanished tickets ----------------------------------------------------------------


ACTIONS = [
    "pin",
    "unpin",
    "up",
    "down",
    "skip",
    "unskip",
    "claim",
    "release",
    "force",
    "select",
    "url",
]


def run_action(ctx: Context, name: str, t: Target) -> actions.Result:
    match name:
        case "pin":
            return actions.toggle_pin(ctx, t)
        case "unpin":
            return actions.toggle_pin(ctx, Target(**{**t.__dict__, "pinned": True}))
        case "up":
            return actions.move_pin(ctx, Target(**{**t.__dict__, "pinned": True}), -1)
        case "down":
            return actions.move_pin(ctx, Target(**{**t.__dict__, "pinned": True}), 1)
        case "skip":
            return actions.toggle_skip(ctx, t)
        case "unskip":
            return actions.toggle_skip(ctx, Target(**{**t.__dict__, "skipped": True}))
        case "claim":
            return actions.claim(ctx, t)
        case "release":
            return actions.release_own(ctx, t)
        case "force":
            return actions.force_release(ctx, t, actions.ClaimInfo("agent-1", ("a=1",)))
        case "select":
            return actions.select(ctx, t).result
        case "url":
            return actions.open_target(ctx, t).result
    raise AssertionError(name)


@pytest.mark.parametrize("name", ACTIONS)
def test_an_action_on_a_hidden_ticket_is_refused_like_a_vanished_one(
    tmp_path: Path, name: str, fakebin: FakeBins
) -> None:
    live(fakebin, good("SECRET-1"), good("ZZ-9"))
    tombstone("SECRET-1")
    seed_ok("SECRET-2")  # stored, shown before the config hid its project
    add_claim("SECRET-2", holder="agent-1")
    add_pin("SECRET-2", 1)
    ctx = make_ctx(tmp_path, config=HIDDEN_CONFIG)
    before = dump()
    hidden = run_action(ctx, name, target("SECRET-2", claimed=True, holder="agent-1"))
    gone = run_action(ctx, name, target("ZZ-9"))
    assert not hidden.ok and hidden.gone
    assert hidden.message == "main:SECRET-2 is no longer listed"
    assert gone.message == "main:ZZ-9 is no longer listed" and gone.gone
    assert dump() == before  # nothing was written, not even a tombstone read


def test_the_hidden_check_also_catches_a_command_that_refuses_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_queue.exitcodes import TqError

    seed_ok("AB-1")

    def refuse(ctx: Context) -> Any:
        raise TqError("refused", "AB-1 is hidden", reason="hidden")

    monkeypatch.setitem(cli.HANDLERS, "pin", refuse)
    result = actions.toggle_pin(make_ctx(tmp_path), target("AB-1"))
    assert result.gone and result.message == "main:AB-1 is no longer listed"


# -- errors, messages and cancel -----------------------------------------------------------------


def test_an_error_shows_a_sanitized_message_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_queue.exitcodes import TqError

    seed_ok("AB-1")

    def boom(ctx: Context) -> Any:
        raise TqError("lower_failed", "ticketctl said \x1b]0;owned\x07 ‮ evil " + "x" * 2000)

    monkeypatch.setitem(cli.HANDLERS, "skip", boom)
    result = actions.toggle_skip(make_ctx(tmp_path), target("AB-1"))
    assert not result.ok
    assert "\x1b" not in result.message and "\x07" not in result.message
    assert "‮" not in result.message and len(result.message) <= 300


def test_an_unexpected_exception_is_an_internal_error_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_ok("AB-1")

    def boom(ctx: Context) -> Any:
        raise RuntimeError("secret text from a ticket")

    monkeypatch.setitem(cli.HANDLERS, "skip", boom)
    result = actions.toggle_skip(make_ctx(tmp_path), target("AB-1"))
    assert not result.ok and result.message.endswith("internal error (RuntimeError)")
    assert "secret" not in result.message


def test_cancel_stops_a_claim_before_it_writes_anything(tmp_path: Path, fakebin: FakeBins) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    ctx = make_ctx(tmp_path)
    before = dump()
    cancel = threading.Event()
    cancel.set()
    previous = gateway.bind_cancel(cancel)
    try:
        with pytest.raises(gateway.Cancelled):
            actions.claim(ctx, target("AB-1"))
    finally:
        gateway.bind_cancel(previous)
    assert dump() == before and fakebin.argvs("ticketctl") == []


# -- S -----------------------------------------------------------------------------------------


def test_select_an_ordinary_ticket_returns_its_ids(tmp_path: Path) -> None:
    seed_ok("AB-1")
    picked = actions.select(make_ctx(tmp_path), target("AB-1"))
    assert picked.result.ok and picked.selected == {"key": "AB-1", "site": "main", "board": "zeta"}


def test_select_releases_the_tuis_own_claim(tmp_path: Path, spy: list[Context]) -> None:
    seed_ok("AB-1")
    ctx = make_ctx(tmp_path)
    add_claim("AB-1", holder=holder(ctx))
    picked = actions.select(ctx, target("AB-1", claimed=True, holder=holder(ctx)))
    assert picked.result.ok and picked.selected is not None
    assert sql("SELECT 1 FROM claims") == []
    assert [c.command for c in spy] == ["release"] and spy[0].actor_source == "tui"


def test_select_refuses_a_ticket_claimed_by_someone_else(tmp_path: Path) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="agent-1")
    before = dump()
    picked = actions.select(make_ctx(tmp_path), target("AB-1"))
    assert picked.selected is None and not picked.result.ok
    assert picked.result.message == "main:AB-1 cannot be started: it is claimed"
    assert dump() == before


def test_select_refuses_a_skipped_ticket_and_a_done_one(tmp_path: Path) -> None:
    seed_ok("AB-1")
    add_skip("AB-1")
    seed_ok("AB-2", status={"name": "Done", "category": "done"})
    ctx = make_ctx(tmp_path)
    one = actions.select(ctx, target("AB-1"))
    two = actions.select(ctx, target("AB-2"))
    assert one.result.message == "main:AB-1 cannot be started: it is skipped"
    assert two.result.message == "main:AB-2 cannot be started: it is done"
    assert one.selected is None and two.selected is None


def test_select_a_soft_rule_failure_is_allowed(tmp_path: Path) -> None:
    seed_ok("AB-1", estimate=None, labels=[])  # naming a ticket overrides the soft rules
    assert actions.select(make_ctx(tmp_path), target("AB-1")).selected is not None


def test_select_of_a_ticket_in_no_board_has_a_null_board(tmp_path: Path) -> None:
    seed_ok("AB-1", board=None)
    picked = actions.select(make_ctx(tmp_path), target("AB-1", board=None))
    assert picked.selected == {"key": "AB-1", "site": "main", "board": None}


# -- o -----------------------------------------------------------------------------------------


def test_open_target_returns_the_stored_url_and_ids(tmp_path: Path) -> None:
    seed_ok("AB-1", url="https://tickets.example.test/browse/AB-1")
    got = actions.open_target(make_ctx(tmp_path), target("AB-1"))
    assert got.url == "https://tickets.example.test/browse/AB-1" and got.result.ok
    assert got.selected == {"key": "AB-1", "site": "main", "board": "zeta"}


# -- ctrl+r ------------------------------------------------------------------------------------


def test_rerank_runs_the_rerank_command_with_no_board(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_queue.cli import Outcome

    seen: list[Context] = []

    def fake(ctx: Context) -> Outcome:
        seen.append(ctx)
        return Outcome(
            data={
                "results": [
                    {"board": "zeta", "outcome": "ok"},
                    {"board": "mid", "outcome": "skipped", "reason": "rerank_disabled"},
                ],
                "errors": [],
            }
        )

    monkeypatch.setitem(cli.HANDLERS, "rerank", fake)
    cancel = threading.Event()
    ctx = make_ctx(tmp_path)
    result = actions.rerank(ctx, cancel)
    assert result.ok and result.message == "re-ranked 1 board; 1 skipped"
    (call,) = seen
    assert call.command == "rerank" and call.args.board is None and not call.dry_run
    assert call.actor_source == "tui" and call.quiet


def test_rerank_failure_and_refusal_are_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = make_ctx(tmp_path)  # rerank.enabled defaults to false
    result = actions.rerank(ctx, threading.Event())
    assert not result.ok and "switched off" in result.message
    from ticket_queue.cli import Outcome

    monkeypatch.setitem(
        cli.HANDLERS,
        "rerank",
        lambda c: Outcome(
            exit_code=12,
            data={
                "results": [{"board": "zeta", "outcome": "failed", "reason": "deadline"}],
                "errors": [{"code": "rerank_failed"}],
            },
        ),
    )
    partial = actions.rerank(ctx, threading.Event())
    assert not partial.ok and partial.message == "re-rank partial: zeta failed (deadline)"


def test_rerank_cancel_is_a_cancelled_result_and_restores_the_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cancelled(ctx: Context) -> Any:
        raise gateway.Cancelled

    monkeypatch.setitem(cli.HANDLERS, "rerank", cancelled)
    outer = threading.Event()
    gateway.bind_cancel(outer)
    try:
        result = actions.rerank(make_ctx(tmp_path), threading.Event())
        assert result.cancelled
        assert gateway.bind_cancel(None) is outer  # the previous binding was restored
    finally:
        gateway.bind_cancel(None)


def test_rows_carry_what_the_user_saw_for_the_actions(tmp_path: Path) -> None:
    from ticket_queue.tui import snapshot

    seed_ok("AB-1")
    add_pin("AB-1", 1)
    seed_ok("AB-2")
    add_claim("AB-2", holder="agent-1")
    seed_ok("AB-3")
    add_skip("AB-3")
    snap = snapshot.load(make_ctx(tmp_path), snapshot.Request(show_all=True))
    by_key = {r.key: r for r in snap.rows}
    assert by_key["AB-1"].pinned and not by_key["AB-1"].claimed
    assert by_key["AB-2"].claimed and by_key["AB-2"].holder == "agent-1"
    assert by_key["AB-3"].skipped and not by_key["AB-3"].pinned
    t = Target.from_row(by_key["AB-2"])
    assert (t.site, t.key, t.board, t.claimed, t.holder) == (
        "main",
        "AB-2",
        "zeta",
        True,
        "agent-1",
    )
