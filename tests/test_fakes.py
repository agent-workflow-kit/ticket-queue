"""The fake siblings: canned output validates against the pinned schemas and matches the real
programs' grammar, exit codes and output shapes."""

from __future__ import annotations

import json
import os
import signal
import subprocess
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from tests import pinned
from tests.fakes import FakeBins, ticket
from tests.test_pinned_schemas import RECORDED

TICKETS = [
    ticket("ABC-1", updated="2026-11-01T00:00:00Z"),
    ticket("ABC-2", labels=["a", "b"], status={"name": "Done", "category": "done"}),
    ticket("XYZ-3", assignee={"account_id": "acct-me", "display_name": "Me"}),
]


def tc(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["ticketctl", *args],
        capture_output=True,
        text=True,
        stdin=None if stdin else subprocess.DEVNULL,
        input=stdin,
        timeout=30,
    )


def cs(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["claude-session", *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )


def jtc(*args: str) -> tuple[int, Any]:
    done = tc("--json", *args)
    return done.returncode, json.loads(done.stdout)


# --- ticketctl: every canned output validates ------------------------------------------


def test_version_and_whoami(fakebin: FakeBins) -> None:
    assert tc("--version").stdout == "ticketctl 0.42.2\n"
    code, out = jtc("whoami")
    assert code == 0
    pinned.validate(out, "ticketctl/cli/whoami.json")
    assert out["source"] == "cache" and jtc("whoami", "--refresh")[1]["source"] == "provider"


def test_search_pages_with_a_cursor_and_validates(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=TICKETS)
    code, first = jtc("search", "--project", "ABC", "--limit", "1", "--count")
    assert code == 0 and first["truncated"] and first["next"] and first["count"] == 2
    pinned.validate(first, "ticketctl/cli/search.json")
    _, second = jtc("search", "--project", "ABC", "--limit", "1", "--cursor", first["next"])
    assert [t["key"] for t in second["tickets"]] == ["ABC-2"] and second["next"] is None
    pinned.validate(second, "ticketctl/cli/search.json")


def test_search_filters_and_fields_projection(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=TICKETS)
    _, out = jtc("search", "--status-category", "new", "--assignee", "me", "--fields", "key,title")
    assert out["tickets"] == [{"key": "XYZ-3", "site": "main", "title": "Ticket XYZ-3"}]
    _, out = jtc("search", "--label", "a", "--label", "b", "--project", "ABC")
    assert [t["key"] for t in out["tickets"]] == ["ABC-2"]
    _, out = jtc("search", "--assignee", "none", "--project", "ABC", "--order-by", "updated:desc")
    assert [t["key"] for t in out["tickets"]] == ["ABC-2", "ABC-1"]


@pytest.mark.parametrize(
    ("args", "exit_code", "reason"),
    [
        (["search"], 2, "missing_option"),
        (["search", "--jql", "x", "--project", "A"], 2, "invalid_combination"),
        (["search", "--project", "A", "--limit", "501"], 22, "invalid_value"),
        (["search", "--project", "A", "--limit", "0"], 22, "invalid_value"),
        (["search", "--project", "A", "--fields", "bogus"], 22, "unknown_field"),
        (["search", "--project", "A", "--cursor", "!!"], 22, "cursor_invalid"),
        (["search", "--project", "A", "--site", "nope"], 22, "unknown_site"),
        (["get"], 2, "invalid_argument"),
        (["get", "not a key"], 22, "invalid_key"),
        (["bogus"], 2, "invalid_argument"),
        ([], 2, "invalid_argument"),
        (["whoami", "--verbose", "--quiet"], 2, "invalid_combination"),
        (["fields"], 2, "invalid_argument"),
    ],
)
def test_error_envelopes_match_the_real_programs_codes(
    fakebin: FakeBins, args: list[str], exit_code: int, reason: str
) -> None:
    done = tc("--json", *args)
    assert done.returncode == exit_code
    out = json.loads(done.stdout)
    pinned.validate(out, "ticketctl/cli/error.json")
    assert out["error"]["reason"] == reason
    assert done.stderr.startswith("ticketctl: error: ")


def test_a_cursor_from_another_query_is_refused(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=TICKETS)
    _, page = jtc("search", "--project", "ABC", "--limit", "1")
    code, out = jtc("search", "--project", "XYZ", "--cursor", page["next"])
    assert code == 22 and out["error"]["reason"] == "cursor_invalid"


def test_get_all_some_none_and_single(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "ticketctl",
        tickets=TICKETS,
        aliases={"OLD-1": "ABC-1"},
        key_errors={"ABC-2": {"exit": 12, "code": "forbidden"}},
    )
    code, out = jtc("get", "ABC-1", "xyz-3")
    assert code == 0 and [t["key"] for t in out["tickets"]] == ["ABC-1", "XYZ-3"]
    pinned.validate(out, "ticketctl/cli/get.json")
    code, out = jtc("get", "ABC-1", "NOPE-9", "ABC-2")
    assert code == 0 and [e["key"] for e in out["errors"]] == ["NOPE-9", "ABC-2"]
    assert [e["error"]["code"] for e in out["errors"]] == ["not_found", "forbidden"]
    pinned.validate(out, "ticketctl/cli/get.json")
    code, out = jtc("get", "NOPE-9", "NOPE-8")  # none readable: the first error, details.errors
    assert code == 10 and out["error"]["code"] == "not_found"
    assert [e["key"] for e in out["error"]["details"]["errors"]] == ["NOPE-9", "NOPE-8"]
    pinned.validate(out, "ticketctl/cli/error.json")
    code, out = jtc("get", "NOPE-9")  # single key: the plain envelope
    assert code == 10 and out["error"]["details"] is None
    code, out = jtc("get", "OLD-1")
    assert out["tickets"][0]["key"] == "ABC-1" and out["tickets"][0]["requested_key"] == "OLD-1"
    code, out = jtc("get", *[f"ABC-{i}" for i in range(1, 52)])
    assert code == 22 and out["error"]["reason"] == "invalid_value"


def test_fields_check_and_rejected_fields(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "ticketctl",
        field_problems=[{"logical": "estimate", "problem": "missing"}],
        reject_fields=["description"],
        tickets=TICKETS,
    )
    code, out = jtc("fields", "check")
    assert code == 0
    pinned.validate(out, "ticketctl/cli/fields-check.json")
    code, out = jtc("search", "--project", "ABC", "--fields", "key,description")
    assert code == 22 and out["error"]["reason"] == "invalid_value"


def test_global_flags_are_accepted_before_and_after_the_subcommand(fakebin: FakeBins) -> None:
    for args in (["--json", "--site", "main", "whoami"], ["whoami", "--json", "--site", "main"]):
        done = tc(*args)
        assert done.returncode == 0 and json.loads(done.stdout)["site"] == "main"


def test_output_is_one_sorted_ascii_line(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=[ticket("ABC-1", title="é☃")])
    done = tc("--json", "get", "ABC-1")
    assert done.stdout.count("\n") == 1 and done.stdout.isascii()
    assert (
        done.stdout == json.dumps(json.loads(done.stdout), sort_keys=True, ensure_ascii=True) + "\n"
    )


def test_unimplemented_real_commands_fail_loudly(fakebin: FakeBins) -> None:
    done = tc("--json", "transition", "ABC-1")
    assert done.returncode == 1 and json.loads(done.stdout)["error"]["code"] == "internal"


def test_a_gated_response_blocks_until_the_test_opens_the_gate(fakebin: FakeBins) -> None:
    gated = {"match": ["whoami"], "gate": True, "stdout": {"x": 1}, "unchecked": True}
    fakebin.scenario("ticketctl", responses=[gated])
    procs = [
        subprocess.Popen(
            ["ticketctl", "whoami"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        for _ in range(2)
    ]
    try:
        assert sorted(fakebin.wait_gated("ticketctl", count=2)) == sorted(p.pid for p in procs)
        assert all(p.poll() is None for p in procs)  # both sit in the gate: neither has answered
        fakebin.open_gate("ticketctl")
        results = [p.communicate(timeout=60) for p in procs]
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=30)
    assert [p.returncode for p in procs] == [0, 0]
    assert all(json.loads(out) == {"x": 1} for out, _ in results)


def test_sigint_exits_130_like_the_real_program(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", responses=[{"match": ["whoami"], "sleep": 30}])
    proc = subprocess.Popen(["ticketctl", "whoami"], stderr=subprocess.PIPE, text=True)
    [pid] = fakebin.wait_ready("ticketctl")
    assert pid == proc.pid
    proc.send_signal(signal.SIGINT)
    assert proc.wait(timeout=60) == 130
    assert proc.stderr is not None and proc.stderr.read() == "ticketctl: interrupted\n"
    proc.stderr.close()


def test_canned_responses_are_validated_when_written(fakebin: FakeBins) -> None:
    drifted = {
        "site": "main",
        "account_id": "a",
        "display_name": None,
        "source": "cache",
        "extra": 1,
    }
    with pytest.raises(jsonschema.ValidationError):
        fakebin.scenario(
            "ticketctl",
            responses=[
                {"match": ["whoami"], "stdout": drifted, "schema": "ticketctl/cli/whoami.json"}
            ],
        )
    with pytest.raises(AssertionError, match="needs a pinned schema"):
        fakebin.scenario("ticketctl", responses=[{"match": ["whoami"], "stdout": {"site": "x"}}])
    with pytest.raises(jsonschema.ValidationError):
        fakebin.scenario("ticketctl", tickets=[{"key": "bad key", "site": "main"}])
    good = {"site": "main", "account_id": "a", "display_name": None, "source": "cache"}
    fakebin.scenario(
        "ticketctl",
        responses=[{"match": ["whoami"], "stdout": good, "schema": "ticketctl/cli/whoami.json"}],
    )
    assert jtc("whoami")[1] == good


def test_canned_response_times_are_consumed(fakebin: FakeBins) -> None:
    err = {
        "error": {
            "code": "rate_limited",
            "message": "m",
            "reason": None,
            "retryable": True,
            "retry_after_s": 5,
            "outcome_unknown": False,
            "site": None,
            "key": None,
            "details": None,
        }
    }
    fakebin.scenario(
        "ticketctl", responses=[{"match": ["whoami"], "exit": 12, "stdout": err, "times": 1}]
    )
    assert jtc("whoami")[0] == 12
    assert jtc("whoami")[0] == 0


@pytest.mark.parametrize("tool", ["ticketctl", "claude-session"])
def test_canned_response_counts_survive_concurrent_invocations(
    fakebin: FakeBins, tool: str
) -> None:
    match = ["whoami"] if tool == "ticketctl" else ["list"]
    fakebin.scenario(
        tool,
        responses=[{"match": match, "exit": 12, "stdout": "busy", "times": 8, "unchecked": True}],
    )
    procs = [
        subprocess.Popen(
            [tool, *match],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(8)
    ]
    try:
        codes = [p.wait(timeout=60) for p in procs]
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=30)
    assert codes == [12] * 8  # no count was lost: all 8 uses were served
    after = subprocess.run([tool, *match], capture_output=True, text=True, timeout=30)
    assert after.returncode != 12  # and the 9th is past ``times``


def test_stdin_is_logged_only_when_an_argument_is_dash(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=TICKETS)
    tc("--json", "search", "--jql-file", "-", stdin="project = X")
    tc("--json", "whoami")
    rows = fakebin.invocations("ticketctl")
    assert rows[0]["stdin"] == "project = X" and rows[1]["stdin"] is None
    assert "HOME" in rows[0]["env"]


# --- claude-session --------------------------------------------------------------------

START = [
    "start",
    "--kind",
    "rank",
    "--mode",
    "headless",
    "--skill",
    "s",
    "--label",
    "owner=ticket-queue",
    "--env-allowlist-only",
    "PATH",
    "--timeout",
    "150",
    "--json",
]


def test_start_exec_status_list_stop_forget_validate_and_match_the_real_shape(
    fakebin: FakeBins, tmp_path: Path
) -> None:
    started = json.loads(cs(*START).stdout)
    pinned.validate(started, "claude-session/cli/start.json")
    assert set(started) == set(RECORDED["start"])
    assert started["required_env_names"] == ["PATH"] and started["argv"][1:3] == [
        "exec",
        "--session-id",
    ]
    sid = started["csession_id"]
    pending = json.loads(cs("status", sid, "--json").stdout)
    pinned.validate(pending, "claude-session/cli/status.json")
    assert pending["state"] == "starting" and pending["pending"] is True
    fakebin.scenario(
        "claude-session",
        artifact={"name": "ranking.json", "path": "/x/ranking.json", "sha256": "0" * 64, "size": 3},
    )
    outfile = tmp_path / "outcome.json"
    done = cs("exec", "--session-id", sid, "--run", "1", "--outcome-file", str(outfile), "--json")
    outcome = json.loads(done.stdout)
    assert done.returncode == 0 and json.loads(outfile.read_text()) == outcome
    pinned.validate(outcome, "claude-session/cli/exec.json")
    assert (
        set(outcome) == set(RECORDED["exec"])
        and outcome["report"]["artifact"]["name"] == "ranking.json"
    )
    status = json.loads(cs("status", sid, "--json").stdout)
    pinned.validate(status, "claude-session/cli/status.json")
    assert set(status) == set(RECORDED["status"]) and set(status["run"]) == set(
        RECORDED["status"]["run"]
    )
    listing = json.loads(
        cs("list", "--kind", "rank", "--label", "owner=ticket-queue", "--json").stdout
    )
    pinned.validate(listing, "claude-session/cli/list.json")
    assert set(listing["sessions"][0]) == set(RECORDED["list"]["sessions"][0])
    stopped = json.loads(cs("stop", sid, "--grace", "2s", "--json").stdout)
    pinned.validate(stopped, "claude-session/cli/stop.json")
    assert stopped["already_final"] is True and set(stopped) == set(RECORDED["stop"])
    forgotten = json.loads(cs("forget", sid, "--json").stdout)
    pinned.validate(forgotten, "claude-session/cli/forget.json")
    assert json.loads(cs("list", "--json").stdout)["sessions"] == []


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        ("done", 0),
        ("blocked", 13),
        ("needs-input", 13),
        ("failed", 18),
        ("exited-unreported", 14),
        ("timeout", 16),
        ("killed", 15),
    ],
)
def test_exec_exit_codes_follow_the_outcome_table(
    fakebin: FakeBins, outcome: str, code: int
) -> None:
    fakebin.scenario("claude-session", outcome=outcome)
    sid = json.loads(cs(*START).stdout)["csession_id"]
    done = cs("exec", "--session-id", sid, "--run", "1", "--json")
    assert done.returncode == code
    doc = json.loads(done.stdout)
    pinned.validate(doc, "claude-session/cli/exec.json")
    assert doc["outcome"] == outcome and doc["exit_code"] == code


def test_stop_cancels_a_pending_run_and_exec_then_refuses_it_as_expired(fakebin: FakeBins) -> None:
    sid = json.loads(cs(*START).stdout)["csession_id"]
    stopped = json.loads(cs("stop", sid, "--json").stdout)
    pinned.validate(stopped, "claude-session/cli/stop.json")
    assert stopped["already_final"] is False and stopped["canceled"] is True
    assert (stopped["state"], stopped["outcome"], stopped["end_reason"]) == (
        "not-started",
        "not-started",
        "canceled",
    )
    assert stopped["run_exit_code"] == 12 and stopped["recorded_by_stop"] is False
    again = json.loads(cs("stop", sid, "--json").stdout)
    assert again["already_final"] is True and again["canceled"] is False
    done = cs("exec", "--session-id", sid, "--run", "1", "--json")
    assert done.returncode == 20
    error = json.loads(done.stdout)
    pinned.validate(error, "claude-session/cli/error.json")
    assert error["error"]["reason"] == "expired"
    row = json.loads(cs("list", "--json").stdout)["sessions"][0]
    assert (row["last_outcome"], row["last_end_reason"], row["exit_code"]) == (
        "not-started",
        "canceled",
        12,
    )


def test_forget_of_a_live_session_is_refused_with_exit_20(fakebin: FakeBins) -> None:
    sid = json.loads(cs(*START).stdout)["csession_id"]
    done = cs("forget", sid, "--json")
    assert done.returncode == 20
    out = json.loads(done.stdout)
    pinned.validate(out, "claude-session/cli/error.json")
    assert out == {
        "error": {
            "code": "refused",
            "message": f"{sid} is live or has a pending run; end it with stop first",
            "reason": "live",
        }
    }


def test_launch_failure_is_exit_12_with_the_launch_failed_envelope(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "claude-session",
        start_failure={
            "end_reason": "claude_not_found",
            "message": "claude not found",
            "hint": "install Claude Code",
        },
    )
    done = cs(*START)
    assert done.returncode == 12
    out = json.loads(done.stdout)
    pinned.validate(out, "claude-session/cli/error.json")
    assert out["error"]["code"] == "launch_failed" and done.stderr.startswith(
        "claude-session: error: "
    )


@pytest.mark.parametrize(
    ("args", "exit_code", "code"),
    [
        (["status", "cs-aaaaaaaa", "--json"], 10, "not_found"),
        (["exec", "--session-id", "cs-aaaaaaaa", "--run", "1", "--json"], 10, "not_found"),
        (["status", "--json"], 2, "usage"),
        (["bogus", "--json"], 2, "usage"),
        (["--json"], 2, "usage"),
        (["start", "--mode", "weird", "--json"], 2, "usage"),
        (["start", "--sandbox", "maybe", "--json"], 2, "usage"),
        (["transcript", "x", "--json"], 1, "internal"),
    ],
)
def test_claude_session_error_envelopes(
    fakebin: FakeBins, args: list[str], exit_code: int, code: str
) -> None:
    done = cs(*args)
    assert done.returncode == exit_code
    out = json.loads(done.stdout)
    pinned.validate(out, "claude-session/cli/error.json")
    assert out["error"]["code"] == code


def test_claude_session_version_and_log(fakebin: FakeBins) -> None:
    assert cs("--version").stdout == "claude-session 0.45.4\n"
    assert fakebin.argvs("claude-session") == [["--version"]]


def test_scenarios_of_the_two_fakes_do_not_clobber_each_other(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=TICKETS)
    fakebin.scenario("claude-session", outcome="failed")
    assert len(jtc("search", "--project", "ABC")[1]["tickets"]) == 2
    sid = json.loads(cs(*START).stdout)["csession_id"]
    assert cs("exec", "--session-id", sid, "--run", "1", "--json").returncode == 18


REAL_TICKETCTL = json.loads(
    (Path(__file__).parent / "pinned" / "recorded" / "ticketctl-0.42.2.json").read_text()
)["cases"]


@pytest.mark.parametrize("case", REAL_TICKETCTL, ids=lambda c: " ".join(c["argv"][1:]) or "no-args")
def test_fake_ticketctl_prints_exactly_what_the_real_one_printed(
    fakebin: FakeBins, case: dict[str, Any]
) -> None:
    done = tc(*case["argv"])
    assert (done.returncode, done.stdout, done.stderr) == (
        case["exit"],
        case["stdout"],
        case["stderr"],
    )


REAL_CS_ERRORS = json.loads(
    (
        Path(__file__).parent / "pinned" / "recorded" / "claude-session-errors-0.45.4.json"
    ).read_text()
)["cases"]


@pytest.mark.parametrize(
    "case", REAL_CS_ERRORS, ids=lambda c: " ".join(c["argv"][:-1]) or "no-args"
)
def test_fake_claude_session_fails_exactly_like_the_real_one(
    fakebin: FakeBins, case: dict[str, Any]
) -> None:
    done = cs(*case["argv"])
    assert (done.returncode, done.stdout) == (case["exit"], case["stdout"])
    assert done.stderr.strip().splitlines()[-1] == case["stderr_last"]


# --- ticketctl fidelity: filters, grammar, fields, sites ---------------------------------

PRIO_HIGH = {"name": "High", "rank": 1}
SPRINT = {"id": 7, "name": "S7", "state": "active", "start": None, "end": None}
FILTERED = [
    ticket(
        "ABC-1",
        priority=PRIO_HIGH,
        sprints=[SPRINT],
        parent={"key": "ABC-9", "type": "Epic", "title": None},
    ),
    ticket("ABC-2", labels=["x"], type={"name": "Bug", "subtask": False}),
    ticket("ABC-3", status={"name": "Blocked", "category": "indeterminate"}),
]


def keys(out: Any) -> list[str]:
    return [t["key"] for t in out["tickets"]]


def test_sprint_parent_priority_and_negated_filters_are_applied(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=FILTERED)
    assert keys(jtc("search", "--project", "ABC", "--sprint", "7")[1]) == ["ABC-1"]
    assert keys(jtc("search", "--project", "ABC", "--sprint", "open")[1]) == ["ABC-1"]
    for word in ("s7", "next", "S7", ""):  # only open, future or digits are selectors
        code, out = jtc("search", "--project", "ABC", "--sprint=" + word)
        assert code == 2 and out["error"]["code"] == "usage", word
        assert out["error"]["reason"] == "invalid_argument", word
    assert keys(jtc("search", "--project", "ABC", "--sprint", "future")[1]) == []
    assert keys(jtc("search", "--project", "ABC", "--parent", "abc-9")[1]) == ["ABC-1"]
    assert keys(jtc("search", "--project", "ABC", "--priority", "high")[1]) == ["ABC-1"]
    assert keys(jtc("search", "--project", "ABC", "--not-status", "Blocked")[1]) == [
        "ABC-1",
        "ABC-2",
    ]
    assert keys(jtc("search", "--project", "ABC", "--not-label", "x")[1]) == ["ABC-1", "ABC-3"]
    assert keys(jtc("search", "--project", "ABC", "--not-parent", "ABC-9")[1]) == ["ABC-2", "ABC-3"]
    assert keys(jtc("search", "--project", "ABC", "--not-type", "bug")[1]) == ["ABC-1", "ABC-3"]


def test_the_cursor_belongs_to_every_filter_of_its_query(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=FILTERED)
    _, page = jtc("search", "--project", "ABC", "--not-status", "Nope", "--limit", "1")
    code, out = jtc("search", "--project", "ABC", "--not-status", "y", "--cursor", page["next"])
    assert code == 22 and out["error"]["reason"] == "cursor_invalid"
    code, out = jtc(
        "search",
        "--project",
        "ABC",
        "--not-status",
        "Nope",
        "--limit",
        "1",
        "--cursor",
        page["next"],
    )
    assert code == 0 and keys(out) == ["ABC-2"]


@pytest.mark.parametrize(
    "args",
    [
        ["--query", "q"],
        ["--text", "t"],
        ["--text-file", "-"],
        ["--jql", "project = ABC"],
        ["--jql-file", "-"],
        ["--project", "ABC", "--created-since", "3d"],
        ["--project", "ABC", "--updated-since", "2w"],
    ],
)
def test_flags_the_fake_cannot_model_exit_1_internal(fakebin: FakeBins, args: list[str]) -> None:
    fakebin.scenario("ticketctl", tickets=FILTERED)
    code, out = jtc("search", *args)
    assert code == 1 and out["error"]["code"] == "internal"
    assert "does not implement" in out["error"]["message"]


def test_a_canned_rule_still_answers_a_raw_jql_search(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "ticketctl",
        tickets=FILTERED,
        responses=[
            {
                "match": ["--jql"],
                "stdout": {"tickets": [], "truncated": False, "next": None},
                "schema": "ticketctl/cli/search.json",
            }
        ],
    )
    code, out = jtc("search", "--jql", "project = ABC")
    assert code == 0 and out["tickets"] == []


def test_since_timestamps_and_dates_filter(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "ticketctl",
        tickets=[
            ticket("ABC-1", updated="2026-11-01T00:00:00Z"),
            ticket("ABC-2", updated="2026-11-10T00:00:00Z"),
        ],
    )
    assert keys(jtc("search", "--project", "ABC", "--updated-since", "2026-11-05")[1]) == ["ABC-2"]
    assert keys(
        jtc("search", "--project", "ABC", "--updated-since", "2026-11-05T00:00:00+00:00")[1]
    ) == ["ABC-2"]
    code, out = jtc("search", "--project", "ABC", "--updated-since", "yesterday")
    assert code == 22 and out["error"]["reason"] == "invalid_value"


def test_updated_since_is_floored_to_the_minute(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "ticketctl",
        tickets=[
            ticket("ABC-1", updated="2026-11-05T10:00:10Z"),
            ticket("ABC-2", updated="2026-11-05T09:59:59Z"),
        ],
    )
    got = jtc("search", "--project", "ABC", "--updated-since", "2026-11-05T10:00:45Z")
    assert keys(got[1]) == ["ABC-1"]


def test_a_timestamp_needs_the_time_zone_but_a_date_does_not(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=[ticket("ABC-1")], time_zone=None)
    code, out = jtc("search", "--project", "ABC", "--updated-since", "2026-11-05T00:00:00Z")
    assert code == 22 and out["error"]["reason"] == "invalid_value"
    code, out = jtc("search", "--project", "ABC", "--updated-since", "2026-11-01")
    assert code == 0 and keys(out) == ["ABC-1"]


def test_named_queries_and_with_the_flags_and_order_is_replaced(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "ticketctl",
        tickets=[
            ticket("ABC-1", labels=["a"], updated="2026-11-01T00:00:00Z"),
            ticket("ABC-2", labels=["a", "b"], updated="2026-11-03T00:00:00Z"),
            ticket("ABC-3", labels=["b"], updated="2026-11-02T00:00:00Z"),
        ],
        queries={"q": {"match": {"label": ["a"]}, "order_by": "updated:desc"}},
    )
    assert keys(jtc("search", "--query", "q")[1]) == ["ABC-2", "ABC-1"]
    assert keys(jtc("search", "--query", "q", "--label", "b")[1]) == ["ABC-2"]
    got = jtc("search", "--query", "q", "--order-by", "updated:asc")
    assert keys(got[1]) == ["ABC-1", "ABC-2"]
    code, out = jtc("search", "--query", "nope")
    assert code == 22 and out["error"]["reason"] == "invalid_value"


def test_page_cap_and_expiring_cursors(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "ticketctl",
        tickets=[ticket(f"ABC-{i}") for i in range(1, 6)],
        page_cap=2,
    )
    code, first = jtc("search", "--project", "ABC")
    assert code == 0 and keys(first) == ["ABC-1", "ABC-2"] and first["truncated"] is True
    code, second = jtc("search", "--project", "ABC", "--cursor", first["next"])
    assert keys(second) == ["ABC-3", "ABC-4"]
    code, third = jtc("search", "--project", "ABC", "--cursor", second["next"])
    assert keys(third) == ["ABC-5"] and third["truncated"] is False and third["next"] is None
    fakebin.scenario(
        "ticketctl", tickets=[ticket(f"ABC-{i}") for i in range(1, 6)], page_cap=2,
        expire_cursors=True,
    )  # fmt: skip
    code, out = jtc("search", "--project", "ABC", "--cursor", first["next"])
    err = out["error"]
    assert code == 22 and (err["code"], err["reason"]) == ("invalid_request", "cursor_expired")
    assert err["retryable"] is False and err["retry_after_s"] is None and err["site"] == "main"


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (["--jql", "a", "--jql-file", "-"], "invalid_combination"),
        (["--text", "a", "--text-file", "f"], "invalid_combination"),
        (["--jql", "a", "--not-status", "x"], "invalid_combination"),
        (["--jql", "a", "--text", "x"], "invalid_combination"),
        (["--jql", "a", "--order-by", "updated"], "invalid_combination"),
        (["--jql", "a", "--query", "q"], "invalid_combination"),
        (["--order-by", "updated"], "missing_option"),
    ],
)
def test_raw_query_exclusivity_rules(fakebin: FakeBins, args: list[str], reason: str) -> None:
    code, out = jtc("search", *args)
    assert code == 2 and out["error"]["reason"] == reason


@pytest.mark.parametrize("spec", ["bad field!", "updated:sideways", "x" * 81, "1abc"])
def test_order_by_is_validated(fakebin: FakeBins, spec: str) -> None:
    fakebin.scenario("ticketctl", tickets=FILTERED)
    code, out = jtc("search", "--project", "ABC", "--order-by", spec)
    assert code == 22 and out["error"]["reason"] == "invalid_value"


def test_order_by_sorts_by_a_field(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=FILTERED)
    assert keys(jtc("search", "--project", "ABC", "--order-by", "Priority:asc")[1])[0] == "ABC-1"
    assert keys(jtc("search", "--project", "ABC", "--order-by", "priority:desc")[1])[-1] == "ABC-1"


def test_abbreviated_options_are_refused(fakebin: FakeBins) -> None:
    for args in (
        ["search", "--proj", "A"],
        ["get", "--field", "title", "ABC-1"],
        ["search", "--proj=A"],
    ):
        code, out = jtc(*args)
        assert code == 2 and out["error"]["reason"] == "invalid_argument"


def test_fields_always_keep_key_site_and_requested_key(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=TICKETS, aliases={"OLD-1": "ABC-1"})
    _, out = jtc("get", "OLD-1", "--fields", "title")
    assert out["tickets"][0] == {
        "key": "ABC-1",
        "site": "main",
        "requested_key": "OLD-1",
        "title": "Ticket ABC-1",
    }
    _, out = jtc("get", "ABC-1", "--fields", "key,site,requested_key,title")
    assert set(out["tickets"][0]) == {"key", "site", "title"}
    _, out = jtc("search", "--project", "ABC", "--fields", "key")
    assert all(set(t) == {"key", "site"} for t in out["tickets"])


def test_default_properties_follow_the_real_vocabulary(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=TICKETS)
    _, out = jtc("search", "--project", "ABC", "--limit", "1")
    assert set(out["tickets"][0]) == {
        "key",
        "site",
        "type",
        "title",
        "status",
        "assignee",
        "priority",
        "estimate",
        "sprints",
        "parent",
        "labels",
        "updated",
    }
    pinned.validate(out, "ticketctl/cli/search.json")
    _, out = jtc("get", "ABC-1")
    assert "reporter" in out["tickets"][0] and "comments" not in out["tickets"][0]
    pinned.validate(out, "ticketctl/cli/get.json")


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["get", "ABC-1", "--comments", "0"], "--comments takes a number from 1 to 50"),
        (["get", "ABC-1", "--comments", "51"], "--comments takes a number from 1 to 50"),
        (["get", "ABC-1", "--comments", "-3"], "--comments takes a number from 1 to 50"),
        (["get", "ABC-1", "--fields", "comments"], "--fields comments needs --comments N"),
        (
            ["get", "ABC-1", "--fields", "description_adf"],
            "--fields description_adf needs --include-adf",
        ),
        (
            ["search", "--project", "A", "--fields", "comments"],
            "--fields comments needs --comments N",
        ),
        (
            ["search", "--project", "A", "--fields", "description_adf"],
            "--fields description_adf needs --include-adf",
        ),
        (["search", "--project", "A", "--fields", "title,,key"], "--fields has an empty name"),
    ],
)
def test_comments_and_adf_rules(fakebin: FakeBins, args: list[str], message: str) -> None:
    code, out = jtc(*args)
    assert code == 22 and out["error"]["reason"] == "invalid_value"
    assert out["error"]["message"] == message


def test_comments_are_accepted_in_range_and_not_a_number_is_usage(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", tickets=TICKETS)
    assert jtc("get", "ABC-1", "--comments", "50")[0] == 0
    assert jtc("get", "ABC-1", "--fields", "title,comments", "--comments", "2")[0] == 0
    code, out = jtc("get", "ABC-1", "--comments", "many")
    assert code == 2 and "invalid number (an integer)" in out["error"]["message"]


@pytest.mark.parametrize("value", ["0", "abc", "1.5", "25h", "1000000000000", "-1", ""])
def test_timeout_has_the_real_grammar_and_range(fakebin: FakeBins, value: str) -> None:
    code, out = jtc("--timeout", value, "whoami")
    assert code == 2 and out["error"]["reason"] == "invalid_argument"
    assert (
        "invalid duration" in out["error"]["message"]
        or "expected one argument" in out["error"]["message"]
    )


@pytest.mark.parametrize("value", ["1", "2s", "90m", "24h", "1d"])
def test_timeout_accepts_the_grammar(fakebin: FakeBins, value: str) -> None:
    assert jtc("--timeout", value, "whoami")[0] == 0


@pytest.mark.parametrize("value", ["-1", "abc", "1.5", "", " 5", "1_0", "1234567890"])
def test_limit_is_a_non_negative_integer(fakebin: FakeBins, value: str) -> None:
    code, out = jtc("search", "--project", "A", "--limit", value)
    assert code == 2 and out["error"]["reason"] == "invalid_argument"
    assert (
        out["error"]["message"].endswith("invalid number (a non-negative integer)")
        or "expected" in out["error"]["message"]
    )


def test_a_cursor_must_be_canonical_base64url(fakebin: FakeBins) -> None:
    code, out = jtc("search", "--project", "A", "--cursor", "AB")
    assert code == 22 and "not canonical base64url" in out["error"]["message"]


def test_json_mode_and_version_follow_the_real_prepass(fakebin: FakeBins) -> None:
    done = tc("get", "--version")
    assert (done.returncode, done.stdout) == (0, "ticketctl 0.42.2\n")
    done = tc("--json=1", "whoami")
    assert done.returncode == 2 and json.loads(done.stdout)["error"]["code"] == "usage"
    assert tc("whoami", "--version", "--bogus").returncode == 0  # the pre-pass exits at --version
    done = tc("--json", "whoami", "--yes")
    assert done.returncode == 2
    assert "only valid on a write command" in json.loads(done.stdout)["error"]["message"]


@pytest.mark.parametrize(
    ("key", "ok"),
    [
        ("A" * 61 + "-1", True),
        ("A" * 62 + "-1", True),
        ("A" * 63 + "-1", False),
        ("a-1", True),
        ("A-", False),
        ("1A-1", False),
    ],
)
def test_key_grammar_is_the_real_64_character_one(fakebin: FakeBins, key: str, ok: bool) -> None:
    fakebin.scenario("ticketctl", tickets=[])
    code, out = jtc("get", key)
    assert (code == 10) if ok else (code == 22 and out["error"]["reason"] == "invalid_key")


def test_invalid_key_message_shows_the_upper_cased_input(fakebin: FakeBins) -> None:
    _, out = jtc("get", "bad key")
    assert out["error"]["message"] == "invalid ticket_key: BAD KEY"


def test_browse_urls_are_accepted_when_the_real_grammar_accepts_them(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "ticketctl",
        tickets=TICKETS,
        sites={"main": {"url": "https://jira.example.invalid"}},
    )
    code, out = jtc("get", "https://jira.example.invalid/browse/ABC-1/")
    assert code == 0 and keys(out) == ["ABC-1"]
    for bad, reason in (
        ("https://other.example.invalid/browse/ABC-1", "unknown_site"),
        ("https://jira.example.invalid/issues/ABC-1", "invalid_value"),
        ("http://jira.example.invalid/browse/ABC-1", "invalid_value"),
        ("https://u@jira.example.invalid/browse/ABC-1", "invalid_value"),
    ):
        code, out = jtc("get", bad)
        assert code == 22 and out["error"]["reason"] == reason, bad


MULTI = {
    "one": {"projects": ["ABC"], "url": "https://one.example.invalid"},
    "two": {"projects": ["XYZ"]},
    "three": {},
}


def test_site_selection_rules_in_order(fakebin: FakeBins) -> None:
    tickets = [
        ticket("ABC-1", site="one"),
        ticket("XYZ-3", site="two"),
        ticket("QQQ-1", site="three"),
    ]
    fakebin.scenario("ticketctl", tickets=tickets, sites=MULTI)
    code, out = jtc("whoami")
    assert code == 21 and out["error"]["code"] == "ambiguous_site"
    assert out["error"]["details"]["candidates"] == ["one", "three", "two"]
    assert jtc("whoami", "--site", "two")[1]["site"] == "two"
    assert jtc("get", "ABC-1")[1]["tickets"][0]["site"] == "one"  # the project's site
    assert jtc("get", "XYZ-3")[1]["tickets"][0]["site"] == "two"
    assert keys(jtc("search", "--project", "XYZ")[1]) == ["XYZ-3"]
    code, out = jtc("get", "ABC-1", "XYZ-3")
    assert code == 22 and out["error"]["reason"] == "mixed_sites"
    assert jtc("get", "ABC-1", "XYZ-3", "--site", "one")[0] in (0, 10)
    code, out = jtc("get", "QQQ-1")  # no site claims it and several exist
    assert code == 21
    code, out = jtc("whoami", "--site", "nope")
    assert (
        code == 22
        and out["error"]["reason"] == "unknown_site"
        and out["error"]["message"] == "unknown site name"
    )


def test_default_site_and_only_site_and_no_sites(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", sites=MULTI, default_site="three")
    assert jtc("whoami")[1]["site"] == "three"
    fakebin.scenario("ticketctl", sites=["solo"])
    assert jtc("whoami")[1]["site"] == "solo"
    fakebin.scenario("ticketctl", sites=[])
    code, out = jtc("whoami")
    assert code == 2 and out["error"]["reason"] == "no_sites"


def test_a_project_claimed_by_two_sites_is_ambiguous_with_sorted_candidates(
    fakebin: FakeBins,
) -> None:
    fakebin.scenario("ticketctl", sites={"b": {"projects": ["ABC"]}, "a": {"projects": ["ABC"]}})
    code, out = jtc("get", "ABC-1")
    assert code == 21 and out["error"]["details"]["candidates"] == ["a", "b"]


# --- claude-session fidelity: argv rules, ids, forget, stop, launch failures, signals --------


def start_json(*extra: str, base: list[str] | None = None) -> dict[str, Any]:
    done = cs(*(base or START), *extra)
    assert done.returncode == 0, done.stdout
    out = json.loads(done.stdout)
    pinned.validate(out, "claude-session/cli/start.json")
    return out  # type: ignore[no-any-return]


def test_required_env_names_drop_empties_keep_order_and_deduplicate(fakebin: FakeBins) -> None:
    out = start_json(
        "--env-allow", "B", "--env-allowlist-only", "", "--env-allowlist-only", "A",
        "--env-allow", "C", "--env-allowlist-only", "B",
        base=["start", "--kind", "rank", "--json"],
    )  # fmt: skip
    assert out["required_env_names"] == ["A", "B", "C"]
    assert (
        start_json("--env-allowlist-only", "", base=["start", "--json"])["required_env_names"] == []
    )


def test_forget_grammar(fakebin: FakeBins) -> None:
    sid = start_json()["csession_id"]
    cs("stop", sid, "--json")
    for args, message in (
        (["forget", "--json"], "forget needs a session id or --older-than"),
        (["forget", sid, "cs-bbbbbbbb", "--json"], "unrecognized arguments: cs-bbbbbbbb"),
        (
            ["forget", sid, "--older-than", "1d", "--json"],
            "--older-than is for bulk mode and cannot be used with an id",
        ),
        (
            ["forget", sid, "--state", "exited", "--json"],
            "--state is for bulk mode and cannot be used with an id",
        ),
    ):
        done = cs(*args)
        assert done.returncode == 2 and json.loads(done.stdout)["error"]["message"] == message
    out = json.loads(
        cs("forget", sid, "--purge", "--actor", "human:x", "--decision-id", "d1", "--json").stdout
    )
    pinned.validate(out, "claude-session/cli/forget.json")
    assert out["forgotten"][0]["purged"] is True


def test_bulk_forget_skips_live_sessions_and_filters(fakebin: FakeBins) -> None:
    live = start_json()["csession_id"]
    ended = start_json()["csession_id"]
    cs("stop", ended, "--json")
    out = json.loads(cs("forget", "--older-than", "0", "--json").stdout)
    pinned.validate(out, "claude-session/cli/forget.json")
    assert [e["csession_id"] for e in out["forgotten"]] == [ended]
    assert out["skipped"] == [{"csession_id": live, "reason": "live"}]
    out = json.loads(cs("forget", "--older-than", "0", "--kind", "other", "--json").stdout)
    assert out["forgotten"] == [] and out["skipped"] == []


def test_session_ids_are_prefixes(fakebin: FakeBins) -> None:
    sid = start_json()["csession_id"]
    assert json.loads(cs("status", sid[:7].upper(), "--json").stdout)["csession_id"] == sid
    done = cs("status", "cs-ab", "--json")
    assert done.returncode == 2 and "too short" in json.loads(done.stdout)["error"]["message"]
    other = start_json()["csession_id"]
    prefix = "cs-" + sid[3:7]
    if other.startswith(prefix):
        done = cs("status", prefix, "--json")
        assert done.returncode == 21 and json.loads(done.stdout)["error"]["matches"] == [sid, other]


def test_a_failed_start_leaves_a_visible_not_started_session(fakebin: FakeBins) -> None:
    fakebin.scenario(
        "claude-session",
        start_failure={
            "end_reason": "claude_too_old",
            "message": "claude is too old",
            "hint": "upgrade",
        },
    )
    done = cs(*START)
    assert done.returncode == 12
    err = json.loads(done.stdout)
    pinned.validate(err, "claude-session/cli/error.json")
    sid = err["error"]["csession_id"]
    rows = json.loads(cs("list", "--json").stdout)["sessions"]
    assert [r["csession_id"] for r in rows] == [sid]
    pinned.validate({"sessions": rows}, "claude-session/cli/list.json")
    row = rows[0]
    shown = (
        row["state"],
        row["live"],
        row["last_outcome"],
        row["last_end_reason"],
        row["exit_code"],
    )
    assert shown == (
        "not-started", False, "not-started", "claude_too_old", 12,
    )  # fmt: skip
    assert "owner=ticket-queue" in row["labels"]
    status = json.loads(cs("status", sid, "--json").stdout)
    pinned.validate(status, "claude-session/cli/status.json")
    fakebin.scenario("claude-session")
    assert start_json()["csession_id"] != sid  # the counter advanced: ids are never reused


def test_sandbox_required_without_bwrap_fails_with_the_install_hint(fakebin: FakeBins) -> None:
    fakebin.scenario("claude-session", sandbox_active=False)
    done = cs(*START, "--sandbox", "required")
    err = json.loads(done.stdout)
    assert done.returncode == 12 and err["error"]["end_reason"] == "sandbox_unavailable"
    assert (
        err["error"]["hint"]
        == "install bubblewrap and socat (for example: sudo apt install bubblewrap socat)"
    )
    pinned.validate(err, "claude-session/cli/error.json")
    started = start_json()  # preferred: it warns and goes on
    assert started["warnings"] and "bwrap not found" in started["warnings"][0]
    assert "install bubblewrap and socat" in started["warnings"][0]
    exec_doc = json.loads(cs("exec", "--session-id", started["csession_id"], "--json").stdout)
    assert exec_doc["warnings"] == started["warnings"]


def test_input_file_basenames_are_listed_in_status(fakebin: FakeBins, tmp_path: Path) -> None:
    sid = start_json("--input-file", str(tmp_path / "input.md"), "--input-file", "/x/other.txt")[
        "csession_id"
    ]
    run = json.loads(cs("status", sid, "--json").stdout)["run"]
    assert run["input_files"] == ["input.md", "other.txt"]


def test_exec_run_validation_and_expired_adoption(fakebin: FakeBins) -> None:
    sid = start_json()["csession_id"]
    for value, message in (("0", "--run must be a positive integer (at most 9007199254740991)"),):
        done = cs("exec", "--session-id", sid, "--run", value, "--json")
        assert done.returncode == 2 and json.loads(done.stdout)["error"]["message"] == message
    done = cs("exec", "--run", "1", "--json")
    assert (
        done.returncode == 2
        and json.loads(done.stdout)["error"]["message"] == "--run requires --session-id"
    )
    done = cs("exec", "--session-id", sid, "--run", "2", "--json")
    assert done.returncode == 20
    err = json.loads(done.stdout)["error"]
    assert err["reason"] == "expired"
    assert err["message"] == f"cannot adopt run 2 of {sid}: expired (the current run is 1)"
    done = cs("exec", "--session-id", sid, "--config", "/x", "--json")
    assert done.returncode == 2
    assert (
        json.loads(done.stdout)["error"]["message"] == "--config cannot be used with --session-id"
    )
    assert cs("exec", "--session-id", sid, "--run", "1", "--json").returncode == 0
    done = cs("exec", "--session-id", sid, "--run", "1", "--json")  # adopted and ended: expired
    assert done.returncode == 20 and json.loads(done.stdout)["error"]["reason"] == "expired"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (
            ["start", "--mode", "headless", "--json"],
            "a headless new session needs --skill or --prompt-file",
        ),
        (
            ["start", "--json", "--label", "nokey"],
            "--label: invalid label 'nokey': expected key=value",
        ),
        (
            ["start", "--json", "--timeout", "soon"],
            "--timeout: invalid duration: expected seconds or <number><unit>",
        ),
        (["start", "--json", "--grace", "1"], "unrecognized arguments: --grace 1"),
        (
            ["start", "--json", "--max-turns", "0"],
            "--max-turns must be between 1 and 9007199254740991",
        ),
        (
            ["start", "--json", "--env-allowlist-only", "1BAD"],
            "--env-allowlist-only: invalid variable name '1BAD' (^[A-Za-z_][A-Za-z0-9_]*$)",
        ),
        (
            ["start", "--json", "--setting-sources", "user,bogus"],
            "--setting-sources: unknown source 'bogus' (one of user, project, local",
        ),
        (["start", "--json", "--input-file", "-"], "--input-file - is not supported; pass a file"),
        (
            ["start", "--json", "--kind", "Bad Kind"],
            "--kind: invalid kind name 'Bad Kind' (^[a-z0-9][a-z0-9_-]{0,63}$)",
        ),
        (["start", "--json", "--tools", "Nope"], "--tools: unknown tool 'Nope'"),
        (
            ["start", "--json", "--verbose", "--quiet"],
            "--verbose and --quiet are mutually exclusive",
        ),
        (["start", "--json", "--fork"], "--fork requires --resume"),
        (["list", "--state", "weird", "--json"], "argument --state: invalid choice: 'weird'"),
        (
            ["list", "--label", "nokey", "--json"],
            "--label: invalid label 'nokey': expected key=value",
        ),
        (["list", "--all", "--json"], "unrecognized arguments: --all"),
        (["start", "--ki", "x", "--json"], "unrecognized arguments"),
        (["stop", "cs-aaaaaaaa", "--grace", "soon", "--json"], "--grace: invalid duration"),
    ],
)
def test_argv_rules_exit_2_like_the_real_program(
    fakebin: FakeBins, args: list[str], message: str
) -> None:
    done = cs(*args)
    assert done.returncode == 2
    out = json.loads(done.stdout)
    pinned.validate(out, "claude-session/cli/error.json")
    assert out["error"]["message"].startswith(message)


def test_start_without_json_is_a_usage_error_on_stderr_only(fakebin: FakeBins) -> None:
    done = cs("start", "--kind", "rank", "--skill", "s")
    assert done.returncode == 2 and done.stdout == ""
    assert done.stderr.strip().splitlines()[-1] == "claude-session: error: start requires --json"


def test_repeatable_flags_append_and_tools_extend(fakebin: FakeBins) -> None:
    out = start_json(
        "--input-file", "/a/one.md", "--input-file", "/b/two.md", "--plugin-dir", "/p1",
        "--plugin-dir", "/p2", "--decision-id", "d1", "--decision-id", "d2",
        "--hook", "pre-launch=true", "--hook", "post-state-change=true",
        "--hook-timeout", "pre-launch=5s", "--hook-timeout", "post-state-change=5s",
        "--tools", "Read", "Grep", "--tools", "Edit", "--env-allow", "A", "--env-allow", "B",
    )  # fmt: skip
    assert out["required_env_names"] == ["PATH", "A", "B"]
    run = json.loads(cs("status", out["csession_id"], "--json").stdout)["run"]
    assert run["input_files"] == ["one.md", "two.md"]


def test_list_filters_filter(fakebin: FakeBins) -> None:
    pending = start_json()["csession_id"]
    ended = start_json()["csession_id"]
    cs("exec", "--session-id", ended, "--json")

    def ids(*a: str) -> set[str]:
        rows = json.loads(cs("list", *a, "--json").stdout)["sessions"]
        return {r["csession_id"] for r in rows}

    assert ids("--state", "starting") == {pending}
    assert ids("--state", "exited") == {ended}
    assert ids("--state", "starting", "--state", "exited") == {pending, ended}
    assert ids("--live") == {pending}
    assert ids("--pending") == {pending}
    assert ids("--report-status", "done") == {ended}
    assert ids("--report-status", "none") == {pending}
    assert ids("--kind", "nope") == set()
    assert ids("--mode", "headless") == {pending, ended}
    assert ids("--limit", "1") <= {pending, ended} and len(ids("--limit", "1")) == 1
    assert ids("--tainted") == set()


def test_floor_absent_flags_helper(fakebin: FakeBins) -> None:
    from tests.fakes import assert_no_floor_absent_flags, floor_absent_flags

    assert set(floor_absent_flags()) == {
        "--implicit-done",
        "--no-implicit-done",
        "--tools",
        "--purge",
    }
    cs("--version")
    assert_no_floor_absent_flags(fakebin.invocations())
    assert_no_floor_absent_flags([["start", "--json", "--label", "a=b"]])
    for argv in (
        ["start", "--json", "--implicit-done"],
        ["start", "--no-implicit-done"],
        ["start", "--tools", "Read"],
        ["forget", "cs-aaaaaaaa", "--purge"],
        ["forget", "--tools=Read"],
    ):
        with pytest.raises(AssertionError, match="0.37.0 floor"):
            assert_no_floor_absent_flags([{"tool": "claude-session", "argv": argv}])
    assert_no_floor_absent_flags([{"tool": "ticketctl", "argv": ["--tools"]}])  # not claude-session


def test_ids_of_claude_session_abbreviations_are_refused(fakebin: FakeBins) -> None:
    done = cs("status", "cs-aaaaaaaa", "--ver", "--json")
    assert done.returncode == 2


@pytest.mark.parametrize(
    ("sig", "end_reason"),
    [
        (signal.SIGTERM, "forwarded_term"),
        (signal.SIGINT, "forwarded_int"),
        (signal.SIGHUP, "forwarded_hup"),
    ],
)
def test_exec_ends_killed_on_a_signal_like_the_real_supervisor(
    fakebin: FakeBins, sig: signal.Signals, end_reason: str
) -> None:
    fakebin.scenario("claude-session", exec_hold=60)
    sid = start_json()["csession_id"]
    proc = subprocess.Popen(
        ["claude-session", "exec", "--session-id", sid, "--run", "1", "--json"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
    )
    try:
        [pid] = fakebin.wait_ready("claude-session")
        assert pid == proc.pid
        running = json.loads(cs("status", sid, "--json").stdout)
        pinned.validate(running, "claude-session/cli/status.json")
        assert (
            running["state"] == "working"
            and running["live"] is True
            and running["pending"] is False
        )
        proc.send_signal(sig)
        stdout, _ = proc.communicate(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 15
    doc = json.loads(stdout)
    pinned.validate(doc, "claude-session/cli/exec.json")
    assert (doc["outcome"], doc["end_reason"], doc["exit_code"], doc["state"]) == (
        "killed", end_reason, 15, "killed",
    )  # fmt: skip
    ended = json.loads(cs("status", sid, "--json").stdout)
    pinned.validate(ended, "claude-session/cli/status.json")
    assert ended["state"] == "killed" and ended["live"] is False
    assert (
        json.loads(cs("exec", "--session-id", sid, "--json").stdout)["error"]["reason"] == "expired"
    )


def test_the_modelled_agent_writes_and_reports_a_frozen_artifact_the_status_shows(
    fakebin: FakeBins, tmp_path: Path
) -> None:
    candidates = tmp_path / "candidates.md"
    doc = {"run_id": "ab" * 16, "candidates": [{"key": "AB-1"}, {"key": "AB-2"}]}
    candidates.write_text(
        '<untrusted source="ticket-queue-input" id="x">\n'
        + json.dumps(doc, indent=2)
        + '\n</untrusted id="x">'
    )
    fakebin.scenario("claude-session", agent={"order": "reverse", "marker": "m-1"}, cost_usd=0.5)
    started = json.loads(cs(*START, "--input-file", str(candidates)).stdout)
    sid = started["csession_id"]
    done = json.loads(cs("exec", "--session-id", sid, "--run", "1", "--json").stdout)
    pinned.validate(done, "claude-session/cli/exec.json")
    status = json.loads(cs("status", sid, "--json").stdout)
    pinned.validate(status, "claude-session/cli/status.json")
    artifact = status["run"]["report"]["artifact"]
    root = os.path.dirname(os.path.dirname(status["csession_dir"]))
    assert artifact["path"] == f"{root}/private/{sid}/runs/1/artifact/1/ranking.json"
    body = Path(artifact["path"]).read_bytes()
    assert artifact["size"] == len(body) and json.loads(body)["ranking"][0]["key"] == "AB-2"
    assert status["run"]["cost_usd"] == 0.5 and (os.stat(artifact["path"]).st_mode & 0o777) == 0o600


def test_stop_records_the_end_of_a_run_whose_wrapper_was_killed(fakebin: FakeBins) -> None:
    started = json.loads(cs(*START).stdout)
    sid = started["csession_id"]
    fakebin.scenario("claude-session", exec_hold=60)
    holder = subprocess.Popen(
        ["claude-session", "exec", "--session-id", sid, "--run", "1", "--json"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        fakebin.wait_ready("claude-session")
        holder.kill()
        holder.wait(timeout=30)
        stopped = json.loads(cs("stop", sid, "--json").stdout)
        assert stopped["ended"] is True and stopped["outcome"] == "killed"
        assert json.loads(cs("forget", sid, "--json").stdout)["forgotten"][0]["csession_id"] == sid
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=30)
