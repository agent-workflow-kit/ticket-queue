"""The hardened YAML loader: every refusal has a test (interface.md, Trust boundary)."""

from __future__ import annotations

import pytest

from ticket_queue.yamlsafe import YamlRefused, load_yaml


def refused(text: str) -> str:
    with pytest.raises(YamlRefused) as info:
        load_yaml(text)
    return str(info.value)


def test_plain_document() -> None:
    doc = load_yaml("a: 1\nb: [x, 2.5, true, null]\nc:\n  d: 'q'\n")
    assert doc == {"a": 1, "b": ["x", 2.5, True, None], "c": {"d": "q"}}


def test_empty_document_is_none() -> None:
    assert load_yaml("") is None
    assert load_yaml("# only a comment\n") is None


def test_anchor_refused() -> None:
    assert "anchor" in refused("a: &x 1\n")


def test_anchor_on_collection_refused() -> None:
    assert "anchor" in refused("a: &x [1]\n")


def test_alias_refused() -> None:
    assert "alias" in refused("b: *x\n")


def test_alias_alone_refused_even_without_anchor() -> None:
    assert refused("b: *x\n")


def test_custom_tag_refused() -> None:
    assert "tag" in refused("a: !custom 1\n")


def test_python_tag_refused() -> None:
    assert "tag" in refused("a: !!python/object/apply:os.system ['true']\n")


@pytest.mark.parametrize("tag", ["timestamp", "binary", "set", "omap", "pairs", "merge", "value"])
def test_non_core_yaml_tag_refused(tag: str) -> None:
    assert "tag" in refused(f"a: !!{tag} x\n")


def test_non_specific_tag_refused() -> None:
    assert "tag" in refused("a: ! x\n")


def test_tag_on_collection_refused() -> None:
    assert "tag" in refused("a: !local {b: 1}\n")


@pytest.mark.parametrize("tag", ["str", "int", "float", "bool", "null", "map", "seq"])
def test_core_tags_allowed(tag: str) -> None:
    samples = {
        "str": "!!str x",
        "int": "!!int 5",
        "float": "!!float 5.5",
        "bool": "!!bool true",
        "null": "!!null ~",
        "map": "!!map {b: 1}",
        "seq": "!!seq [1]",
    }
    assert "a" in load_yaml(f"a: {samples[tag]}\n")  # type: ignore[operator]


def test_merge_key_refused() -> None:
    assert "<<" in refused("c:\n  <<: {b: 1}\n")


def test_quoted_merge_key_refused() -> None:
    assert "<<" in refused("c:\n  '<<': 1\n")


def test_duplicate_key_refused() -> None:
    assert "duplicate" in refused("a: 1\na: 2\n")


def test_duplicate_nested_key_refused() -> None:
    assert "duplicate" in refused("x:\n  a: 1\n  b: 2\n  a: 3\n")


def test_same_key_in_sibling_mappings_is_fine() -> None:
    assert load_yaml("x: {a: 1}\ny: {a: 2}\n") == {"x": {"a": 1}, "y": {"a": 2}}


def test_duplicate_flow_mapping_key_refused() -> None:
    assert "duplicate" in refused("x: {a: 1, a: 2}\n")


def test_duplicate_key_with_different_quoting_refused() -> None:
    assert "duplicate" in refused("a: 1\n'a': 2\n")


@pytest.mark.parametrize("key", ["1", "true", "null", "~", "1.5"])
def test_non_string_key_refused(key: str) -> None:
    assert "key" in refused(f"{key}: 1\n")


def test_quoted_scalar_keys_are_strings() -> None:
    assert load_yaml("'1': a\n\"true\": b\n") == {"1": "a", "true": "b"}


def test_complex_key_refused() -> None:
    assert "key" in refused("? [a, b]\n: 1\n")


def test_nan_refused() -> None:
    assert "nan" in refused("a: .nan\n").lower()


@pytest.mark.parametrize("text", [".NaN", ".NAN", ".nan"])
def test_nan_spellings_refused(text: str) -> None:
    assert refused(f"a: {text}\n")


@pytest.mark.parametrize("text", [".inf", "-.inf", "+.inf", ".Inf", ".INF"])
def test_inf_refused(text: str) -> None:
    assert refused(f"a: {text}\n")


def test_overflowing_float_refused() -> None:
    assert refused("a: 1e999\n")


def test_quoted_nan_is_a_string() -> None:
    assert load_yaml("a: '.nan'\n") == {"a": ".nan"}


def test_depth_20_allowed_and_21_refused() -> None:
    ok = "[" * 19 + "]" * 19  # 19 sequences inside the top mapping value = depth 20
    assert load_yaml(f"a: {ok}\n") is not None
    too_deep = "[" * 20 + "]" * 20
    assert "deep" in refused(f"a: {too_deep}\n")


def test_depth_block_style_refused() -> None:
    lines = "".join("  " * i + f"k{i}:\n" for i in range(25)) + "  " * 25 + "x: 1\n"
    assert "deep" in refused(lines)


def test_huge_nesting_does_not_recurse() -> None:
    assert "deep" in refused("[" * 100_000)


def test_unbalanced_flow_is_refused_not_crash() -> None:
    assert refused("a: [1, 2\n")


def test_multiple_documents_refused() -> None:
    assert "document" in refused("a: 1\n---\nb: 2\n")


def test_directive_tag_redefinition_cannot_smuggle_a_tag() -> None:
    assert "tag" in refused("%TAG ! tag:evil.example,2000:\n---\na: !x 1\n")


@pytest.mark.parametrize("text", ["yes", "no", "on", "off", "y", "n", "Yes"])
def test_yaml_1_1_booleans_stay_strings(text: str) -> None:
    assert load_yaml(f"a: {text}\n") == {"a": text}


def test_numbers_follow_the_core_schema() -> None:
    doc = load_yaml("a: 0755\nb: 0x10\nc: 0o17\nd: 1_000\ne: 1:30\nf: 2001-01-01\ng: 0b11\nh: -3\n")
    assert doc == {
        "a": 755,
        "b": 16,
        "c": 15,
        "d": "1_000",
        "e": "1:30",
        "f": "2001-01-01",
        "g": "0b11",
        "h": -3,
    }


def test_long_zero_prefix_small_value_accepted() -> None:
    zeros = "0" * 41
    assert load_yaml(f"a: {zeros}5\nb: 0x{zeros}ff\nc: 0o{zeros}7\nd: 00\ne: 0\n") == {
        "a": 5,
        "b": 255,
        "c": 7,
        "d": 0,
        "e": 0,
    }


@pytest.mark.parametrize("value", [str(2**63), hex(2**63), oct(2**63)])
def test_long_zero_prefix_out_of_range_still_refused(value: str) -> None:
    prefix, body = (value[:2], value[2:]) if value[:2] in ("0x", "0o") else ("", value)
    with pytest.raises(YamlRefused):
        load_yaml(f"a: {prefix}{'0' * 41}{body}\n")


def test_huge_nonzero_decimal_refused() -> None:
    with pytest.raises(YamlRefused):
        load_yaml("a: " + "7" * 5000 + "\n")


def test_booleans_and_null_spellings() -> None:
    assert load_yaml("a: [true, True, TRUE, false, null, Null, ~, '']\nb:\n") == {
        "a": [True, True, True, False, None, None, None, ""],
        "b": None,
    }


def test_control_character_refused() -> None:
    assert refused("a: \x07\n")


def test_nul_refused() -> None:
    assert refused("a: b\x00c\n")


def test_lone_surrogate_text_refused() -> None:
    assert refused("a: \ud800\n")


def test_huge_integer_refused() -> None:
    assert refused("a: " + "9" * 5000 + "\n")


def test_error_does_not_echo_content() -> None:
    message = refused("secret-token: [unclosed\n")
    assert "secret-token" not in message


def test_error_for_alias_does_not_echo_content() -> None:
    message = refused("a: &topsecret 1\nb: *topsecret\n")
    assert "topsecret" not in message


def test_error_has_a_line() -> None:
    assert "line 2" in refused("a: 1\nb: &x 2\n")


def test_tab_indentation_refused() -> None:
    assert refused("a:\n\tb: 1\n")


def test_unicode_keys_and_values() -> None:
    assert load_yaml("goals: 'été \U0001f600'\n") == {"goals": "été \U0001f600"}


# --- explicit core tags cannot widen the grammar (R1, R2, R3) -----------------------------

SENTINEL = "TopSecretSentinel"


@pytest.mark.parametrize(
    "text",
    [
        f"a: !!bool {SENTINEL}\n",
        'a: !!float ""\n',
        "a: !!float\n",
        "a: !!int 1_000\n",
        "a: !!int --5\n",
        'a: !!int " 12 "\n',
        f"a: !!int {SENTINEL}\n",
        f"a: !!null {SENTINEL}\n",
        "a: !!float .inf\n",
        "a: !!bool yes\n",
        f"a: !!map {SENTINEL}\n",
        f"a: !!seq {SENTINEL}\n",
    ],
)
def test_explicit_core_tag_must_match_its_grammar(text: str) -> None:
    message = refused(text)
    assert SENTINEL.lower() not in message.lower()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a: !!int 12\n", {"a": 12}),
        ("a: !!int 0x1F\n", {"a": 31}),
        ("a: !!float 1.5\n", {"a": 1.5}),
        ("a: !!bool true\n", {"a": True}),
        ("a: !!null ~\n", {"a": None}),
        ("a: !!str 12\n", {"a": "12"}),
    ],
)
def test_explicit_core_tag_with_matching_text_is_fine(text: str, expected: object) -> None:
    assert load_yaml(text) == expected


@pytest.mark.parametrize("text", ["a: 0x" + "f" * 5000 + "\n", "a: 9223372036854775808\n"])
def test_integer_of_64_bits_or_more_refused(text: str) -> None:
    assert "range" in refused(text)


def test_integer_just_under_64_bits_is_fine() -> None:
    assert load_yaml("a: 9223372036854775807\nb: -9223372036854775807\n") == {
        "a": 2**63 - 1,
        "b": -(2**63 - 1),
    }


@pytest.mark.parametrize("char", ["\x85", "\u2028", "\u2029"])
def test_unicode_line_breaks_refused(char: str) -> None:
    assert refused(f"a: x{char}b: y\n")
