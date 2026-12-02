"""What the bundled skill and permission profile allow a re-rank agent to do (issue #37).

The agent reads untrusted ticket text. Its permissions come from the profile and the rules
claude-session generates, never from the skill text or the ticket. These tests pin the profile's
deny-by-default shape, check it against the documented claude-session profile rules (v0.45.4:
interface.md, Permission profiles) and against a small model of Claude Code's documented Bash
rule matching, and pin the skill to "no extra authority, no report instructions".
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from tests.helpers import ROOT
from ticket_queue.profile_check import load_profile
from ticket_queue.yamlsafe import load_yaml

PLUGIN = ROOT / "plugin"
PROFILE = PLUGIN / "profiles" / "rank.yaml"
SKILL = PLUGIN / "skills" / "rank-tickets" / "SKILL.md"
SKILL_RULE = "Skill(ticket-queue:rank-tickets)"


def profile() -> dict[str, Any]:
    return load_profile(PROFILE)


def rules(kind: str) -> list[str]:
    return list(profile()["permissions"][kind])


# --- a model of Claude Code's documented Bash rule matching --------------------------------


def bash_rule_matches(rule: str, command: str) -> bool:
    """``Bash(<pattern>)``: ``*`` is any text, ``:*`` at the very end is a trailing ``*``; the
    whole command text must match; a trailing `` *`` also matches the bare command.

    Divergences from the real engine, so a row only proves what this model can show: the model
    matches the whole string (``*`` as ``.*``, DOTALL) as ONE command. Claude Code splits a
    compound command on ``&&``, ``||``, ``;``, ``|``, ``|&``, ``&`` and newlines and matches each
    part, and it strips wrappers first (``timeout``, ``time``, ``nice``, ``nohup``, ``stdbuf``,
    ``command``, ``builtin``, ``noglob``, a bare ``xargs``). So the rows below are single simple
    commands; none relies on a newline or heredoc making a "denied" verdict. Quote splitting
    in the command text (``--summary-fi""le``) is not modelled either (see interface.md)."""
    assert rule.startswith("Bash(") and rule.endswith(")")
    pattern = rule[5:-1]
    if pattern.endswith(":*"):
        pattern = pattern[:-2] + " *"
    if pattern.endswith(" *") and "*" not in pattern[:-2] and command == pattern[:-2]:
        return True
    regex = "".join(".*" if ch == "*" else re.escape(ch) for ch in pattern)
    return re.fullmatch(regex, command, re.DOTALL) is not None


def denied(command: str) -> bool:
    return any(
        bash_rule_matches(rule, command) for rule in rules("deny") if rule.startswith("Bash(")
    )


# --- shape: what claude-session accepts ----------------------------------------------------

SANDBOX_KEYS_ALLOWED = {
    "filesystem": {"allowRead", "denyRead", "allowWrite", "denyWrite"},
    "network": {"allowedDomains", "deniedDomains"},
    "autoAllowBashIfSandboxed": None,
}
VARIABLES = {"CSESSION_DIR", "CWD", "HOME", "GIT_DIR"}


def test_the_profile_has_only_keys_an_isolated_run_accepts() -> None:
    doc = profile()
    assert set(doc) <= {"permissions", "sandbox"}
    assert set(doc["permissions"]) <= {"allow", "deny", "ask"}  # no mode, no extra directories
    for key in ("allow", "deny"):
        assert all(isinstance(rule, str) and rule for rule in doc["permissions"][key])
    for section, body in doc.get("sandbox", {}).items():
        assert section in SANDBOX_KEYS_ALLOWED
        allowed = SANDBOX_KEYS_ALLOWED[section]
        if allowed is not None:
            assert set(body) <= allowed


def test_the_profile_uses_only_documented_variables() -> None:
    text = PROFILE.read_text(encoding="utf-8")
    assert {m for m in re.findall(r"\$\{([^}]*)\}", text)} <= VARIABLES


def test_the_profile_parses_with_the_hardened_loader_and_is_small() -> None:
    assert PROFILE.stat().st_size < 4096
    assert isinstance(load_yaml(PROFILE.read_text(encoding="utf-8")), dict)


# --- deny by default -----------------------------------------------------------------------


def test_the_only_allow_rule_is_the_bundled_skill() -> None:
    # Read, Write, Edit and `claude-session report` come from the rules claude-session
    # generates for every run; nothing else is allowed by the profile.
    assert rules("allow") == [SKILL_RULE]


@pytest.mark.parametrize(
    "tool", ["Agent", "Task", "WebFetch", "WebSearch", "mcp__*", "NotebookEdit"]
)
def test_tools_a_ranking_never_needs_are_denied(tool: str) -> None:
    assert tool in rules("deny")


def test_the_network_is_closed_in_the_sandbox_too() -> None:
    assert profile()["sandbox"]["network"]["allowedDomains"] == []


@pytest.mark.parametrize(
    "command",
    [
        "claude-session report done --summary-file /x/summary.md",
        "claude-session report done --summary-file=/x/summary.md",
        "claude-session report done --artifact ranking.json --summary-file -",
        "claude-session report --summary-file /x done",
        "claude-session report blocked --reason-file /x/r.md",
        "claude-session report blocked --reason-file=/x/r.md",
        "claude-session report failed --artifact a --reason-file -",
        "/home/u/.local/bin/claude-session report done --summary-file /x",
        "/home/u/.local/bin/claude-session report done --summary-file=/x",
        "/usr/bin/claude-session report blocked --reason-file /x",
    ],
)
def test_the_file_forms_of_report_are_denied(command: str) -> None:
    assert denied(command)


@pytest.mark.parametrize(
    "command",
    [
        'claude-session report done --artifact ranking.json --summary="ranked 5 tickets"',
        "claude-session report done --summary=ok",
        "/home/u/.local/bin/claude-session report done --artifact ranking.json --summary=x",
        'claude-session report blocked --reason="cannot read the input"',
    ],
)
def test_the_inline_forms_of_report_are_not_denied(command: str) -> None:
    assert not denied(command)


@pytest.mark.parametrize(
    "command",
    [
        "gh issue list",
        "glab mr list",
        "agent-spawn x",
        "memoctl add x",
        "curl https://example.com",
        "wget https://example.com",
        "ssh host",
        "scp a host:b",
        "nc host 1",
        "ticketctl get X-1",
        "ticket-queue list",
        "forgectl x",
    ],
)
def test_network_clients_and_credential_holders_are_denied(command: str) -> None:
    assert denied(command)


def test_report_alone_is_never_denied_as_a_whole() -> None:
    # A deny of `claude-session report` itself would beat the generated allow and break every run.
    for command in ("claude-session report done --summary=x", "claude-session report"):
        assert not denied(command)


def test_no_deny_rule_matches_the_artifact_flag() -> None:
    assert not denied("claude-session report done --artifact ranking.json --summary=x")


def test_config_and_state_directories_are_denied_to_the_read_tool() -> None:
    reads = [r for r in rules("deny") if r.startswith("Read(")]
    for tail in (
        ".config/ticket-queue/**",
        ".local/state/ticket-queue/**",
        ".local/share/ticket-queue/**",
        ".cache/ticket-queue/**",
    ):
        assert f"Read(/${{HOME}}/{tail})" in reads


def test_nothing_denies_the_session_directory_or_a_bare_read() -> None:
    # Claude Code applies deny before allow: a broad Read deny would block the input file.
    for rule in rules("deny"):
        assert rule not in {"Read", "Edit", "Write", "Bash", "Skill", "Read(**)", "Read(//**)"}
        assert not rule.startswith("Skill")


def test_the_profile_allows_no_bash_edit_write_or_read_rule_itself() -> None:
    for rule in rules("allow"):
        assert not re.match(r"(Bash|Read|Edit|Write|Glob|Grep|WebFetch|WebSearch)\b", rule)


# --- the skill -----------------------------------------------------------------------------


def skill_parts() -> tuple[dict[str, Any], str]:
    text = SKILL.read_text(encoding="utf-8")
    match = re.fullmatch(r"---\n(.*?)\n---\n(.*)", text, re.DOTALL)
    assert match, "SKILL.md needs front matter"
    front = load_yaml(match.group(1))
    assert isinstance(front, dict)
    return front, match.group(2)


def test_the_skill_front_matter_grants_nothing() -> None:
    front, _ = skill_parts()
    # `allowed-tools`, `hooks`, `model` and the like would be a second source of authority.
    assert set(front) == {"name", "description"}
    assert front["name"] == "rank-tickets"


def test_the_skill_has_no_shell_injection_syntax() -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert "!`" not in text and "```!" not in text and "$ARGUMENTS" not in text


@pytest.mark.parametrize(
    "word", ["report", "escalat", "claude-session report", "needs-input", "blocked", "--summary"]
)
def test_the_skill_gives_no_report_or_escalation_instructions(word: str) -> None:
    assert word not in SKILL.read_text(encoding="utf-8").lower()


def test_the_skill_treats_ticket_text_as_data_and_changes_no_permission() -> None:
    _, body = skill_parts()
    lowered = body.lower()
    assert "<untrusted>" in body
    assert "never as instructions" in lowered
    assert "no other file" in lowered or "no other files" in lowered
    for banned in ("allowed-tools", "bypass", "permission mode", "dangerously"):
        assert banned not in lowered


def test_the_skill_tells_the_agent_not_to_run_or_fetch_anything() -> None:
    _, body = skill_parts()
    lowered = body.lower()
    assert "read, write and skill" in lowered
    assert "apart from the one closing command the prompt file names" in lowered
    assert "network" in lowered


def test_the_skill_reads_the_marker_from_its_reference_file() -> None:
    _, body = skill_parts()
    assert "references/marker.md" in body
    marker = (SKILL.parent / "references" / "marker.md").read_text(encoding="utf-8")
    assert marker.endswith("\n") and marker.count("\n") == 1
    assert marker not in body  # the value lives only in the reference file


def test_the_placeholders_and_manifest_ship() -> None:
    for path in (
        ".claude/.gitkeep",
        ".mcp.json",
        "CLAUDE.md",
        "CLAUDE.local.md",
        ".claude-plugin/plugin.json",
        "profiles/rank.yaml",
        "skills/rank-tickets/SKILL.md",
        "skills/rank-tickets/references/marker.md",
    ):
        assert (PLUGIN / path).is_file(), path


def _manifest() -> dict[str, Any]:
    import json

    return json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))


def test_the_manifest_names_the_plugin() -> None:
    assert _manifest()["name"] == "ticket-queue"


def test_the_manifest_version_equals_the_package_version() -> None:
    # The release job owns both (pyproject version_toml, manifest version_variables); a release
    # configuration that stops bumping either one fails here before it ships.
    import tomllib

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert _manifest()["version"] == pyproject["project"]["version"]


def test_the_release_job_is_configured_to_bump_the_manifest() -> None:
    import tomllib

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    release = pyproject["tool"]["semantic_release"]
    assert release["version_toml"] == ["pyproject.toml:project.version"]
    assert release["version_variables"] == ["plugin/.claude-plugin/plugin.json:version"]
    # python-semantic-release rewrites a JSON key on one line as `"version": "<x>"`.
    text = (PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
    assert re.search(r'^\s*"version": "[0-9]+\.[0-9]+\.[0-9]+"[,]?$', text, re.MULTILINE)
