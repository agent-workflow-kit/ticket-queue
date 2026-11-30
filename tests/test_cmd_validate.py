"""``validate`` without ``--probe``: config, plugin, profile, sibling versions, warnings (#10)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from tests.cmdhelpers import run, run_json, write_config
from tests.fakes import FakeBins, assert_no_floor_absent_flags
from tests.golden import assert_golden
from tests.helpers import ROOT, validate_against
from ticket_queue import gateway
from ticket_queue.exitcodes import TqError

BOARD = "ticketctl: {default_site: main}\n"
ONE_BOARD = BOARD + "boards:\n  a: {source: {query: q}}\n"


def checks(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["name"]: c for c in body["checks"]}


def codes(body: dict[str, Any]) -> list[str]:
    return [w["code"] for w in body["warnings"]]


@pytest.fixture
def copy_plugin(tmp_path: Path) -> Path:
    """A private copy of the bundled plugin directory, owner-only modes."""
    target = tmp_path / "myplugin"
    shutil.copytree(ROOT / "plugin", target)
    for p in [target, *target.rglob("*")]:
        p.chmod(0o700 if p.is_dir() else 0o600)
    return target


# --- the default path and goldens -------------------------------------------------------------


def test_default_validate_matches_golden_and_schema(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, ONE_BOARD)
    code, out, _ = run(capsys, config, "validate", "--json")
    assert code == 0
    assert_golden("validate.json", out)
    validate_against("cli/validate.json", json.loads(out))
    assert fakebin.argvs("claude-session") == []


def test_validate_text_matches_golden(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, ONE_BOARD)
    code, out, err = run(capsys, config, "validate")
    assert (code, err) == (0, "")
    assert_golden("validate.txt", out)


def test_failed_and_warned_validate_matches_golden(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    fakebin.scenario("ticketctl", version="0.42.2")
    fakebin.scenario("claude-session", version="0.36.9")
    config = write_config(
        tmp_path,
        "ticketctl: {default_site: main, pass_env: [TOKEN, SHARED]}\n"
        "claude_session: {pass_env: [SHARED]}\nrerank: {enabled: true}\n"
        "boards:\n  a: {source: {query: q}, weights: {priority: 10}}\n"
        "  b: {source: {query: q}}\n",
    )
    code, out, _ = run(capsys, config, "validate", "--json")
    assert code == 12
    assert_golden("validate-failed.json", out)
    validate_against("cli/validate.json", json.loads(out))


# --- the claude-session check ---------------------------------------------------------------


def test_claude_session_is_not_needed_with_rerank_off(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, ONE_BOARD)
    _, body = run_json(capsys, config, "validate")
    cs = checks(body)["claude-session"]
    assert (cs["ok"], cs["message"]) == (True, "not needed")
    assert body["claude_session_version"] is None
    assert fakebin.argvs("claude-session") == []


def test_claude_session_is_not_needed_with_a_custom_command(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, ONE_BOARD + "rerank: {enabled: true, command: [/bin/true]}\n")
    _, body = run_json(capsys, config, "validate")
    cs = checks(body)["claude-session"]
    assert (cs["ok"], cs["message"]) == (True, "not needed")
    assert fakebin.argvs("claude-session") == []


def test_claude_session_version_is_reported_when_rerank_is_on(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, ONE_BOARD + "rerank: {enabled: true}\n")
    code, body = run_json(capsys, config, "validate")
    assert code == 0 and body["ok"] is True
    assert body["claude_session_version"] == "0.45.4"
    assert body["ticketctl_version"] == "0.42.2"
    assert_no_floor_absent_flags(fakebin.invocations())


def test_claude_session_older_than_the_floor_fails_the_check(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    fakebin.scenario("claude-session", version="0.36.99")
    config = write_config(tmp_path, ONE_BOARD + "rerank: {enabled: true}\n")
    code, body = run_json(capsys, config, "validate")
    assert code == 12 and body["ok"] is False
    cs = checks(body)["claude-session"]
    assert cs["ok"] is False and "0.37.0" in cs["message"]
    assert body["claude_session_version"] == "0.36.99"


def test_claude_session_exactly_at_the_floor_passes(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    fakebin.scenario("claude-session", version="0.37.0")
    config = write_config(tmp_path, ONE_BOARD + "rerank: {enabled: true}\n")
    code, _ = run_json(capsys, config, "validate")
    assert code == 0


def test_a_board_that_turns_rerank_off_does_not_make_the_check_unneeded(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    # The global switch decides (the issue's rule): the check runs whatever the boards say.
    config = write_config(
        tmp_path,
        BOARD + "rerank: {enabled: true}\nboards:\n"
        "  a: {source: {query: q}, rerank: {enabled: false}}\n",
    )
    _, body = run_json(capsys, config, "validate")
    assert body["claude_session_version"] == "0.45.4"


# --- the ticketctl check and sibling failures -------------------------------------------------


def test_ticketctl_missing_fails_the_check_with_the_install_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing(*_a: Any, **_k: Any) -> Any:
        raise gateway.ToolNotFound("missing", argv0="ticketctl")

    monkeypatch.setattr(gateway, "run", missing)
    config = write_config(tmp_path, ONE_BOARD)
    code, body = run_json(capsys, config, "validate")
    assert code == 12 and body["ok"] is False
    check = checks(body)["ticketctl"]
    assert check["ok"] is False and "not found" in check["message"]
    assert body["ticketctl_version"] is None


def test_ticketctl_failure_exit_is_reported_without_child_output(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    evil = "\x1b[31mEVIL\x07"
    fakebin.scenario(
        "ticketctl",
        responses=[{"match": ["--version"], "exit": 7, "stdout": evil, "stderr": evil}],
    )
    config = write_config(tmp_path, ONE_BOARD)
    code, out, err = run(capsys, config, "validate", "--json")
    body = json.loads(out)
    assert code == 12
    check = checks(body)["ticketctl"]
    assert check["ok"] is False and "7" in check["message"]
    assert "EVIL" not in out and "EVIL" not in err


@pytest.mark.parametrize(
    "output",
    [
        "",
        "ticketctl\n",
        "ticketctl v1.2.3\n",
        "other 1.2.3\n",
        "ticketctl 1.2\n" * 1,
        "claude-session unknown\n",
        "ticketctl 0+unknown\n",
        "claude-session 0.37.0-rc1\n",
        "claude-session 0.37.0.1\n",
    ],
)
def test_unrecognized_version_output_fails_the_check(
    output: str, tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    fakebin.scenario("ticketctl", responses=[{"match": ["--version"], "exit": 0, "stdout": output}])
    config = write_config(tmp_path, ONE_BOARD)
    code, body = run_json(capsys, config, "validate")
    assert code == 12
    assert checks(body)["ticketctl"]["ok"] is False
    assert body["ticketctl_version"] is None


@pytest.mark.parametrize("version", ["0.100.0", "0.37.1"])
def test_claude_session_above_the_floor_passes_by_integer_compare(
    version: str, tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    fakebin.scenario("claude-session", version=version)
    config = write_config(tmp_path, ONE_BOARD + "rerank: {enabled: true}\n")
    code, body = run_json(capsys, config, "validate")
    assert code == 0 and body["claude_session_version"] == version


def test_deadline_is_a_failed_check_not_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def slow(*_a: Any, **_k: Any) -> Any:
        raise gateway.DeadlineExceeded("late", argv0="ticketctl", timeout=30.0)

    monkeypatch.setattr(gateway, "run", slow)
    config = write_config(tmp_path, ONE_BOARD)
    code, body = run_json(capsys, config, "validate")
    assert code == 12
    assert checks(body)["ticketctl"]["ok"] is False


def test_the_ticketctl_child_gets_the_configured_config_and_pass_env(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str], monkeypatch: Any
) -> None:
    monkeypatch.setenv("MY_TOKEN", "t0k3n")
    config = write_config(
        tmp_path,
        "ticketctl: {default_site: s, config: /some/tc.yaml, pass_env: [MY_TOKEN]}\n",
    )
    run_json(capsys, config, "validate")
    row = fakebin.invocations("ticketctl")[0]
    assert row["argv"][:4] == ["--json", "--config", "/some/tc.yaml", "--version"]
    assert row["env"]["MY_TOKEN"] == "t0k3n"


# --- config ---------------------------------------------------------------------------------


def test_invalid_config_fails_validate_naming_the_key(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, ONE_BOARD + "claim: {scan_limit: 500}\n")
    code, out, err = run(capsys, config, "validate", "--json")
    assert code == 2
    body = json.loads(out)
    assert body["error"]["reason"] == "invalid_config"
    assert "claim.scan_limit" in body["error"]["message"]
    assert "claim.scan_limit" in err
    assert fakebin.invocations() == []


def test_a_64_character_board_name_with_a_goals_file_validates_against_the_schema(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    name = "a" * 64
    (tmp_path / "goals.md").write_text("focus\n", encoding="utf-8")
    config = write_config(
        tmp_path, BOARD + f"boards:\n  {name}: {{source: {{query: q}}, goals_file: goals.md}}\n"
    )
    code, out, _ = run(capsys, config, "validate", "--json")
    assert code == 0
    validate_against("cli/validate.json", json.loads(out))
    assert f"goals_file.{name}" in checks(json.loads(out))


def test_unreadable_goals_file_fails_its_check(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(
        tmp_path, BOARD + "boards:\n  a: {source: {query: q}, goals_file: nope.md}\n"
    )
    code, body = run_json(capsys, config, "validate")
    assert code == 12
    check = checks(body)["goals_file.a"]
    assert check["ok"] is False


def test_readable_goals_file_passes(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "goals.md").write_text("focus on the platform\n", encoding="utf-8")
    config = write_config(
        tmp_path, BOARD + "boards:\n  a: {source: {query: q}, goals_file: goals.md}\n"
    )
    code, body = run_json(capsys, config, "validate")
    assert code == 0
    assert checks(body)["goals_file.a"]["ok"] is True


# --- warnings -------------------------------------------------------------------------------


def test_weights_differ_warns_when_enabled_boards_sums_differ(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(
        tmp_path,
        BOARD + "boards:\n  a: {source: {query: q}}\n"
        "  b: {source: {query: q}, weights: {priority: 41}}\n",
    )
    code, body = run_json(capsys, config, "validate")
    assert code == 0 and body["ok"] is True  # a warning never fails validate
    assert codes(body) == ["weights_differ"]
    assert "a=120" in body["warnings"][0]["message"]
    assert "b=121" in body["warnings"][0]["message"]


def test_weights_differ_message_shows_distinct_exact_sums(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(
        tmp_path,
        BOARD + "boards:\n  a: {source: {query: q}, weights: {priority: 3}}\n"
        "  b: {source: {query: q}, weights: {priority: 3.0000001}}\n",
    )
    _, body = run_json(capsys, config, "validate")
    message = body["warnings"][0]["message"]
    assert "a=83," in message and "b=83.0000001" in message
    assert "e-" not in message and "e+" not in message


def test_weights_differ_is_silent_for_equal_sums_even_with_different_weights(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(
        tmp_path,
        BOARD + "boards:\n  a: {source: {query: q}}\n"
        "  b: {source: {query: q}, weights: {priority: 30, age: 15}}\n",
    )
    _, body = run_json(capsys, config, "validate")
    assert codes(body) == []


def test_weights_differ_ignores_excluded_boards_and_uses_exact_sums(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    # 0.1 + 0.2 != 0.3 as floats; as the exact decimals the config holds the sums are equal.
    config = write_config(
        tmp_path,
        BOARD + "boards:\n  a: {source: {query: q}, weights: {priority: 0.1, age: 0.2}}\n"
        "  b: {source: {query: q}, weights: {priority: 0.3, age: 0}}\n"
        "  c: {enabled: false, source: {query: q}, weights: {priority: 1}}\n",
    )
    _, body = run_json(capsys, config, "validate")
    assert codes(body) == []


def test_pass_env_overlap_warns_naming_the_shared_names(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(
        tmp_path,
        "ticketctl: {default_site: s, pass_env: [ONLY_T, SHARED_B, SHARED_A]}\n"
        "claude_session: {pass_env: [SHARED_A, SHARED_B, ONLY_C]}\n",
    )
    code, body = run_json(capsys, config, "validate")
    assert code == 0
    assert codes(body) == ["pass_env_overlap"]
    message = body["warnings"][0]["message"]
    assert "SHARED_A, SHARED_B" in message and "ONLY_T" not in message


def test_no_overlap_no_warning(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, "ticketctl: {pass_env: [A]}\nclaude_session: {pass_env: [B]}\n")
    _, body = run_json(capsys, config, "validate")
    assert codes(body) == []


# --- profile and plugin ---------------------------------------------------------------------


def test_profile_skill_mismatch_warns_for_a_profile_naming_another_skill(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = write_config(
        tmp_path, "permissions:\n  allow:\n    - 'Skill(other:skill)'\n", "profile.yaml"
    )
    config = write_config(tmp_path, ONE_BOARD + f"rerank: {{permission_profile: {profile}}}\n")
    code, body = run_json(capsys, config, "validate")
    assert code == 0
    assert codes(body) == ["profile_skill_mismatch"]
    assert checks(body)["profile"]["ok"] is True


def test_profile_skill_mismatch_warns_when_the_skill_is_changed_but_the_profile_is_not(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, ONE_BOARD + "rerank: {skill: 'ticket-queue:other'}\n")
    _, body = run_json(capsys, config, "validate")
    assert "profile_skill_mismatch" in codes(body)


def test_a_profile_naming_the_skill_does_not_warn(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = write_config(
        tmp_path,
        "permissions:\n  allow:\n    - Read\n    - 'Skill(ticket-queue:rank-tickets)'\n",
        "profile.yaml",
    )
    config = write_config(tmp_path, ONE_BOARD + f"rerank: {{permission_profile: {profile}}}\n")
    _, body = run_json(capsys, config, "validate")
    assert codes(body) == []


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ("- a\n- b\n", "mapping"),
        ("permissions: [x]\n", "permissions"),
        ("permissions: {allow: 5}\n", "allow"),
        ("permissions: {allow: [1]}\n", "allow"),
        ("a: &x 1\nb: *x\n", "YAML"),
    ],
)
def test_a_malformed_profile_fails_the_profile_check(
    text: str, fragment: str, tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = write_config(tmp_path, text, "profile.yaml")
    config = write_config(tmp_path, ONE_BOARD + f"rerank: {{permission_profile: {profile}}}\n")
    code, body = run_json(capsys, config, "validate")
    assert code == 12
    check = checks(body)["profile"]
    assert check["ok"] is False and fragment in check["message"]


def test_a_missing_profile_fails_the_profile_check(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(
        tmp_path, ONE_BOARD + f"rerank: {{permission_profile: {tmp_path}/absent.yaml}}\n"
    )
    code, body = run_json(capsys, config, "validate")
    assert code == 12 and checks(body)["profile"]["ok"] is False


def test_a_custom_plugin_dir_is_checked(
    tmp_path: Path, copy_plugin: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, ONE_BOARD + f"rerank: {{plugin_dir: {copy_plugin}}}\n")
    code, body = run_json(capsys, config, "validate")
    assert code == 0 and checks(body)["plugin"]["ok"] is True
    (copy_plugin / ".mcp.json").write_text('{"mcpServers": {}}', encoding="utf-8")
    code, body = run_json(capsys, config, "validate")
    assert code == 12
    plugin = checks(body)["plugin"]
    assert plugin["ok"] is False and ".mcp.json" in plugin["message"]


def test_a_dash_permission_profile_is_a_file_not_stdin(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NoStdin:
        @property
        def buffer(self) -> Any:
            raise AssertionError("validate read standard input")

    monkeypatch.setattr("sys.stdin", NoStdin())
    monkeypatch.chdir(tmp_path)
    config = write_config(tmp_path, ONE_BOARD + 'rerank: {permission_profile: "-"}\n')
    code, body = run_json(capsys, config, "validate")
    assert code == 12 and checks(body)["profile"]["ok"] is False


def test_a_nul_in_plugin_dir_is_a_failed_check_not_a_crash(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, ONE_BOARD + 'rerank: {plugin_dir: "/tmp/a\\u0000b"}\n')
    code, body = run_json(capsys, config, "validate")
    assert code == 12 and checks(body)["plugin"]["ok"] is False


def test_validate_probe_is_a_seam_owned_by_38(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, ONE_BOARD)
    code, body = run_json(capsys, config, "validate", "--probe")
    assert code == 12
    assert body["error"]["code"] == "not_implemented"
    assert body["error"]["details"]["issue"] == 38


def test_gateway_errors_other_than_tool_failures_still_propagate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise TqError("internal", "boom")

    monkeypatch.setattr(gateway, "run", boom)
    config = write_config(tmp_path, ONE_BOARD)
    code, _, _ = run(capsys, config, "validate", "--json")
    assert code == 1


def test_exact_distinguishes_sums_differing_beyond_400_digits() -> None:
    from fractions import Fraction

    from ticket_queue.cmd_validate import _exact

    assert _exact(Fraction(3)) != _exact(Fraction(3) + Fraction(1, 10**500))


def test_exact_renders_every_digit_of_a_tiny_fraction() -> None:
    from fractions import Fraction

    from ticket_queue.cmd_validate import _exact

    value = Fraction(1, 2**1074)
    assert Fraction(_exact(value)) == value


@pytest.mark.parametrize(
    ("numerator", "denominator", "expected"),
    [(0, 1, "0"), (-3, 1, "-3"), (1, 10**7, "0.0000001"), (83, 1, "83"), (-1, 8, "-0.125")],
)
def test_exact_keeps_its_output_format(numerator: int, denominator: int, expected: str) -> None:
    from fractions import Fraction

    from ticket_queue.cmd_validate import _exact

    assert _exact(Fraction(numerator, denominator)) == expected


# --- the bundled plugin's marker and the placeholder regression (issue #37) ---------------------


@pytest.mark.parametrize("name", [".mcp.json", "CLAUDE.md", "CLAUDE.local.md", ".claude"])
def test_a_plugin_dir_without_a_placeholder_is_detected(
    name: str,
    tmp_path: Path,
    copy_plugin: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Spike A: without the four placeholders every sandboxed Bash call failed (exit 14)."""
    target = copy_plugin / name
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    config = write_config(tmp_path, ONE_BOARD + f"rerank: {{plugin_dir: {copy_plugin}}}\n")
    code, body = run_json(capsys, config, "validate")
    plugin = checks(body)["plugin"]
    assert code == 12 and plugin["ok"] is False and name in plugin["message"]


def _bundled_with_marker(
    copy_plugin: Path, monkeypatch: pytest.MonkeyPatch, content: bytes
) -> None:
    (copy_plugin / "skills" / "rank-tickets" / "references" / "marker.md").write_bytes(content)
    monkeypatch.setattr("ticket_queue.cmd_validate.bundled_plugin_dir", lambda: copy_plugin)
    monkeypatch.setattr("ticket_queue.plugin_check.bundled_plugin_dir", lambda: copy_plugin)


@pytest.mark.parametrize("content", [b"", b"\n", b"has space\n", b"x" * 300])
def test_an_unusable_bundled_marker_fails_the_plugin_check(
    content: bytes,
    tmp_path: Path,
    copy_plugin: Path,
    monkeypatch: pytest.MonkeyPatch,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _bundled_with_marker(copy_plugin, monkeypatch, content)
    code, body = run_json(capsys, write_config(tmp_path, ONE_BOARD), "validate")
    plugin = checks(body)["plugin"]
    assert code == 12 and plugin["ok"] is False and "marker.md" in plugin["message"]


@pytest.mark.parametrize("rerank", ["rerank: {marker: null}\n", "rerank: {marker: custom-1}\n"])
def test_an_unusable_bundled_marker_does_not_matter_when_the_marker_is_configured(
    rerank: str,
    tmp_path: Path,
    copy_plugin: Path,
    monkeypatch: pytest.MonkeyPatch,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _bundled_with_marker(copy_plugin, monkeypatch, b"")
    code, body = run_json(capsys, write_config(tmp_path, ONE_BOARD + rerank), "validate")
    assert code == 0 and checks(body)["plugin"]["ok"] is True


def test_the_shipped_bundled_plugin_passes_the_marker_check(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    code, body = run_json(capsys, write_config(tmp_path, ONE_BOARD), "validate")
    assert code == 0 and checks(body)["plugin"]["ok"] is True


# --- cron.env_file (#31) ---------------------------------------------------------------------


def _env_file(tmp_path: Path, mode: int) -> Path:
    directory = tmp_path / "envdir"
    directory.mkdir(exist_ok=True)
    directory.chmod(0o700)
    path = directory / "env.sh"
    path.write_text("export A=1\n", encoding="utf-8")
    path.chmod(mode)
    return path


def test_validate_checks_the_cron_env_file(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    ef = _env_file(tmp_path, 0o600)
    config = write_config(tmp_path, ONE_BOARD + f"cron:\n  env_file: {ef}\n")
    code, body = run_json(capsys, config, "validate")
    validate_against("cli/validate.json", body)
    assert code == 0 and checks(body)["cron.env_file"]["ok"] is True


def test_validate_fails_an_unsafe_cron_env_file(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    ef = _env_file(tmp_path, 0o644)
    config = write_config(tmp_path, ONE_BOARD + f"cron:\n  env_file: {ef}\n")
    code, body = run_json(capsys, config, "validate")
    validate_against("cli/validate.json", body)
    check = checks(body)["cron.env_file"]
    assert code == 12 and check["ok"] is False and "0600" in check["message"]


def test_validate_has_no_cron_check_without_an_env_file(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    code, body = run_json(capsys, write_config(tmp_path, ONE_BOARD), "validate")
    assert code == 0 and "cron.env_file" not in checks(body)


# --- whoami and fields check per site (issue #20) --------------------------------------------

TWO_SITES = (
    "ticketctl: {default_site: main}\n"
    "boards:\n  a: {source: {query: q}}\n  b: {site: Other-2, source: {query: q}}\n"
    "  c: {site: unused, enabled: false, source: {query: q}}\n"
)


def _error(code: str, exit_: int) -> dict[str, Any]:
    return {
        "match": ["whoami"],
        "exit": exit_,
        "stdout": {
            "error": {
                "code": code,
                "message": "\x1b[31mEVIL\x07",
                "reason": None,
                "retryable": False,
                "retry_after_s": None,
                "outcome_unknown": False,
                "site": None,
                "key": None,
                "details": {"token_env": "JIRA_TOKEN"} if code == "auth_required" else None,
            }
        },
    }


def test_a_healthy_site_gets_a_whoami_and_a_fields_check(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, ONE_BOARD)
    code, body = run_json(capsys, config, "validate")
    assert code == 0
    named = checks(body)
    assert named["whoami.main"]["ok"] is True and named["fields.main"]["ok"] is True
    validate_against("cli/validate.json", body)
    calls = [a for a in fakebin.argvs("ticketctl") if "whoami" in a or "fields" in a]
    assert ["--json", "--site", "main", "whoami", "--refresh"] in calls
    assert ["--json", "--site", "main", "fields", "check"] in calls
    assert not any("--refresh" in a for a in calls if "fields" in a)


def test_each_enabled_boards_site_is_checked_once_even_with_an_uppercase_name(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    fakebin.scenario("ticketctl", sites=["main", "Other-2", "unused"])
    config = write_config(tmp_path, TWO_SITES)
    code, body = run_json(capsys, config, "validate")
    assert code == 0
    names = [c["name"] for c in body["checks"]]
    assert names.count("whoami.main") == 1 and "whoami.Other-2" in names
    assert "fields.Other-2" in names
    assert not any("unused" in n for n in names)
    validate_against("cli/validate.json", body)


def test_a_failed_whoami_fails_validate_without_echoing_the_child(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    fakebin.scenario("ticketctl", responses=[_error("auth_required", 12)])
    config = write_config(tmp_path, ONE_BOARD)
    code, out, err = run(capsys, config, "validate", "--json")
    body = json.loads(out)
    assert code == 12 and body["ok"] is False
    check = checks(body)["whoami.main"]
    assert check["ok"] is False and "12" in check["message"]
    assert checks(body)["fields.main"]["ok"] is True
    assert "EVIL" not in out and "EVIL" not in err


def test_malformed_whoami_output_fails_the_check(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    fakebin.scenario(
        "ticketctl",
        responses=[{"match": ["whoami"], "exit": 0, "stdout": "\x1b]0;EVIL\x07 not json"}],
    )
    config = write_config(tmp_path, ONE_BOARD)
    code, out, _ = run(capsys, config, "validate", "--json")
    body = json.loads(out)
    assert code == 12 and checks(body)["whoami.main"]["ok"] is False
    assert "EVIL" not in out


def test_a_hostile_account_id_fails_the_check(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    fakebin.scenario("ticketctl", account={"account_id": "bad id\x1b", "display_name": "x"})
    config = write_config(tmp_path, ONE_BOARD)
    code, out, _ = run(capsys, config, "validate", "--json")
    assert code == 12 and checks(json.loads(out))["whoami.main"]["ok"] is False
    assert "\x1b" not in out


def test_field_problems_fail_the_fields_check_and_name_only_the_logical_fields(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    fakebin.scenario(
        "ticketctl",
        field_problems=[
            {"logical": "estimate", "problem": "missing"},
            {"logical": "sprint", "problem": "ambiguous", "candidates": ["\x1b[31mEVIL"]},
        ],
    )
    config = write_config(tmp_path, ONE_BOARD)
    code, out, _ = run(capsys, config, "validate", "--json")
    body = json.loads(out)
    assert code == 12
    check = checks(body)["fields.main"]
    assert check["ok"] is False
    assert "estimate" in check["message"] and "sprint" in check["message"]
    assert "EVIL" not in out and checks(body)["whoami.main"]["ok"] is True


def test_logical_field_names_echo_dotted_and_uppercase_but_not_hostile_ones(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    fakebin.scenario(
        "ticketctl",
        field_problems=[
            {"logical": "Story.Points_2", "problem": "missing"},
            {"logical": "bad\x1b[31mname", "problem": "missing"},
        ],
    )
    config = write_config(tmp_path, ONE_BOARD)
    _, out, _ = run(capsys, config, "validate", "--json")
    message = checks(json.loads(out))["fields.main"]["message"]
    assert "Story.Points_2" in message and "?" in message
    assert "\x1b" not in out and "bad" not in out


def test_a_failed_fields_check_call_fails_the_check(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    rule = _error("internal", 1)
    rule["match"] = ["fields"]
    fakebin.scenario("ticketctl", responses=[rule])
    config = write_config(tmp_path, ONE_BOARD)
    code, body = run_json(capsys, config, "validate")
    assert code == 12 and checks(body)["fields.main"]["ok"] is False
    assert checks(body)["whoami.main"]["ok"] is True


def test_site_checks_are_skipped_when_the_ticketctl_check_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing(*_a: Any, **_k: Any) -> Any:
        raise gateway.ToolNotFound("missing", argv0="ticketctl")

    monkeypatch.setattr(gateway, "run", missing)
    config = write_config(tmp_path, ONE_BOARD)
    code, body = run_json(capsys, config, "validate")
    assert code == 12
    assert not any(c["name"].startswith(("whoami.", "fields.")) for c in body["checks"])


def test_a_site_check_that_cannot_run_is_a_failed_check(
    tmp_path: Path,
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real = gateway.ticketctl

    def flaky(args: Any, **kw: Any) -> Any:
        if "whoami" in args:
            raise gateway.to_tq_error(
                gateway.DeadlineExceeded("x", argv0="t", timeout=1), "ticketctl"
            )
        return real(args, **kw)

    monkeypatch.setattr(gateway, "ticketctl", flaky)
    config = write_config(tmp_path, ONE_BOARD)
    code, body = run_json(capsys, config, "validate")
    assert code == 12 and checks(body)["whoami.main"]["ok"] is False
    assert checks(body)["fields.main"]["ok"] is True


def test_validate_does_not_write_the_account(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    _isolated_home: Path,
) -> None:
    config = write_config(tmp_path, ONE_BOARD)
    code, _ = run_json(capsys, config, "validate")
    assert code == 0
    state = _isolated_home / "state"  # XDG_STATE_HOME of the test
    assert not state.exists() or not any(state.rglob("*"))
    assert not list(tmp_path.rglob("state.db"))


def test_validate_asks_the_provider_with_refresh(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, ONE_BOARD)
    run_json(capsys, config, "validate")
    assert ["--json", "--site", "main", "whoami", "--refresh"] in fakebin.argvs("ticketctl")


def test_a_hostile_logical_field_name_is_not_echoed(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    fakebin.scenario(
        "ticketctl",
        field_problems=[
            {"logical": "\x1b]0;EVIL\x07", "problem": "missing"},
            {"logical": "Has Space", "problem": "ambiguous"},
            {"logical": "due_date", "problem": "type_mismatch"},
        ],
    )
    config = write_config(tmp_path, ONE_BOARD)
    code, out, _ = run(capsys, config, "validate", "--json")
    check = checks(json.loads(out))["fields.main"]
    assert code == 12 and check["ok"] is False
    assert "EVIL" not in out and "\\u001b" not in out and "Has Space" not in out
    assert "due_date (type_mismatch)" in check["message"]
    assert "? (missing)" in check["message"]


def test_the_site_check_timeouts_exceed_ticketctls_own_deadline() -> None:
    from ticket_queue import cmd_validate

    assert cmd_validate.FIELDS_CHECK_TIMEOUT == 130.0
    assert cmd_validate.SIBLING_TIMEOUT == 30.0


def test_the_fields_check_call_uses_its_own_timeout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ticket_queue import cmd_validate

    seen: list[tuple[list[str], float]] = []
    real = gateway.ticketctl

    def spy(args: Any, **kw: Any) -> Any:
        seen.append((list(args), kw["timeout"]))
        return real(args, **kw)

    monkeypatch.setattr(gateway, "ticketctl", spy)
    config = write_config(tmp_path, ONE_BOARD)
    run_json(capsys, config, "validate")
    timeouts = {tuple(a): t for a, t in seen}
    assert timeouts[("--site", "main", "fields", "check")] == cmd_validate.FIELDS_CHECK_TIMEOUT
    assert timeouts[("--version",)] == cmd_validate.SIBLING_TIMEOUT
