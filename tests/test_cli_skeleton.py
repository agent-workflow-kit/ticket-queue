"""CLI skeleton: command surface, global flags, exit-code table, error envelope (issue #5)."""

from __future__ import annotations

import json
import re
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers import ROOT, clean_env, run_cli, validate_against
from ticket_queue import cli
from ticket_queue.cli import Context, Outcome, main
from ticket_queue.exitcodes import ERROR_EXIT, TqError

# One minimal valid argv per command key. The keys must equal the interface's command table.
MINIMAL: dict[str, list[str]] = {
    "refresh": ["refresh"],
    "list": ["list"],
    "show": ["show", "ABC-1"],
    "why": ["why", "ABC-1"],
    "next": ["next"],
    "claim": ["claim", "ABC-1"],
    "release": ["release", "ABC-1"],
    "claims": ["claims"],
    "pin": ["pin", "ABC-1"],
    "unpin": ["unpin", "ABC-1"],
    "move": ["move", "ABC-1", "--top"],
    "skip": ["skip", "ABC-1"],
    "unskip": ["unskip", "ABC-1"],
    "rerank": ["rerank"],
    "boards": ["boards"],
    "validate": ["validate"],
    "cron install": ["cron", "install"],
    "cron uninstall": ["cron", "uninstall"],
    "export": ["export"],
    "prune": ["prune"],
    "browse": ["browse"],
}


def interface_commands() -> set[str]:
    """Command names from the first column of the Commands table in docs/interface.md."""
    text = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
    section = text.split("\n## Commands\n", 1)[1].split("\n### ", 1)[0]
    names: set[str] = set()
    for line in section.splitlines():
        m = re.match(r"\| `([a-z]+)( install\\\|uninstall)?", line)
        if not m:
            continue
        if m.group(2):
            names |= {f"{m.group(1)} install", f"{m.group(1)} uninstall"}
        else:
            names.add(m.group(1))
    return names


def run_main(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = main(argv)
    out = capsys.readouterr()
    return code, out.out, out.err


# --- command surface ---------------------------------------------------------------------------


def test_registry_matches_the_interface_command_table() -> None:
    assert interface_commands() == set(cli.HANDLERS) == set(MINIMAL)


@pytest.mark.parametrize("key", sorted(MINIMAL))
def test_unimplemented_command_exits_12_not_implemented(
    key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run_main([*MINIMAL[key], "--json"], capsys)
    assert code == 12
    body = json.loads(out)
    validate_against("cli/error.json", body)
    assert body["error"]["code"] == "not_implemented"
    assert body["error"]["details"]["command"] == key
    assert err.startswith("ticket-queue: error:")


def test_not_implemented_without_json_prints_only_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, err = run_main(["boards"], capsys)
    assert (code, out) == (12, "")
    assert "not implemented" in err


def test_no_command_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run_main([], capsys)
    assert code == 2
    assert "usage:" in err


def test_no_command_with_json_prints_envelope(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run_main(["--json"], capsys)
    assert code == 2
    validate_against("cli/error.json", json.loads(out))


def test_cron_requires_an_action(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run_main(["cron", "--json"], capsys)
    assert code == 2
    assert json.loads(out)["error"]["code"] == "invalid_argument"


# --- global flags ------------------------------------------------------------------------------


def seen_context(monkeypatch: pytest.MonkeyPatch, key: str = "list") -> list[Context]:
    seen: list[Context] = []

    def handler(ctx: Context) -> Outcome:
        seen.append(ctx)
        return Outcome()

    monkeypatch.setitem(cli.HANDLERS, key, handler)
    return seen


@pytest.mark.parametrize("position", ["before", "after"])
def test_global_flags_parse_before_and_after_the_command(
    position: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = seen_context(monkeypatch)
    flags = [
        "--json",
        "--config",
        "/x/c.yaml",
        "--site",
        "main",
        "--verbose",
        "--yes",
        "--actor",
        "human:me",
        "--decision-id",
        "d1",
        "--decision-id",
        "d2",
    ]
    argv = [*flags, "list"] if position == "before" else ["list", *flags]
    assert main(argv) == 0
    ctx = seen[0]
    assert (ctx.json, ctx.config, ctx.site, ctx.verbose, ctx.yes) == (
        True,
        "/x/c.yaml",
        "main",
        True,
        True,
    )
    assert (ctx.actor, ctx.actor_source, ctx.decision_ids) == ("human:me", "flag", ["d1", "d2"])
    assert not ctx.quiet and not ctx.dry_run


def test_global_flag_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_context(monkeypatch)
    assert main(["list"]) == 0
    ctx = seen[0]
    assert (ctx.json, ctx.config, ctx.site, ctx.verbose, ctx.quiet, ctx.yes) == (
        False,
        None,
        None,
        False,
        False,
        False,
    )
    assert ctx.decision_ids == []
    assert ctx.actor_source == "default"


def test_subcommand_flag_does_not_reset_a_global_given_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = seen_context(monkeypatch)
    assert main(["--site", "a", "--json", "list"]) == 0
    assert (seen[0].site, seen[0].json) == ("a", True)


def test_yes_is_accepted_and_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_context(monkeypatch)
    assert main(["list", "--yes"]) == 0


def test_verbose_and_quiet_together_are_refused(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run_main(["list", "--verbose", "--quiet", "--json"], capsys)
    assert code == 2
    assert json.loads(out)["error"]["code"] == "invalid_argument"


@pytest.mark.parametrize(
    "argv",
    [
        ["list", "--dry-run"],
        ["show", "ABC-1", "--dry-run"],
        ["boards", "--dry-run"],
        ["validate", "--dry-run"],
        ["export", "--dry-run"],
        ["claims", "--dry-run"],
        ["cron", "install", "--dry-run"],
        ["--dry-run", "list"],
        ["next", "--dry-run"],
    ],
)
def test_dry_run_only_where_the_command_changes_state(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run_main([*argv, "--json"], capsys)
    assert code == 2
    assert json.loads(out)["error"]["code"] == "invalid_argument"


@pytest.mark.parametrize(
    "key",
    [
        "refresh",
        "claim",
        "release",
        "pin",
        "unpin",
        "move",
        "skip",
        "unskip",
        "rerank",
        "prune",
    ],
)
def test_dry_run_accepted_on_state_changing_commands(
    key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = seen_context(monkeypatch, key)
    assert main([*MINIMAL[key], "--dry-run"]) == 0
    assert seen[0].dry_run is True


def test_next_claim_dry_run_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_context(monkeypatch, "next")
    assert main(["next", "--claim", "--dry-run"]) == 0
    assert seen[0].dry_run is True


def test_next_dry_run_without_claim_names_claim_required(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, out, _ = run_main(["next", "--dry-run", "--json"], capsys)
    assert json.loads(out)["error"]["reason"] == "claim_required"


@pytest.mark.parametrize("flag", [["--holder", "h"], ["--ttl", "1h"], ["--label", "a=b"]])
def test_next_claim_options_without_claim_are_claim_required(
    flag: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run_main(["next", *flag, "--json"], capsys)
    assert code == 2
    err = json.loads(out)["error"]
    assert (err["code"], err["reason"]) == ("invalid_argument", "claim_required")


def test_next_claim_options_with_claim_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_context(monkeypatch, "next")
    argv = ["next", "--claim", "--holder", "h", "--ttl", "1h", "--label", "a=b", "--label", "c=d"]
    assert main(argv) == 0
    assert seen[0].args.label == ["a=b", "c=d"]


def test_empty_holder_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    code, _, _ = run_main(["claim", "ABC-1", "--holder", "", "--json"], capsys)
    assert code == 2


def test_query_and_query_file_conflict(capsys: pytest.CaptureFixture[str]) -> None:
    for cmd in ("list", "next"):
        code, out, _ = run_main([cmd, "--query", "x", "--query-file", "f", "--json"], capsys)
        assert code == 2
        assert json.loads(out)["error"]["code"] == "invalid_argument"


@pytest.mark.parametrize("limit", ["0", "1001", "-1", "abc", "1.5", ""])
def test_list_limit_bounds(limit: str, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, _ = run_main(["list", "--limit", limit, "--json"], capsys)
    assert code == 2


@pytest.mark.parametrize("limit", ["1", "50", "1000"])
def test_list_limit_in_range(limit: str, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_context(monkeypatch)
    assert main(["list", "--limit", limit]) == 0
    assert seen[0].args.limit == int(limit)


def test_list_flags_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_context(monkeypatch)
    argv = ["list", "--board", "b", "--all", "--skipped", "--claimed", "--default-query"]
    assert main(argv) == 0
    a = seen[0].args
    assert (a.board, a.all, a.skipped, a.claimed, a.default_query) == ("b", True, True, True, True)


@pytest.mark.parametrize(
    "argv",
    [
        ["move", "ABC-1"],
        ["move", "ABC-1", "--top", "--to", "2"],
        ["move", "ABC-1", "--before", "ABC-2", "--after", "ABC-3"],
        ["move", "ABC-1", "--to", "0"],
        ["move", "ABC-1", "--to", "x"],
        ["move", "ABC-1", "--before", "ABC-1"],
        ["move", "ABC-1", "--after", "abc-1"],
        ["skip", "ABC-1", "--for", "1h", "--until", "2999-01-01T00:00:00Z"],
        ["export", "--after-seq", "-1"],
        ["export", "--after-seq", "x"],
    ],
)
def test_structural_usage_errors(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run_main([*argv, "--json"], capsys)
    assert code == 2
    assert json.loads(out)["error"]["code"] == "invalid_argument"


@pytest.mark.parametrize(
    "argv",
    [
        ["move", "ABC-1", "--to", "3"],
        ["move", "ABC-1", "--before", "ABC-2"],
        ["move", "ABC-1", "--after", "ABC-2"],
        ["skip", "ABC-1", "--for", "1h", "--reason-file", "-"],
        ["skip", "ABC-1", "--until", "2999-01-01T00:00:00Z"],
        ["pin", "site:ABC-1", "--top", "--expires", "1d"],
        ["release", "ABC-1", "--failed", "--holder", "h"],
        ["claim", "ABC-1", "--renew", "--ttl", "2h"],
        ["refresh", "--board", "b", "--full", "--rerank"],
        ["rerank", "--board", "b"],
        ["export", "--since", "2999-01-01T00:00:00Z", "--after-seq", "3"],
        ["validate", "--probe"],
        ["cron", "install", "--interval", "15m"],
        ["browse", "--focus", "ABC-1", "--board", "b", "--interval", "1m", "--result-file", "p"],
        ["claims", "--holder", "h", "--label", "a=b", "--board", "b"],
        ["next", "--refresh", "--query", "x", "--default-query"],
    ],
)
def test_every_flag_of_the_command_table_parses(argv: list[str]) -> None:
    ctx_seen: list[Context] = []

    def handler(ctx: Context) -> Outcome:
        ctx_seen.append(ctx)
        return Outcome()

    key = " ".join(argv[:2]) if argv[0] == "cron" else argv[0]
    original = cli.HANDLERS[key]
    cli.HANDLERS[key] = handler
    try:
        assert main(argv) == 0
    finally:
        cli.HANDLERS[key] = original
    assert ctx_seen


def test_unknown_flag_and_unknown_command_are_usage_errors(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for argv in (["list", "--nope"], ["nope"], ["show"], ["list", "extra"]):
        code, out, _ = run_main([*argv, "--json"], capsys)
        assert code == 2
        validate_against("cli/error.json", json.loads(out))


def test_json_anywhere_in_argv_selects_the_envelope(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = run_main(["list", "--limit", "zzz", "--json"], capsys)
    assert code == 2
    body = json.loads(out)
    validate_against("cli/error.json", body)
    assert body["error"]["reason"] is None
    assert body["error"]["details"] == {}
    assert err.startswith("ticket-queue: error:")


def test_json_after_double_dash_is_not_the_flag(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run_main(["list", "--limit", "zzz", "--", "--json"], capsys)
    assert code == 2
    assert out == ""


def test_hostile_argv_never_reaches_a_terminal_raw(capsys: pytest.CaptureFixture[str]) -> None:
    # TODO(#7): swap the local marker function for the shared sanitizer.
    evil = "\x1b[31m\x07evil‮"
    code, out, err = run_main([evil, "--json"], capsys)
    assert code == 2
    assert "\x1b" not in err and "\x07" not in err and "‮" not in err
    validate_against("cli/error.json", json.loads(out))
    assert "evil" in err


def test_hostile_error_message_is_marked_on_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    evil = "\x1b[31m\x07evil\u202e\u00a0end"
    monkeypatch.setitem(cli.HANDLERS, "boards", raising(TqError("not_found", evil)))
    code, out, err = run_main(["boards", "--json"], capsys)
    assert code == 10
    assert "\x1b" not in err and "\x07" not in err and "\u202e" not in err and "\xa0" not in err
    assert "<U+001B>" in err and "<U+202E>" in err and "<U+00A0>" in err
    assert "<U+001B>" in json.loads(out)["error"]["message"]


def test_huge_argument_message_is_capped(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run_main(["x" * 100_000, "--json"], capsys)
    assert code == 2
    validate_against("cli/error.json", json.loads(out))


# --- exit-code table ---------------------------------------------------------------------------


def raising(err: TqError):  # type: ignore[no-untyped-def]
    def handler(ctx: Context) -> Outcome:
        raise err

    return handler


@pytest.mark.parametrize(
    ("err", "exit_code"),
    [
        (TqError("internal", "boom"), 1),
        (TqError("invalid_argument", "bad", reason="claim_required"), 2),
        (TqError("not_found", "no such board", details={"board": "b"}), 10),
        (TqError("partial_results", "partial"), 12),
        (TqError("lower_failed", "x", reason="deadline"), 12),
        (TqError("rerank_failed", "x"), 12),
        (TqError("unavailable", "x", reason="contended"), 12),
        (TqError("tui_missing", "x"), 12),
        (TqError("tool_missing", "x"), 12),
        (TqError("tool_too_old", "x"), 12),
        (TqError("schema_newer", "x"), 12),
        (TqError("not_implemented", "x"), 12),
        (TqError("refused", "x", reason="claimed"), 20),
        (TqError("ambiguous_key", "x", details={"candidates": []}), 21),
    ],
)
def test_error_code_maps_to_its_exit_and_validates(
    err: TqError,
    exit_code: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setitem(cli.HANDLERS, "boards", raising(err))
    code, out, _ = run_main(["boards", "--json"], capsys)
    assert code == exit_code == err.exit_code
    body = json.loads(out)
    validate_against("cli/error.json", body)
    assert body["error"]["code"] == err.code
    assert body["error"]["reason"] == err.reason


def test_error_table_matches_defs_schema() -> None:
    defs = json.loads((ROOT / "schemas" / "defs.json").read_text(encoding="utf-8"))["$defs"]
    assert set(ERROR_EXIT) == set(defs["error_code"]["enum"])
    assert set(ERROR_EXIT.values()) == {1, 2, 10, 12, 20, 21}
    from ticket_queue.exitcodes import REASONS

    assert {r for rs in REASONS.values() for r in rs} == set(defs["error_reason"]["enum"])


def test_reason_must_belong_to_the_error_class() -> None:
    with pytest.raises(ValueError):
        TqError("refused", "x", reason="human_only")
    with pytest.raises(ValueError):
        TqError("not_found", "x", reason="claimed")
    with pytest.raises(ValueError):
        TqError("nope", "x")  # type: ignore[arg-type]


def test_outcome_exit_0_prints_object_and_quiet_suppresses(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(
        cli.HANDLERS, "boards", lambda ctx: Outcome(data={"b": "é", "a": 1}, text="hello\n")
    )
    code, out, err = run_main(["boards", "--json"], capsys)
    assert (code, err) == (0, "")
    assert json.loads(out) == {"b": "é", "a": 1}
    assert "\\u00e9" in out  # ASCII-only JSON
    code, out, _ = run_main(["boards"], capsys)
    assert out == "hello\n"
    code, out, err = run_main(["boards", "--quiet", "--json"], capsys)
    assert (code, out, err) == (0, "", "")


@pytest.mark.parametrize("exit_code", [12, 22])
def test_outcome_with_exit_12_or_22_prints_the_normal_object(
    exit_code: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(
        cli.HANDLERS, "next", lambda ctx: Outcome(exit_code=exit_code, data={"empty": True})
    )
    code, out, _ = run_main(["next", "--json"], capsys)
    assert code == exit_code
    assert json.loads(out) == {"empty": True}


def test_outcome_rejects_other_exit_codes() -> None:
    with pytest.raises(ValueError):
        Outcome(exit_code=2)


def test_error_with_quiet_still_prints(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run_main(["boards", "--quiet", "--json"], capsys)
    assert code == 12
    assert json.loads(out)["error"]["code"] == "not_implemented"
    assert err != ""


def test_unexpected_exception_exits_1_without_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(ctx: Context) -> Outcome:
        raise RuntimeError("secret \x1b[31m detail")

    monkeypatch.setitem(cli.HANDLERS, "boards", boom)
    code, out, err = run_main(["boards", "--json"], capsys)
    assert code == 1
    body = json.loads(out)
    validate_against("cli/error.json", body)
    assert body["error"]["code"] == "internal"
    assert "Traceback" not in err and "secret" not in err and "secret" not in out
    assert "RuntimeError" in err


def test_unexpected_exception_prints_traceback_only_with_verbose(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(ctx: Context) -> Outcome:
        raise RuntimeError("detail")

    monkeypatch.setitem(cli.HANDLERS, "boards", boom)
    code, out, err = run_main(["boards", "--json", "--verbose"], capsys)
    assert code == 1
    assert "Traceback" in err
    assert "Traceback" not in out


def test_internal_error_in_a_real_process(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "from ticket_queue import cli\n"
        "def boom(ctx): raise RuntimeError('x')\n"
        "cli.HANDLERS['boards'] = boom\n"
        "sys.exit(cli.main(['boards', '--json']))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=clean_env(tmp_path),
        timeout=60,
        check=False,
    )
    assert proc.returncode == 1
    assert json.loads(proc.stdout)["error"]["code"] == "internal"
    assert "Traceback" not in proc.stderr


# Exit codes 0, 2 and 12 from a real command line; 1, 10, 20, 21, 22 need a handler, so they are
# produced above through ``main`` (no command implements them yet).


def test_real_process_exit_0_version(tmp_path: Path) -> None:
    from ticket_queue import __version__

    proc = run_cli(["--version"], tmp_path)
    assert (proc.returncode, proc.stdout) == (0, f"ticket-queue {__version__}\n")


def test_real_process_exit_2(tmp_path: Path) -> None:
    proc = run_cli(["list", "--limit", "0", "--json"], tmp_path)
    assert proc.returncode == 2
    validate_against("cli/error.json", json.loads(proc.stdout))
    assert proc.stderr.startswith("ticket-queue: error:")


def test_real_process_exit_12(tmp_path: Path) -> None:
    proc = run_cli(["validate", "--json"], tmp_path)
    assert proc.returncode == 12
    assert json.loads(proc.stdout)["error"]["code"] == "not_implemented"


def test_unused_exit_codes_are_not_produced() -> None:
    assert {11, 13, *range(14, 20)}.isdisjoint(ERROR_EXIT.values())


# --- signals -----------------------------------------------------------------------------------


def test_keyboard_interrupt_exits_130(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def handler(ctx: Context) -> Outcome:
        raise KeyboardInterrupt

    monkeypatch.setitem(cli.HANDLERS, "boards", handler)
    code, out, err = run_main(["boards", "--json"], capsys)
    assert (code, out) == (130, "")
    assert "interrupted" in err


def test_sigterm_exits_143_in_a_real_process(tmp_path: Path) -> None:
    code = (
        "import os, signal, sys\n"
        "from ticket_queue import cli\n"
        "def h(ctx):\n"
        "    os.kill(os.getpid(), signal.SIGTERM)\n"
        "    raise SystemExit('signal handler did not raise')\n"
        "cli.HANDLERS['boards'] = h\n"
        "sys.exit(cli.main(['boards']))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=clean_env(tmp_path),
        timeout=60,
        check=False,
    )
    assert proc.returncode == 143
    assert proc.stdout == ""


def test_main_restores_signal_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    seen_context(monkeypatch)
    assert main(["list"]) == 0
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before
