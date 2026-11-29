"""The permission-profile reader of ``validate`` (issue #10)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.helpers import ROOT
from ticket_queue.exitcodes import TqError
from ticket_queue.profile_check import allows_skill, load_profile

SKILL = "ticket-queue:rank-tickets"


def test_the_bundled_profile_names_the_bundled_skill() -> None:
    profile = load_profile(ROOT / "plugin" / "profiles" / "rank.yaml")
    assert allows_skill(profile, SKILL) is True


def test_exact_match_only() -> None:
    profile = {"permissions": {"allow": ["Skill(ticket-queue:*)", "Skill", "Read"]}}
    assert allows_skill(profile, SKILL) is False


def test_no_permissions_means_no_skill_rule() -> None:
    assert allows_skill({}, SKILL) is False


def test_a_deny_rule_does_not_count() -> None:
    profile = {"permissions": {"deny": [f"Skill({SKILL})"]}}
    assert allows_skill(profile, SKILL) is False


@pytest.mark.parametrize(
    "text",
    ["- a\n", "permissions: 3\n", "permissions: {allow: x}\n", "permissions: {allow: [1]}\n"],
)
def test_wrong_shapes_are_refused(text: str, tmp_path: Path) -> None:
    path = tmp_path / "p.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(TqError):
        load_profile(path)


def test_oversized_profile_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "p.yaml"
    path.write_text("# " + "x" * 70_000 + "\n", encoding="utf-8")
    with pytest.raises(TqError):
        load_profile(path)
