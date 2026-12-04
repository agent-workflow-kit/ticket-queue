"""The synchronous ``pre-claim`` hook (issue #46): veto, fail-open, where it runs, what it sees."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.claimhelpers import claim_rows, good, live
from tests.fakes import FakeBins
from tests.helpers import validate_against
from tests.manualhelpers import config_file, run
from tests.outboxhelpers import dies
from tests.preclaimhelpers import SENTINEL, VETO, calls, hook_config, payloads, script, single
from tests.readhelpers import add_claim, seed_ok, sql
from tests.test_hidden_side_channel import tombstone
from tests.tuihelpers import make_ctx
from ticket_queue.config import validate_config
from ticket_queue.exitcodes import ERROR_EXIT
from ticket_queue.tui import actions


@pytest.fixture
def hooks(tmp_path: Path) -> Path:
    path = tmp_path / "hooks"
    path.mkdir()
    return path


def claim_json(
    capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str, code: int = 0
) -> dict[str, Any]:
    got, out, _ = run(capsys, cfg, *argv, "--json")
    assert got == code, out
    body = json.loads(out)
    schema = "cli/error.json" if got in (10, 11, 20, 21) else None
    if schema is None:
        batch = argv[0] == "claim" and "AB-2" in argv and "--renew" in argv
        schema = "cli/next.json" if argv[0] == "next" else "cli/claim.json"
        schema = "cli/claim-batch.json" if batch else schema
    validate_against(schema, body)
    return body  # type: ignore[no-any-return]


def cfg_for(tmp_path: Path, text: str) -> Path:
    return config_file(tmp_path, text)


def seed_pair(a: str = "AB-1", b: str = "AB-2") -> None:
    seed_ok(a, priority={"name": "P1", "rank": 1})
    seed_ok(b, priority={"name": "P2", "rank": 2})


def live_pair(fakebin: FakeBins) -> None:
    live(
        fakebin,
        good("AB-1", priority={"name": "P1", "rank": 1}),
        good("AB-2", priority={"name": "P2", "rank": 2}),
    )


# -- claim KEY ------------------------------------------------------------------------------


def test_exit_code_11_is_the_veto_code() -> None:
    assert ERROR_EXIT["vetoed"] == 11


def test_the_log_validator_and_the_schema_list_the_same_error_codes() -> None:
    from ticket_queue import logs

    root = Path(__file__).resolve().parent.parent
    codes = json.loads((root / "schemas" / "defs.json").read_text())["$defs"]["error_code"]["enum"]
    assert logs._ERROR_CODES == codes


def test_a_passing_hook_lets_the_claim_through_with_the_minimal_payload(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1", title=SENTINEL)
    live(fakebin, good("AB-1", title=SENTINEL, description=SENTINEL))
    cfg = cfg_for(tmp_path, single(hooks, "exit 0"))
    body = claim_json(
        capsys, cfg, "claim", "AB-1", "--holder", "h1", "--label", f"x={SENTINEL[:5]}"
    )
    assert body["claim"]["holder"] == "h1" and body["warnings"] == []
    assert calls(hooks) == ["main:AB-1"]
    (payload,) = payloads(hooks)
    validate_against("hooks/pre-claim.json", payload)
    assert set(payload) == {
        "tool", "hook", "event_ts", "object_type", "object_id", "board", "key", "site",
        "holder", "ttl_s",
    }  # fmt: skip
    assert payload["hook"] == "pre-claim" and payload["holder"] == "h1"
    assert "SENTINEL" not in json.dumps(payload) and "ignore" not in json.dumps(payload)


def test_a_veto_exits_11_with_the_hooks_reason_and_writes_nothing(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    cfg = cfg_for(tmp_path, single(hooks, VETO))
    body = claim_json(capsys, cfg, "claim", "AB-1", "--holder", "h", code=11)
    err = body["error"]
    assert err["code"] == "vetoed" and err["reason"] == "pre_claim"
    assert err["details"] == {
        "key": "AB-1",
        "hook": "pre-claim",
        "hook_reason": "frozen for release",
    }
    assert "frozen for release" in err["message"]
    assert claim_rows() == [] and sql("SELECT 1 FROM events") == []
    assert sql("SELECT 1 FROM skips") == []


def test_the_veto_reason_is_one_sanitized_bounded_line(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    body = "printf '\\033[2J'; head -c 5000 /dev/zero | tr '\\0' x; echo; echo second; exit 11"
    cfg = cfg_for(tmp_path, single(hooks, body))
    err = claim_json(capsys, cfg, "claim", "AB-1", code=11)["error"]
    reason = err["details"]["hook_reason"]
    assert "\x1b" not in reason and "\x1b" not in err["message"] and "second" not in reason
    assert len(reason) <= 200


def test_a_veto_with_no_output_has_a_null_reason(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    cfg = cfg_for(tmp_path, single(hooks, "exit 11"))
    err = claim_json(capsys, cfg, "claim", "AB-1", code=11)["error"]
    assert err["details"]["hook_reason"] is None


def test_a_second_entry_vetoes_after_a_first_passes_and_a_veto_stops_the_rest(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    first = script(hooks, "a.sh", "exit 0")
    second = script(hooks, "b.sh", VETO)
    third = script(hooks, "c.sh", "exit 0")
    text = hook_config([(str(first), ""), (str(second), ""), (str(third), "")])
    claim_json(capsys, cfg_for(tmp_path, text), "claim", "AB-1", code=11)
    assert calls(hooks) == ["main:AB-1", "main:AB-1"]  # a and b ran, c did not


FAILURES = {
    "crash": "exit 3",
    "exit1": "exit 1",
    "exit2": "exit 2",
    "killed": "kill -9 $$",
    "flood_then_veto": "yes xxxxxxxxxxxxxxxx | head -c 3000000; exit 11",
}


@pytest.mark.parametrize("name", sorted(FAILURES))
def test_a_failing_hook_fails_open_with_a_warning(
    name: str,
    tmp_path: Path,
    hooks: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    cfg = cfg_for(tmp_path, single(hooks, FAILURES[name]))
    body = claim_json(capsys, cfg, "claim", "AB-1", "--holder", "h")
    assert [r["key"] for r in claim_rows()] == ["AB-1"]
    (warning,) = body["warnings"]
    assert warning["code"] == "pre_claim_failed" and warning["key"] == "AB-1"
    assert calls(hooks) == ["main:AB-1"]


def test_a_missing_or_non_executable_hook_fails_open(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")
    live(fakebin, good("AB-1"), good("AB-2"))
    plain = hooks / "plain.sh"
    plain.write_text("#!/bin/sh\nexit 11\n")
    plain.chmod(0o644)
    text = hook_config([(str(plain), ""), (str(hooks / "missing.sh"), "")])
    body = claim_json(capsys, cfg_for(tmp_path, text), "claim", "AB-1")
    assert [w["code"] for w in body["warnings"]] == ["pre_claim_failed", "pre_claim_failed"]
    assert [r["key"] for r in claim_rows()] == ["AB-1"]


def test_text_mode_prints_the_failure_note_on_stderr(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    cfg = cfg_for(tmp_path, single(hooks, "exit 3"))
    code, out, err = run(capsys, cfg, "claim", "AB-1")
    assert code == 0 and out.startswith("claimed AB-1")
    assert "pre-claim hook" in err and "AB-1" in err


def test_a_hung_hook_is_killed_with_its_group_and_the_claim_proceeds(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    body = f"echo $$ > {hooks}/leader\nsleep 300 &\necho $! > {hooks}/child\nwait"
    cfg = cfg_for(tmp_path, single(hooks, body, timeout="2s"))
    out = claim_json(capsys, cfg, "claim", "AB-1")
    assert [r["key"] for r in claim_rows()] == ["AB-1"]
    assert out["warnings"][0]["code"] == "pre_claim_failed"
    assert "timed out" in out["warnings"][0]["message"]
    for name in ("leader", "child"):
        assert dies(int((hooks / name).read_text())), name


def test_a_hook_that_reads_stdin_to_the_end_gets_eof(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    cfg = cfg_for(tmp_path, single(hooks, "cat > /dev/null; exit 0"))
    assert claim_json(capsys, cfg, "claim", "AB-1")["warnings"] == []


def test_the_hook_environment_is_the_hook_environment(
    tmp_path: Path,
    hooks: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TICKETCTL_TOKEN", "secret-token")
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    cfg = cfg_for(tmp_path, single(hooks, f"env > {hooks}/env.txt"))
    claim_json(capsys, cfg, "claim", "AB-1")
    env = (hooks / "env.txt").read_text()
    assert "TICKET_QUEUE_HOOK=pre-claim" in env
    assert "TICKET_QUEUE_ID=main:AB-1" in env
    assert "TICKET_QUEUE_OBJECT_TYPE=ticket" in env
    assert "secret-token" not in env and "TICKETCTL_" not in env


def test_no_store_lock_is_held_while_the_hook_runs(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    probe = hooks / "probe.py"
    probe.write_text(
        "import os, sqlite3, sys\n"
        "path = os.path.join(os.environ['XDG_STATE_HOME'], 'ticket-queue', 'state.db')\n"
        "db = sqlite3.connect(path, timeout=0.2, isolation_level=None)\n"
        "try:\n"
        "    db.execute('BEGIN IMMEDIATE'); db.execute('ROLLBACK'); res = 'free'\n"
        "except sqlite3.OperationalError as exc:\n"
        "    res = 'locked: %s' % exc\n"
        f"open({str(hooks / 'lock.txt')!r}, 'w').write(res)\n"
    )
    wrapper = script(hooks, "hook.sh", f"{sys.executable} {probe}")
    cfg = cfg_for(tmp_path, hook_config([(str(wrapper), "")]))
    claim_json(capsys, cfg, "claim", "AB-1")
    assert (hooks / "lock.txt").read_text() == "free"


# -- what never runs the hook ---------------------------------------------------------------


def test_renewals_never_run_the_hook(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")
    add_claim("AB-1", holder="h")
    add_claim("AB-2", holder="h")
    live(fakebin, good("AB-1"), good("AB-2"))
    cfg = cfg_for(tmp_path, single(hooks, VETO))
    claim_json(capsys, cfg, "claim", "AB-1", "--holder", "h")  # plain renewal
    claim_json(capsys, cfg, "claim", "AB-1", "--holder", "h", "--renew")
    claim_json(capsys, cfg, "claim", "AB-1", "AB-2", "--holder", "h", "--renew")
    assert calls(hooks) == []


def test_a_renew_without_a_claim_is_refused_before_any_hook(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    cfg = cfg_for(tmp_path, single(hooks, VETO))
    body = claim_json(capsys, cfg, "claim", "AB-1", "--holder", "h", "--renew", code=20)
    assert body["error"]["reason"] == "not_held" and calls(hooks) == []


def test_dry_run_never_runs_the_hook(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pair()
    live_pair(fakebin)
    cfg = cfg_for(tmp_path, single(hooks, VETO))
    claim_json(capsys, cfg, "claim", "AB-1", "--dry-run")
    body = claim_json(capsys, cfg, "next", "--claim", "--dry-run")
    assert body["claim"]["key"] == "AB-1" and calls(hooks) == [] and claim_rows() == []


def test_a_ticket_another_holder_has_claimed_is_refused_before_the_hook(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="other")
    live(fakebin, good("AB-1"))
    cfg = cfg_for(tmp_path, single(hooks, VETO))
    claim_json(capsys, cfg, "claim", "AB-1", "--holder", "h", code=20)
    assert calls(hooks) == []


def test_hidden_and_unknown_keys_are_answered_as_before_and_never_reach_the_hook(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    tombstone("SECRET-1")
    seed_ok("SECRET-2")  # stored in full: only the current config hides it
    live(fakebin, good("AB-1"))
    cfg = cfg_for(tmp_path, single(hooks, VETO, extra="hidden:\n  projects: [SECRET]\n"))
    for key in ("SECRET-1", "SECRET-2"):
        body = claim_json(capsys, cfg, "claim", key, code=20)
        assert body["error"]["reason"] == "hidden"
    claim_json(capsys, cfg, "claim", "NOPE-1", code=10)
    assert calls(hooks) == []


# -- next --claim ---------------------------------------------------------------------------


VETO_FIRST = 'if [ "$TICKET_QUEUE_ID" = "main:AB-1" ] && [ ! -e FLAG ]; then echo nope; exit 11; fi'


def test_next_claim_passes_over_a_vetoed_candidate_and_retries_it_next_time(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pair()
    live_pair(fakebin)
    flag = hooks / "allow"
    cfg = cfg_for(tmp_path, single(hooks, VETO_FIRST.replace("FLAG", str(flag))))
    body = claim_json(capsys, cfg, "next", "--claim", "--holder", "h")
    assert body["claim"]["key"] == "AB-2"
    assert body["passed_over"] == [
        {
            "key": "AB-1", "site": "main", "requested_keys": [],
            "outcome": "claim_skipped", "reason": "pre_claim_vetoed",
        }
    ]  # fmt: skip
    assert calls(hooks) == ["main:AB-1", "main:AB-2"]
    assert sql("SELECT 1 FROM skips") == []  # no persistent skip
    flag.write_text("")
    again = claim_json(capsys, cfg, "next", "--claim", "--holder", "h2")
    assert again["claim"]["key"] == "AB-1" and again["passed_over"] == []


def test_next_claim_with_every_candidate_vetoed_exits_22(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pair()
    live_pair(fakebin)
    cfg = cfg_for(tmp_path, single(hooks, VETO))
    body = claim_json(capsys, cfg, "next", "--claim", code=22)
    assert body["empty"] is True and body["claim"] is None
    assert [p["reason"] for p in body["passed_over"]] == ["pre_claim_vetoed"] * 2
    assert claim_rows() == [] and sql("SELECT 1 FROM events") == []


def test_next_claim_fails_open_and_warns_for_a_crashing_hook(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pair()
    live_pair(fakebin)
    cfg = cfg_for(tmp_path, single(hooks, "exit 7"))
    body = claim_json(capsys, cfg, "next", "--claim")
    assert body["claim"]["key"] == "AB-1"
    assert [w["code"] for w in body["warnings"]] == ["pre_claim_failed"]
    assert body["warnings"][0]["key"] == "AB-1"


def test_next_claim_runs_the_hook_after_the_live_read_and_only_for_eligible_tickets(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_pair()
    done = {"status": {"name": "Done", "category": "done"}}
    live(
        fakebin,
        good("AB-1", priority={"name": "P1", "rank": 1}, **done),
        good("AB-2", priority={"name": "P2", "rank": 2}),
    )
    cfg = cfg_for(tmp_path, single(hooks, "exit 0"))
    body = claim_json(capsys, cfg, "next", "--claim")
    assert body["claim"]["key"] == "AB-2" and calls(hooks) == ["main:AB-2"]
    assert body["passed_over"][0]["reason"] == "done"


def test_the_hook_call_count_is_the_same_with_and_without_hidden_tickets(
    tmp_path: Path, hooks: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    seen: list[list[str]] = []
    for with_hidden in (False, True):
        world = tmp_path / f"world{with_hidden}"
        (world / "h").mkdir(parents=True)
        monkeypatch.setenv("XDG_STATE_HOME", str(world / "state"))
        seed_pair()
        if with_hidden:
            tombstone("SECRET-1")
            seed_ok("SECRET-2", priority={"name": "P0", "rank": 0})
        live(fakebin, good("AB-1", priority={"name": "P1", "rank": 1}),
             good("AB-2", priority={"name": "P2", "rank": 2}))  # fmt: skip
        text = single(world / "h", VETO, extra="hidden:\n  projects: [SECRET]\n")
        cfg = config_file(world, text)
        body = claim_json(capsys, cfg, "next", "--claim", code=22)
        assert [p["key"] for p in body["passed_over"]] == ["AB-1", "AB-2"]
        seen.append(calls(world / "h"))
    assert seen[0] == seen[1] == ["main:AB-1", "main:AB-2"]


# -- config ---------------------------------------------------------------------------------


def base_cfg(**hooks: Any) -> dict[str, Any]:
    return {"ticketctl": {"default_site": "main"}, "hooks": {"pre-claim": hooks["entries"]}}


def test_the_default_timeout_is_five_seconds() -> None:
    cfg = validate_config(base_cfg(entries=[{"cmd": "true"}]))
    assert cfg.hooks.pre_claim[0].timeout == 5


@pytest.mark.parametrize(
    "entry",
    [
        {"cmd": "true", "async": True},
        {"cmd": "true", "timeout": 61},
        {"cmd": "true", "timeout": "2m"},
        {"cmd": "true", "timeout": 0},
        {"cmd": "true", "on_error": "deny"},
        {"cmd": ""},
    ],
)
def test_invalid_pre_claim_entries_are_refused(entry: dict[str, Any]) -> None:
    with pytest.raises(Exception):  # noqa: B017,PT011 - the loader's own error type
        validate_config(base_cfg(entries=[entry]))


@pytest.mark.parametrize("timeout", [1, 60, "500ms", "60s"])
def test_valid_pre_claim_timeouts(timeout: Any) -> None:
    validate_config(base_cfg(entries=[{"cmd": "true", "timeout": timeout}]))


# -- TUI ------------------------------------------------------------------------------------


def test_the_tui_claim_action_reports_a_veto_as_a_message(
    tmp_path: Path, hooks: Path, fakebin: FakeBins
) -> None:
    from tests.test_tui_actions import target

    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    ctx = make_ctx(tmp_path, config=single(hooks, VETO))
    result = actions.claim(ctx, target("AB-1"))
    assert not result.ok and "vetoed" in result.message and "frozen" in result.message
    assert claim_rows() == []


__all__ = ["dies"]
