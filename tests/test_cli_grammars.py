"""The identifier grammars as the CLI enforces them: exit 2 ``invalid_argument`` on a bad value."""

from __future__ import annotations

import json

import pytest

from tests.test_cli_skeleton import run_main, seen_context
from ticket_queue.cli import main

TICKET_COMMANDS = ["show", "why", "claim", "release", "pin", "unpin", "skip", "unskip"]


def _error(argv: list[str], capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    code, out, err = run_main([*argv, "--json"], capsys)
    assert code == 2, (argv, out, err)
    body = json.loads(out)["error"]
    assert body["code"] == "invalid_argument"
    return body  # type: ignore[no-any-return]


@pytest.mark.parametrize("command", TICKET_COMMANDS)
@pytest.mark.parametrize(
    "key", ["", "abc", "ABC-", "ABC-1x", "-1", "a:b:C-1", "http://x/ABC-1", "ABC-1\n", "\x1b[0m"]
)
def test_ticket_argument_is_validated(
    command: str, key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _error([command, key], capsys)


@pytest.mark.parametrize("command", TICKET_COMMANDS)
def test_ticket_argument_is_upper_cased_and_site_kept(
    command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = seen_context(monkeypatch, command)
    assert main([command, "abc-12"]) == 0
    assert main([command, "Main:abc-12"]) == 0
    assert [c.args.key for c in seen] == ["ABC-12", "Main:ABC-12"]


def test_move_anchors_and_browse_focus_are_keys(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _error(["move", "A-1", "--before", "nope"], capsys)
    _error(["move", "A-1", "--after", "A-1x"], capsys)
    _error(["browse", "--focus", "x y"], capsys)
    seen = seen_context(monkeypatch, "move")
    assert main(["move", "a-1", "--before", "s:b-2"]) == 0
    assert seen[0].args.before == "s:B-2"
    seen = seen_context(monkeypatch, "browse")
    assert main(["browse", "--focus", "b-2"]) == 0
    assert seen[0].args.focus == "B-2"


def test_same_ticket_check_still_sees_normalized_keys(capsys: pytest.CaptureFixture[str]) -> None:
    _error(["move", "a-1", "--before", "A-1"], capsys)


@pytest.mark.parametrize("bad", ["", " ", "a b", "x" * 65, "_a", "a/b", "a\n", "é"])
def test_site_flag(bad: str, capsys: pytest.CaptureFixture[str]) -> None:
    _error(["--site", bad, "list"], capsys)
    _error(["list", "--site", bad], capsys)


def test_site_flag_accepts_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_context(monkeypatch)
    assert main(["list", "--site", "a" * 64]) == 0
    assert seen[0].site == "a" * 64


@pytest.mark.parametrize("command", ["refresh", "list", "next", "claims", "rerank", "browse"])
@pytest.mark.parametrize("bad", ["", "A", "1a", "a b", "a" * 65, "a.b"])
def test_board_flag(command: str, bad: str, capsys: pytest.CaptureFixture[str]) -> None:
    _error([command, "--board", bad], capsys)


def test_board_flag_accepts_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_context(monkeypatch)
    assert main(["list", "--board", "my-board_1"]) == 0
    assert seen[0].args.board == "my-board_1"


@pytest.mark.parametrize("command", ["claim", "release", "claims"])
@pytest.mark.parametrize("bad", ["", "a b", "x" * 257, "a\x1b", "é", "a;rm"])
def test_holder_flag(command: str, bad: str, capsys: pytest.CaptureFixture[str]) -> None:
    argv = [command] if command == "claims" else [command, "A-1"]
    _error([*argv, "--holder", bad], capsys)


def test_holder_empty_exits_2_with_the_flag_named(capsys: pytest.CaptureFixture[str]) -> None:
    body = _error(["claim", "A-1", "--holder", ""], capsys)
    assert "--holder" in str(body["message"])


def test_holder_at_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_context(monkeypatch, "claim")
    assert main(["claim", "A-1", "--holder", "h" * 256]) == 0
    assert seen[0].args.holder == "h" * 256


@pytest.mark.parametrize("bad", ["", "a", "K=v", "k=v w", "=v", "k=" + "v" * 257, "k=é"])
@pytest.mark.parametrize("argv", [["claim", "A-1"], ["claims"], ["next", "--claim"]])
def test_label_flag(argv: list[str], bad: str, capsys: pytest.CaptureFixture[str]) -> None:
    _error([*argv, "--label", bad], capsys)


@pytest.mark.parametrize("argv", [["claim", "A-1"], ["next", "--claim"]])
def test_too_many_labels(
    argv: list[str], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ok = [x for i in range(16) for x in ("--label", f"k{i}=v")]
    seen_context(monkeypatch, argv[0])
    assert main([*argv, *ok]) == 0  # parses (the handler is replaced here)
    capsys.readouterr()
    body = _error([*argv, *ok, "--label", "k16=v"], capsys)
    assert body["reason"] == "too_many_labels"
    big = [x for i in range(9) for x in ("--label", f"k{i}=" + "v" * 253)]
    assert _error([*argv, *big], capsys)["reason"] == "too_many_labels"
    same = ["--label", "k=v"] * 17  # an identical pair is a no-op: the limits count distinct pairs
    assert main([*argv, *same]) == 0


def test_claims_filter_labels_are_only_grammar_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_context(monkeypatch, "claims")
    labels = [x for i in range(20) for x in ("--label", f"k{i}=v")]
    assert main(["claims", *labels]) == 0
    assert len(seen[0].args.label) == 20


@pytest.mark.parametrize("bad", ["", "a b", "a#b", "x" * 129, "é"])
def test_decision_id_flag(bad: str, capsys: pytest.CaptureFixture[str]) -> None:
    _error(["--decision-id", bad, "boards"], capsys)
    _error(["boards", "--decision-id", bad], capsys)
    _error(["cron", "--decision-id", bad, "install"], capsys)


def test_decision_id_accepts_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_context(monkeypatch, "boards")
    assert main(["--decision-id", "d" * 128, "boards", "--decision-id", "a.b:c@d/e-f"]) == 0
    assert seen[0].decision_ids == ["d" * 128, "a.b:c@d/e-f"]


@pytest.mark.parametrize("bad", ["", "5", "1x", "-1h", "1.5h", "0s", "999ms", "1000000s", "1h "])
def test_ttl_flag(bad: str, capsys: pytest.CaptureFixture[str]) -> None:
    _error(["claim", "A-1", "--ttl", bad], capsys)
    _error(["next", "--claim", "--ttl", bad], capsys)


def test_ttl_accepts(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_context(monkeypatch, "claim")
    assert main(["claim", "A-1", "--ttl", "1s"]) == 0
    assert main(["claim", "A-1", "--ttl", "72h"]) == 0
    assert [c.args.ttl for c in seen] == ["1s", "72h"]


@pytest.mark.parametrize("bad", ["", "5", "0d", "1x", "-1d", "1d1h"])
def test_expires_and_for_flags(bad: str, capsys: pytest.CaptureFixture[str]) -> None:
    _error(["pin", "A-1", "--expires", bad], capsys)
    _error(["skip", "A-1", "--for", bad], capsys)


def test_expires_and_for_accept(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_context(monkeypatch, "pin")
    assert main(["pin", "A-1", "--expires", "2d"]) == 0
    assert seen[0].args.expires == "2d"
    seen = seen_context(monkeypatch, "skip")
    assert main(["skip", "A-1", "--for", "90m"]) == 0
    assert seen[0].args.for_ == "90m"


@pytest.mark.parametrize("action", ["install", "uninstall"])
@pytest.mark.parametrize("bad", ["", "7m", "60m", "1d", "abc", "5"])
def test_cron_interval_reason(action: str, bad: str, capsys: pytest.CaptureFixture[str]) -> None:
    body = _error(["cron", action, "--interval", bad], capsys)
    assert body["reason"] == "invalid_interval"


def test_cron_interval_accepts(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_context(monkeypatch, "cron install")
    assert main(["cron", "install", "--interval", "30m"]) == 0
    assert seen[0].args.interval == "30m"


@pytest.mark.parametrize("bad", ["", "5", "1x", "1h1m", "999999w"])
def test_browse_interval_is_a_duration(bad: str, capsys: pytest.CaptureFixture[str]) -> None:
    body = _error(["browse", "--interval", bad], capsys)
    assert body["reason"] is None


def test_browse_interval_accepts(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_context(monkeypatch, "browse")
    assert main(["browse", "--interval", "30s"]) == 0
    assert seen[0].args.interval == "30s"


def test_browse_interval_zero_is_accepted_but_not_for_other_flags(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = seen_context(monkeypatch, "browse")
    assert main(["browse", "--interval", "0s"]) == 0
    assert seen[0].args.interval == "0s"
    _error(["skip", "A-1", "--for", "0s"], capsys)
    _error(["pin", "A-1", "--expires", "0s"], capsys)


@pytest.mark.parametrize("over", ["36501d", "999999w"])
def test_durations_over_one_hundred_years_exit_2(
    over: str, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv, flag in (
        (["skip", "A-1", "--for", over], "--for"),
        (["pin", "A-1", "--expires", over], "--expires"),
        (["claim", "A-1", "--ttl", over], "--ttl"),
        (["browse", "--interval", over], "--interval"),
    ):
        assert flag in str(_error(argv, capsys)["message"])


def test_duration_at_the_cap_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = seen_context(monkeypatch, "skip")
    assert main(["skip", "A-1", "--for", "36500d"]) == 0
    assert seen[0].args.for_ == "36500d"


def test_grammar_errors_never_echo_hostile_values(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = run_main(["claim", "A-1", "--holder", "\x1b]0;x\x07\u202e", "--json"], capsys)
    assert code == 2
    assert "\x1b" not in out + err and "\u202e" not in out + err and "\x07" not in out + err
    assert "<U+001B>" in err
