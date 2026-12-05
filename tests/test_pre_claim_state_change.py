"""The pre-claim hook while the world changes under it (issue #46): all is re-validated."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.claimhelpers import claim_rows, good, live
from tests.fakes import FakeBins
from tests.preclaimhelpers import (
    VETO,
    calls,
    db_body,
    hook_config,
    human_skip,
    other_claim,
    script,
    single,
    swap_body,
)
from tests.readhelpers import seed_ok, sql
from tests.test_pre_claim import (
    cfg_for,
    claim_json,
    live_pair,
    seed_pair,
)
from ticket_queue import nextclaim, preclaim
from ticket_queue.config import validate_config

DONE = {"status": {"name": "Done", "category": "done"}}
P1 = {"priority": {"name": "P1", "rank": 1}}
P2 = {"priority": {"name": "P2", "rank": 2}}


@pytest.fixture
def hooks(tmp_path: Path) -> Path:
    path = tmp_path / "hooks"
    path.mkdir()
    return path


# -- claim KEY: another holder, a skip, a done ticket appears during the hook ----------------


def test_claim_key_another_holder_claiming_during_the_hook_is_refused(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    cfg = cfg_for(tmp_path, single(hooks, db_body(hooks, "claim", other_claim("AB-1"))))
    body = claim_json(capsys, cfg, "claim", "AB-1", "--holder", "h", code=20)
    assert body["error"]["reason"] == "claimed"
    assert [(r["key"], r["holder"]) for r in claim_rows()] == [("AB-1", "other")]


def test_claim_key_a_skip_during_the_hook_is_refused(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    cfg = cfg_for(tmp_path, single(hooks, db_body(hooks, "skip", human_skip("AB-1"))))
    body = claim_json(capsys, cfg, "claim", "AB-1", "--holder", "h", code=20)
    assert body["error"]["reason"] == "skipped" and claim_rows() == []


def test_claim_key_a_ticket_done_during_the_hook_is_refused(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    cfg = cfg_for(tmp_path, single(hooks, swap_body(fakebin, hooks, good("AB-1", **DONE))))
    body = claim_json(capsys, cfg, "claim", "AB-1", "--holder", "h", code=20)
    assert body["error"]["reason"] == "done" and claim_rows() == []


# -- claim KEY: a key that moves during the hook ---------------------------------------------


def test_claim_key_a_key_moved_during_the_hook_is_claimed_under_the_new_key_unasked(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    body_sh = swap_body(fakebin, hooks, good("NEW-1"), aliases={"AB-1": "NEW-1"})
    cfg = cfg_for(tmp_path, single(hooks, body_sh))
    body = claim_json(capsys, cfg, "claim", "AB-1", "--holder", "h")
    assert body["claim"]["key"] == "NEW-1" and body["claim"]["requested_keys"] == ["AB-1"]
    assert [r["key"] for r in claim_rows()] == ["NEW-1"]
    assert calls(hooks) == ["main:AB-1"]  # the hook was never asked about NEW-1


def test_claim_key_a_moved_key_is_checked_by_every_rule_under_the_new_key(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("NEW-1")
    sql(other_claim("NEW-1"))
    live(fakebin, good("AB-1"))
    body_sh = swap_body(fakebin, hooks, good("NEW-1"), aliases={"AB-1": "NEW-1"})
    cfg = cfg_for(tmp_path, single(hooks, body_sh))
    body = claim_json(capsys, cfg, "claim", "AB-1", "--holder", "h", code=20)
    assert body["error"]["reason"] == "claimed"
    assert [(r["key"], r["holder"]) for r in claim_rows()] == [("NEW-1", "other")]
    assert calls(hooks) == ["main:AB-1"]


# -- next --claim ----------------------------------------------------------------------------


def only_first(body: str) -> str:
    return f'if [ "$id" = "main:AB-1" ]; then {body}; fi'


def test_next_claim_a_ticket_done_during_the_hook_is_passed_over_with_its_reason(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pair()
    live_pair(fakebin)
    swap = swap_body(fakebin, hooks, good("AB-1", **P1, **DONE), good("AB-2", **P2))
    cfg = cfg_for(tmp_path, single(hooks, only_first(swap)))
    body = claim_json(capsys, cfg, "next", "--claim", "--holder", "h")
    assert body["claim"]["key"] == "AB-2"
    assert [(p["key"], p["reason"]) for p in body["passed_over"]] == [("AB-1", "done")]
    assert calls(hooks) == ["main:AB-1", "main:AB-2"]


def test_next_claim_a_ticket_claimed_by_another_during_the_hook_is_passed_over(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pair()
    live_pair(fakebin)
    body_sh = only_first(db_body(hooks, "claim", other_claim("AB-1")))
    cfg = cfg_for(tmp_path, single(hooks, body_sh))
    body = claim_json(capsys, cfg, "next", "--claim", "--holder", "h")
    assert body["claim"]["key"] == "AB-2"
    assert [(p["key"], p["reason"]) for p in body["passed_over"]] == [("AB-1", "claimed")]
    assert [r["key"] for r in claim_rows()] == ["AB-1", "AB-2"]


def test_next_claim_a_key_moved_during_the_hook_is_claimed_under_the_new_key_unasked(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    body_sh = swap_body(fakebin, hooks, good("NEW-1"), aliases={"AB-1": "NEW-1"})
    cfg = cfg_for(tmp_path, single(hooks, body_sh))
    body = claim_json(capsys, cfg, "next", "--claim", "--holder", "h")
    assert body["claim"]["key"] == "NEW-1" and [r["key"] for r in claim_rows()] == ["NEW-1"]
    assert calls(hooks) == ["main:AB-1"]


def test_next_claim_asks_the_hook_only_about_tickets_that_pass_a_read_after_the_last_hook(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pair()
    live_pair(fakebin)
    swap = swap_body(fakebin, hooks, good("AB-1", **P1), good("AB-2", **P2, **DONE))
    cfg = cfg_for(tmp_path, single(hooks, only_first(f"{swap}; echo no; exit 11")))
    body = claim_json(capsys, cfg, "next", "--claim", code=22)
    assert calls(hooks) == ["main:AB-1"]  # AB-2 became done during the first hook
    assert [(p["key"], p["reason"]) for p in body["passed_over"]] == [
        ("AB-1", "pre_claim_vetoed"),
        ("AB-2", "done"),
    ]


def test_next_claim_a_failed_reread_after_the_hook_passes_the_rest_over_as_read_failed(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pair()
    live_pair(fakebin)
    down = [{"match": ["get"], "exit": 12, "stdout": "down"}]
    swap = swap_body(fakebin, hooks, good("AB-1", **P1), good("AB-2", **P2), responses=down)
    cfg = cfg_for(tmp_path, single(hooks, only_first(f"{swap}; echo no; exit 11")))
    body = claim_json(capsys, cfg, "next", "--claim", code=22)
    assert [(p["key"], p["reason"]) for p in body["passed_over"]] == [
        ("AB-1", "pre_claim_vetoed"),
        ("AB-2", "read_failed"),
    ]
    assert claim_rows() == []


def test_next_claim_keeps_hook_warnings_only_for_the_claimed_ticket(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pair()
    live_pair(fakebin)
    swap = swap_body(fakebin, hooks, good("AB-1", **P1, **DONE), good("AB-2", **P2))
    first = script(hooks, "a.sh", only_first(f"{swap}; exit 3"))  # fails open, then ineligible
    cfg = cfg_for(tmp_path, hook_config([(str(first), "")]))
    body = claim_json(capsys, cfg, "next", "--claim", "--holder", "h")
    assert body["claim"]["key"] == "AB-2"
    assert body["warnings"] == []  # AB-1's failed hook belongs to a ticket that was not claimed


# -- the per-command budget ------------------------------------------------------------------


def one_entry() -> Any:
    return validate_config(
        {"ticketctl": {"default_site": "main"}, "hooks": {"pre-claim": [{"cmd": "true"}]}}
    )


def clock_of(step: float) -> Any:
    state = {"now": 0.0, "calls": 0}

    def clock() -> float:
        state["calls"] += 1
        if state["calls"] % 2 == 0:  # the end of an entry: it took ``step`` seconds
            state["now"] += step
        return state["now"]

    return clock


def test_entries_after_the_budget_is_spent_do_not_run_and_fail_open(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    entries = [(str(script(hooks, f"{n}.sh", "exit 0")), "") for n in "abc"]
    cfg = cfg_for(tmp_path, hook_config(entries))
    monkeypatch.setattr(preclaim, "_clock", clock_of(40.0))
    body = claim_json(capsys, cfg, "claim", "AB-1")
    assert calls(hooks) == ["main:AB-1", "main:AB-1"]  # the third entry never ran
    (warning,) = body["warnings"]
    assert warning["code"] == "pre_claim_failed" and "budget exhausted" in warning["message"]
    assert [r["key"] for r in claim_rows()] == ["AB-1"]


def test_several_entries_left_after_the_budget_is_spent_warn_once(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    entries = [(str(script(hooks, f"{n}.sh", "exit 0")), "") for n in "abcd"]
    cfg = cfg_for(tmp_path, hook_config(entries))
    monkeypatch.setattr(preclaim, "_clock", clock_of(70.0))
    body = claim_json(capsys, cfg, "claim", "AB-1")
    assert calls(hooks) == ["main:AB-1"]
    assert len(body["warnings"]) == 1


def test_the_budget_is_shared_by_all_candidates_of_next_claim(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    seed_pair()
    live_pair(fakebin)
    cfg = cfg_for(tmp_path, single(hooks, VETO))
    monkeypatch.setattr(preclaim, "_clock", clock_of(70.0))
    body = claim_json(capsys, cfg, "next", "--claim", "--holder", "h")
    assert calls(hooks) == ["main:AB-1"]  # AB-1 vetoed after spending all of it; AB-2 fails open
    assert body["claim"]["key"] == "AB-2"
    assert [w["code"] for w in body["warnings"]] == ["pre_claim_failed"]


def test_next_claim_after_the_budget_is_spent_makes_no_extra_read_and_warns_once(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    seed_pair()
    live_pair(fakebin)
    entries = [(str(script(hooks, f"{n}.sh", VETO)), "") for n in "ab"]
    cfg = cfg_for(tmp_path, hook_config(entries))
    reads: list[list[str]] = []
    real = nextclaim._read

    def spy(ctx: Any, site: str, keys: Any) -> Any:
        reads.append(list(keys))
        return real(ctx, site, keys)

    monkeypatch.setattr(nextclaim, "_read", spy)
    monkeypatch.setattr(preclaim, "_clock", clock_of(70.0))
    body = claim_json(capsys, cfg, "next", "--claim", "--holder", "h")
    assert body["claim"]["key"] == "AB-2"
    # the batch, then the rest of it after AB-1's hook; AB-2's hook is skipped, so no read of it
    assert reads == [["AB-1", "AB-2"], ["AB-2"]]
    assert [w["message"] for w in body["warnings"]].count(body["warnings"][0]["message"]) == 1
    assert len(body["warnings"]) == 1


def test_an_entry_timeout_is_cut_to_what_is_left_of_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[float] = []

    def run(argv: list[str], **kw: Any) -> Any:
        seen.append(kw["timeout"])
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(preclaim.gateway, "run", run)
    cfg = one_entry()
    preclaim.check(
        cfg, site="main", key="AB-1", board=None, holder=None, ttl_s=60, budget=preclaim.Budget(3.0)
    )
    assert seen == [3.0]  # the entry's own 5 s, cut to the 3 s left


# -- failures before any entry runs; earlier warnings on a veto ---------------------------------


def test_a_payload_that_cannot_be_built_fails_open_without_running_an_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*args: Any, **kw: Any) -> Any:
        raise ValueError("bad id")

    ran: list[int] = []
    monkeypatch.setattr(preclaim.outbox, "pre_claim_payload", boom)
    monkeypatch.setattr(preclaim.gateway, "run", lambda *a, **k: ran.append(1))
    cfg = one_entry()
    verdict = preclaim.check(cfg, site="main", key="AB-1", board=None, holder=None, ttl_s=60)
    assert not verdict.vetoed and ran == []
    assert [w["code"] for w in verdict.warnings] == ["pre_claim_failed"]
    assert "could not run" in verdict.warnings[0]["message"]


def test_a_veto_still_tells_the_earlier_entries_failures_on_stderr(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.manualhelpers import run

    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    first = script(hooks, "a.sh", "exit 3")
    second = script(hooks, "b.sh", VETO)
    cfg = cfg_for(tmp_path, hook_config([(str(first), ""), (str(second), "")]))
    code, _, err = run(capsys, cfg, "claim", "AB-1")
    assert code == 11
    lines = err.splitlines()
    assert "pre-claim hook failed for AB-1" in lines[0] and "vetoed" in lines[-1]


def test_quiet_hides_the_earlier_failure_notes_but_a_veto_still_exits_11_with_its_error(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.manualhelpers import run

    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    first = script(hooks, "a.sh", "exit 3")
    second = script(hooks, "b.sh", VETO)
    cfg = cfg_for(tmp_path, hook_config([(str(first), ""), (str(second), "")]))
    code, _, err = run(capsys, cfg, "claim", "AB-1", "--quiet")
    assert code == 11
    assert "pre-claim hook failed" not in err  # the notes are hidden by --quiet
    assert err.splitlines()[-1].endswith("vetoed by the pre-claim hook: frozen for release")


def test_a_refusal_after_the_hook_still_tells_the_earlier_failures_on_stderr(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.manualhelpers import run

    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    body_sh = f"{db_body(hooks, 'claim', other_claim('AB-1'))}; exit 3"
    cfg = cfg_for(tmp_path, single(hooks, body_sh))
    code, _, err = run(capsys, cfg, "claim", "AB-1", "--holder", "h")
    assert code == 20 and "pre-claim hook failed for AB-1" in err.splitlines()[0]
