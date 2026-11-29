"""The fake siblings: canned output validates against the pinned schemas and matches the real
programs' grammar, exit codes and output shapes."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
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


def test_sigint_exits_130_like_the_real_program(fakebin: FakeBins) -> None:
    fakebin.scenario("ticketctl", responses=[{"match": ["whoami"], "sleep": 30}])
    proc = subprocess.Popen(["ticketctl", "whoami"], stderr=subprocess.PIPE, text=True)
    for _ in range(100):
        if fakebin.invocations("ticketctl"):
            break
        subprocess.run(["sleep", "0.05"])
    subprocess.run(["sleep", "0.3"])
    proc.send_signal(signal.SIGINT)
    assert proc.wait(timeout=10) == 130
    assert proc.stderr is not None and proc.stderr.read() == "ticketctl: interrupted\n"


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


def test_stop_ends_a_pending_run_and_exec_refuses_a_second_adoption(fakebin: FakeBins) -> None:
    sid = json.loads(cs(*START).stdout)["csession_id"]
    stopped = json.loads(cs("stop", sid, "--json").stdout)
    pinned.validate(stopped, "claude-session/cli/stop.json")
    assert stopped["already_final"] is False and stopped["outcome"] == "killed"
    done = cs("exec", "--session-id", sid, "--run", "1", "--json")
    assert done.returncode == 20
    pinned.validate(json.loads(done.stdout), "claude-session/cli/error.json")


def test_forget_skips_a_live_session(fakebin: FakeBins) -> None:
    sid = json.loads(cs(*START).stdout)["csession_id"]
    out = json.loads(cs("forget", sid, "--json").stdout)
    pinned.validate(out, "claude-session/cli/forget.json")
    assert out["forgotten"] == [] and out["skipped"][0]["csession_id"] == sid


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
    assert sys.executable  # the fakes run under the test interpreter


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
