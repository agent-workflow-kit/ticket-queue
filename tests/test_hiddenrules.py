"""The hidden glob matcher and the normalized hidden.* digest."""

from __future__ import annotations

import pytest

from ticket_queue.hiddenrules import NO_HIDDEN, HiddenRules, glob_match

from .helpers import cpu_ceiling


@pytest.mark.parametrize(
    ("pattern", "text", "expected"),
    [
        ("*", "", True),
        ("*", "anything", True),
        ("?", "", False),
        ("?", "a", True),
        ("a*c", "abbbc", True),
        ("a*c", "abbbd", False),
        ("a?c", "aXc", True),
        ("A*", "abc", True),  # ASCII case-insensitive
        ("abc", "ABC", True),
        ("[ab]", "[ab]", True),  # '[' is a literal character
        ("[ab]", "a", False),
        ("ä", "Ä", False),  # only ASCII letters fold
        ("secret*", "SeCrEt-stuff", True),
        ("**a**", "xxaxx", True),
        ("", "", True),
        ("", "a", False),
    ],
)
def test_glob_cases(pattern: str, text: str, expected: bool) -> None:
    assert glob_match(pattern, text) is expected


def test_glob_is_iterative_and_linear_enough_for_pathological_patterns() -> None:
    pattern = "*a" * 60 + "b"
    with cpu_ceiling(10.0, "matching a pathological glob"):
        assert glob_match(pattern, "a" * 256) is False


def test_glob_text_is_cut_to_256_characters() -> None:
    assert glob_match("*z", "a" * 256 + "z") is False
    assert glob_match("a*", "a" * 1000) is True


def test_rules_match_project_by_key_prefix_and_label() -> None:
    rules = HiddenRules(projects=("SEC*",), labels=("confidential",))
    assert rules.hides("SECOPS-1", ["x"])
    assert rules.hides("OPS-1", ["Confidential"])
    assert not rules.hides("OPS-1", ["x"])
    assert not NO_HIDDEN.hides("SECOPS-1", ["confidential"])


def test_digest_is_order_and_case_insensitive_and_changes_with_content() -> None:
    a = HiddenRules(projects=("B", "A"), labels=("x",))
    b = HiddenRules(projects=("a", "b", "A"), labels=("X",))
    assert a.digest() == b.digest()
    assert a.digest() != HiddenRules(projects=("A", "B"), labels=("y",)).digest()
    assert a.digest() != HiddenRules(projects=("A", "B"), labels=()).digest()
    assert (
        HiddenRules(projects=("A",), labels=()).digest()
        != HiddenRules(projects=(), labels=("A",)).digest()
    )


def test_non_ascii_patterns_are_kept_and_not_folded() -> None:
    assert (
        HiddenRules(projects=(), labels=("Ä",)).digest()
        != HiddenRules(projects=(), labels=("ä",)).digest()
    )


def test_hides_agrees_with_glob_match_on_mixed_case_input() -> None:
    projects = ("SeC*", "ops?", "Ä*")
    labels = ("Conf*", "x?z", "[a]")
    rules = HiddenRules(projects=projects, labels=labels)
    keys = ["SECOPS-1", "secx-2", "OPSX-3", "OPS-4", "Ä1-5", "ä1-6", "A-7"]
    label_sets = [["CONFidential"], ["XyZ"], ["[A]"], ["other", "xz"], [], ["a" * 300 + "z"]]
    for key in keys:
        project = key.rsplit("-", 1)[0]
        for labs in label_sets:
            expected = any(glob_match(p, project) for p in projects) or any(
                glob_match(p, lab) for lab in labs for p in labels
            )
            assert rules.hides(key, labs) is expected, (key, labs)
