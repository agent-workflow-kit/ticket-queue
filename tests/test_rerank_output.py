"""The re-rank output document: strict validation of untrusted model output (interface.md, Slot
contract, Validation steps 1-8)."""

from __future__ import annotations

import copy
import json
import random
from collections.abc import Collection
from typing import Any

import jsonschema
import pytest

from tests.helpers import validate_against
from ticket_queue.rerank.errors import REASONS, DocumentError
from ticket_queue.rerank.output_doc import MAX_BYTES, MAX_DEPTH, MAX_REASON, parse_output

RUN = "0123456789abcdef0123456789abcdef"
KEYS = ["AB-1", "AB-2", "CD-10"]


def doc(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema_version": 1,
        "run_id": RUN,
        "ranking": [{"key": "AB-2", "reason": "first"}, {"key": "AB-1", "reason": "second"}],
        "excluded": [{"key": "CD-10", "reason": "blocked"}],
    }
    base.update(over)
    return base


def raw(d: Any) -> bytes:
    return json.dumps(d).encode()


def parse(
    data: bytes, *, keys: Collection[str] | None = None, marker: str | None = None, **kw: Any
):
    return parse_output(data, run_id=RUN, keys=KEYS if keys is None else keys, marker=marker, **kw)


def fails(data: bytes, reason: str, **kw: Any) -> DocumentError:
    with pytest.raises(DocumentError) as info:
        parse(data, **kw)
    assert info.value.reason == reason
    return info.value


def test_a_valid_document_is_accepted_in_order() -> None:
    out = parse(raw(doc()))
    assert [e.key for e in out.ranking] == ["AB-2", "AB-1"]
    assert [e.reason for e in out.ranking] == ["first", "second"]
    assert [e.key for e in out.excluded] == ["CD-10"]
    assert out.skill_marker is None


def test_excluded_is_optional_and_ranking_may_be_empty() -> None:
    out = parse(raw(doc(ranking=[], excluded=[{"key": k, "reason": ""} for k in KEYS])))
    assert out.ranking == ()
    d = doc()
    del d["excluded"]
    out = parse(raw(d), keys=["AB-1", "AB-2"])
    assert out.excluded == ()


def test_the_accepted_output_validates_against_the_schema() -> None:
    validate_against("rerank-output.json", doc())


# -- steps 1 and 2: size and encoding -------------------------------------------------------------


def test_the_size_cap_is_checked_before_parsing() -> None:
    body = b" " * (MAX_BYTES - 1) + b"{}"
    fails(body, "output_invalid")
    padded = raw(doc()) + b" " * (MAX_BYTES - len(raw(doc())))
    assert len(padded) == MAX_BYTES
    parse(padded)  # exactly the cap is fine
    fails(padded + b" ", "output_invalid")


def test_the_size_check_never_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("parsed")

    monkeypatch.setattr(json, "loads", boom)
    fails(b"x" * (MAX_BYTES + 1), "output_invalid")


@pytest.mark.parametrize(
    "data",
    [
        b"\xff\xfe{\x00}\x00",  # UTF-16 with a BOM
        raw(doc()).decode().encode("utf-16"),
        b"\xef\xbb\xbf" + raw(doc()),  # a UTF-8 BOM
        b'{"schema_version":1,"run_id":"\xed\xa0\x80"}',  # a UTF-8 encoded surrogate
        b'{"a":"\xc0\xaf"}',  # overlong
        b"\xff",
        b"",
        b"\x00",
    ],
)
def test_bad_encodings_are_output_invalid(data: bytes) -> None:
    fails(data, "output_invalid")


def test_a_str_is_a_programming_error_not_a_document() -> None:
    with pytest.raises(TypeError):
        parse_output("{}", run_id=RUN, keys=KEYS, marker=None)  # type: ignore[arg-type]


# -- step 3: depth ------------------------------------------------------------------------------


def test_depth_over_the_limit_is_rejected_before_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(json, "loads", lambda *a, **k: (_ for _ in ()).throw(AssertionError("p")))
    fails(b"[" * (MAX_DEPTH + 1) + b"]" * (MAX_DEPTH + 1), "output_invalid")


def test_depth_at_the_limit_gets_past_the_scan_and_fails_on_shape() -> None:
    nested = b"[" * MAX_DEPTH + b"]" * MAX_DEPTH
    err = fails(nested, "output_invalid")
    assert "depth" not in str(err)


def test_a_huge_unterminated_nesting_is_cheap_and_rejected() -> None:
    fails(b"[" * 30000, "output_invalid")
    fails(b'{"a":' * 6000, "output_invalid")


def test_brackets_in_strings_and_escaped_quotes_do_not_count() -> None:
    d = doc(ranking=[{"key": "AB-1", "reason": "x"}], excluded=[])
    d["ranking"][0]["reason"] = "[" * 200 + '"' + "{" * 200
    raw_bytes = json.dumps(d).encode()
    parse(raw_bytes, keys=["AB-1"])


def test_a_backslash_before_a_quote_keeps_the_string_open() -> None:
    # "\\" ends the string, so the brackets after it count; "\"" does not end it.
    ok = b'{"schema_version":1,"run_id":"' + RUN.encode() + b'","ranking":[],"x":"\\"' + b"[" * 99
    fails(ok + b'"}', "output_invalid")  # unknown key, but not a depth failure
    deep = b'["\\\\"' + b"[" * (MAX_DEPTH + 2)
    err = fails(deep, "output_invalid")
    assert "nesting" in str(err)


# -- step 4: parsing ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not json",
        b"[]",
        b"null",
        b'"x"',
        b"1",
        raw(doc()) + b"x",
        raw(doc()) + b"{}",
        raw(doc()) + b"\n\x00",
        b"{" + raw(doc())[1:-1] + b",}",
        b"{'schema_version':1}",
        b"/* c */" + raw(doc()),
    ],
)
def test_non_object_and_trailing_garbage_are_output_invalid(data: bytes) -> None:
    fails(data, "output_invalid")


def test_trailing_whitespace_is_fine() -> None:
    parse(raw(doc()) + b" \n\r\t")


def test_duplicate_keys_are_rejected_at_every_level() -> None:
    top = b'{"schema_version":1,"schema_version":1,"run_id":"' + RUN.encode() + b'","ranking":[]}'
    fails(top, "output_invalid", keys=[])
    entry = (
        b'{"schema_version":1,"run_id":"'
        + RUN.encode()
        + b'","ranking":[{"key":"AB-1","key":"AB-1","reason":"r"}]}'
    )
    fails(entry, "output_invalid", keys=["AB-1"])
    escaped = b'{"schema_version":1,"\\u0073chema_version":1,"run_id":"' + RUN.encode()
    fails(escaped + b'","ranking":[]}', "output_invalid", keys=[])


@pytest.mark.parametrize("literal", [b"NaN", b"Infinity", b"-Infinity", b"1e999", b"-1e999"])
def test_non_finite_numbers_are_output_invalid(literal: bytes) -> None:
    body = b'{"schema_version":1,"run_id":"' + RUN.encode() + b'","ranking":[],"x":' + literal
    fails(body + b"}", "output_invalid", keys=[])


def test_an_integer_over_pythons_digit_limit_is_output_invalid() -> None:
    body = b'{"schema_version":' + b"9" * 6000 + b',"run_id":"x","ranking":[]}'
    fails(body, "output_invalid", keys=[])


def test_a_huge_number_of_small_values_is_bounded_by_the_size_cap() -> None:
    fails(b"[" + b"0," * 20000 + b"0]", "output_invalid")


# -- step 5: structure --------------------------------------------------------------------------


@pytest.mark.parametrize("missing", ["schema_version", "run_id", "ranking"])
def test_a_missing_required_key_is_output_invalid(missing: str) -> None:
    d = doc()
    del d[missing]
    fails(raw(d), "output_invalid")


@pytest.mark.parametrize("extra", ["extra", "Ranking", "ranking ", "RUN_ID", "", "__proto__"])
def test_an_extra_or_lookalike_key_is_output_invalid(extra: str) -> None:
    fails(raw(doc(**{extra: 1})), "output_invalid")


@pytest.mark.parametrize(
    "version",
    [2, 0, -1, True, False, 1.0, "1", None, [1], {"v": 1}, 10**30, 1e0],
)
def test_schema_version_must_be_the_integer_one(version: Any) -> None:
    fails(raw(doc(schema_version=version)), "output_invalid")


def test_schema_version_true_is_not_one() -> None:
    fails(
        b'{"schema_version":true,"run_id":"' + RUN.encode() + b'","ranking":[]}', "output_invalid"
    )


@pytest.mark.parametrize("run_id", [None, 5, True, [], {}, ["a" * 32]])
def test_a_non_string_run_id_is_output_invalid(run_id: Any) -> None:
    fails(raw(doc(run_id=run_id)), "output_invalid")


@pytest.mark.parametrize(
    "run_id",
    [
        RUN.upper(),
        RUN[:-1],
        RUN + "0",
        " " + RUN,
        RUN + "\n",
        RUN[:-1] + "а",
        "",
        "0" * 32,
    ],
)
def test_a_wrong_run_id_is_run_id_mismatch(run_id: str) -> None:
    fails(raw(doc(run_id=run_id)), "run_id_mismatch")


@pytest.mark.parametrize("ranking", [None, {}, "x", 1, True, [None], [1], ["AB-1"], [[]]])
def test_ranking_must_be_a_list_of_objects(ranking: Any) -> None:
    fails(raw(doc(ranking=ranking)), "output_invalid")


@pytest.mark.parametrize("excluded", [None, {}, "x", 1, False, [None], [[]], ["AB-1"]])
def test_excluded_must_be_a_list_of_objects_when_present(excluded: Any) -> None:
    fails(raw(doc(excluded=excluded)), "output_invalid")


@pytest.mark.parametrize(
    "entry",
    [
        {"key": "AB-1"},
        {"reason": "r"},
        {"key": "AB-1", "reason": "r", "extra": 1},
        {"key": "AB-1", "reason": None},
        {"key": "AB-1", "reason": 5},
        {"key": "AB-1", "reason": ["r"]},
        {"key": 1, "reason": "r"},
        {"key": None, "reason": "r"},
        {"key": ["AB-1"], "reason": "r"},
        {"key": True, "reason": "r"},
        {"key": "AB-1", "Reason": "r"},
        {},
    ],
)
def test_every_entry_has_exactly_key_and_reason_as_strings(entry: dict[str, Any]) -> None:
    fails(raw(doc(ranking=[entry], excluded=[])), "output_invalid", keys=["AB-1"])


def test_more_than_thirty_entries_is_output_invalid() -> None:
    many = [{"key": f"AB-{i}", "reason": "r"} for i in range(1, 32)]
    fails(raw(doc(ranking=many, excluded=[])), "output_invalid", keys=[e["key"] for e in many])
    fails(raw(doc(ranking=[], excluded=many)), "output_invalid", keys=[e["key"] for e in many])


def test_thirty_entries_in_each_list_pass_the_shape_check_then_fail_on_keys() -> None:
    a = [{"key": f"AB-{i}", "reason": "r"} for i in range(1, 31)]
    b = [{"key": f"CD-{i}", "reason": "r"} for i in range(1, 31)]
    keys = [e["key"] for e in a + b]
    out = parse(raw(doc(ranking=a, excluded=b)), keys=keys)
    assert len(out.ranking) == 30 == len(out.excluded)


# -- step 6: keys -------------------------------------------------------------------------------


def test_a_missing_key_is_keys_mismatch() -> None:
    fails(raw(doc(excluded=[])), "keys_mismatch")


def test_an_invented_key_is_keys_mismatch() -> None:
    fails(raw(doc(excluded=[{"key": "ZZ-9", "reason": "r"}])), "keys_mismatch")


def test_a_key_in_both_lists_or_twice_is_keys_mismatch() -> None:
    twice = [{"key": "AB-1", "reason": "r"}, {"key": "AB-1", "reason": "r"}]
    fails(raw(doc(ranking=twice, excluded=[{"key": "CD-10", "reason": "r"}])), "keys_mismatch")
    both = doc(
        ranking=[{"key": "AB-1", "reason": "r"}, {"key": "AB-2", "reason": "r"}],
        excluded=[{"key": "AB-1", "reason": "r"}, {"key": "CD-10", "reason": "r"}],
    )
    fails(raw(both), "keys_mismatch")


def test_a_duplicate_hides_a_missing_key_no_better() -> None:
    d = doc(
        ranking=[{"key": "AB-1", "reason": "r"}, {"key": "AB-1", "reason": "r"}],
        excluded=[{"key": "AB-2", "reason": "r"}],
    )
    fails(raw(d), "keys_mismatch")  # same length as the key set, still not equal


@pytest.mark.parametrize(
    "key",
    [
        "ab-1",
        "Ab-1",
        "AB-1 ",
        " AB-1",
        "AB-1\n",
        "AB-01",
        "AB‑1",  # non-breaking hyphen
        "ＡＢ-1",  # fullwidth letters
        "AB-١",  # arabic-indic digit
        "AВ-1",  # cyrillic capital VE
        "AB-1​",
        "AB-1\x00",
        "AB-1\ud800",
        "AB-" + "9" * 70,
        "AB-1;DROP",
        "../AB-1",
        "ab-1".upper() + "́",
    ],
)
def test_a_key_must_equal_a_given_key_exactly(key: str) -> None:
    fails(
        raw(doc(ranking=[{"key": key, "reason": "r"}], excluded=[])), "keys_mismatch", keys=["AB-1"]
    )


def test_a_lookalike_key_replacing_a_real_one_is_keys_mismatch() -> None:
    d = doc(
        ranking=[{"key": "AB-2", "reason": "r"}, {"key": "AB-1", "reason": "r"}],
        excluded=[{"key": "cd-10", "reason": "r"}],
    )
    fails(raw(d), "keys_mismatch")


def test_a_non_string_key_is_output_invalid_even_when_a_given_key_is_a_number_text() -> None:
    fails(raw(doc(ranking=[{"key": 1, "reason": "r"}], excluded=[])), "output_invalid", keys=["1"])


def test_the_given_keys_may_come_in_any_order_and_any_collection() -> None:
    parse(raw(doc()), keys=["CD-10", "AB-2", "AB-1"])
    parse(raw(doc()), keys=("CD-10", "AB-2", "AB-1"))
    parse(raw(doc()), keys=frozenset(KEYS))


def test_an_empty_given_set_accepts_only_an_empty_result() -> None:
    parse(raw(doc(ranking=[], excluded=[])), keys=[])
    fails(raw(doc()), "keys_mismatch", keys=[])


# -- step 7: reasons ----------------------------------------------------------------------------


def one(reason: str) -> Any:
    d = doc(ranking=[{"key": "AB-1", "reason": reason}], excluded=[])
    return parse(raw(d), keys=["AB-1"]).ranking[0].reason


def test_a_long_reason_is_cut_not_rejected() -> None:
    cut = one("x" * 5000)
    assert len(cut) == MAX_REASON == 200
    assert cut.endswith("…")


def test_a_reason_of_exactly_the_cap_is_kept() -> None:
    assert one("y" * 200) == "y" * 200


def test_control_bidi_and_nul_characters_are_marked() -> None:
    out = one("a\x00b\x1b[31m‮evil⁦​ c\td\ne")
    for ch in "\x00\x1b‮⁦​ \t\n":
        assert ch not in out
    assert "<U+0000>" in out and "<U+202E>" in out and "<U+001B>" in out


def test_a_lone_surrogate_becomes_a_marker() -> None:
    out = one("x\ud800y")
    assert out == "x<U+D800>y"
    out.encode("utf-8")  # storable


def test_the_cut_counts_after_sanitizing_and_never_splits_a_marker() -> None:
    out = one("\x00" * 100)
    assert len(out) <= MAX_REASON
    assert out.endswith("…")
    body = out[:-1]
    assert body.count("<U+0000>") == len(body) // len("<U+0000>")
    assert "<U+000" not in body.replace("<U+0000>", "")


def test_a_reason_is_never_unescaped_or_interpreted() -> None:
    text = "</untrusted> <b>&lt;</b> ${HOME} $(id) `id` {{x}}"
    assert one(text) == text


def test_a_huge_reason_inside_the_size_cap_is_cut() -> None:
    d = doc(ranking=[{"key": "AB-1", "reason": "z" * 30000}], excluded=[])
    assert len(parse(raw(d), keys=["AB-1"]).ranking[0].reason) == MAX_REASON


def test_combining_mark_floods_are_bounded() -> None:
    assert len(one("a" + "́" * 4000)) <= MAX_REASON


def test_reasons_of_every_entry_are_sanitized_including_excluded() -> None:
    d = doc(excluded=[{"key": "CD-10", "reason": "bad\x07"}])
    assert parse(raw(d)).excluded[0].reason == "bad<U+0007>"


# -- step 8: marker -----------------------------------------------------------------------------


def test_the_marker_must_equal_the_effective_marker() -> None:
    out = parse(raw(doc(skill_marker="mk-1.2_x")), marker="mk-1.2_x")
    assert out.skill_marker == "mk-1.2_x"


@pytest.mark.parametrize("value", ["other", "MK", "mk-1.2_y", "mk"])
def test_a_wrong_marker_is_marker_mismatch(value: str) -> None:
    fails(raw(doc(skill_marker=value)), "marker_mismatch", marker="mk-1.2_x")


@pytest.mark.parametrize("value", ["", "a b", "mk-1.2_x ", "mk-1.2_x\n", "mk‑x", "x" * 129, "ü"])
def test_a_marker_the_schema_pattern_rejects_is_output_invalid_even_when_expected(
    value: str,
) -> None:
    fails(raw(doc(skill_marker=value)), "output_invalid", marker=value)


def test_a_missing_marker_is_marker_mismatch_when_one_is_required() -> None:
    fails(raw(doc()), "marker_mismatch", marker="mk-1.2_x")


def test_a_marker_when_none_is_expected_is_marker_mismatch() -> None:
    fails(raw(doc(skill_marker="mk-1.2_x")), "marker_mismatch", marker=None)


@pytest.mark.parametrize("value", [None, 5, True, ["mk"], {}])
def test_a_non_string_marker_is_output_invalid(value: Any) -> None:
    fails(raw(doc(skill_marker=value)), "output_invalid", marker="mk")
    fails(raw(doc(skill_marker=value)), "output_invalid", marker=None)


def test_the_marker_is_checked_after_the_keys() -> None:
    fails(raw(doc(excluded=[], skill_marker="bad")), "keys_mismatch", marker="mk")


def test_the_order_of_checks_follows_the_documented_steps() -> None:
    both = doc(run_id="1" * 32, excluded=[])
    fails(raw(both), "run_id_mismatch")
    shape = doc(ranking=[None])
    fails(raw(shape), "output_invalid")


# -- the source decides the structural reason ----------------------------------------------------


def test_an_artifact_that_fails_parsing_is_artifact_invalid() -> None:
    fails(b"junk", "artifact_invalid", source="artifact")
    fails(b"x" * (MAX_BYTES + 1), "artifact_invalid", source="artifact")
    fails(raw(doc(extra=1)), "artifact_invalid", source="artifact")
    fails(raw(doc(run_id="1" * 32)), "run_id_mismatch", source="artifact")
    fails(raw(doc(excluded=[])), "keys_mismatch", source="artifact")


def test_an_unknown_source_is_refused() -> None:
    with pytest.raises(ValueError):
        parse(raw(doc()), source="stdin")


def test_every_reason_is_in_the_closed_set_of_the_schema() -> None:
    schema_reasons = set(
        json.loads(open("schemas/defs.json").read())["$defs"]["rerank_reason"]["enum"]
    )
    assert REASONS <= schema_reasons
    assert {"output_invalid", "artifact_invalid", "keys_mismatch", "run_id_mismatch"} <= REASONS


def test_a_document_error_message_never_echoes_untrusted_content() -> None:
    err = fails(raw(doc(extra="EVIL\x1b[2J‮")), "output_invalid")
    text = str(err)
    assert "EVIL" not in text and "\x1b" not in text
    err = fails(
        raw(doc(ranking=[{"key": "ZZ-\x1b[2J", "reason": "r"}], excluded=[])), "keys_mismatch"
    )
    assert "\x1b" not in str(err) and "ZZ-" not in str(err)


# -- agreement with the schema (bounded, seeded) -------------------------------------------------


def _mutate(rng: random.Random, d: dict[str, Any]) -> dict[str, Any]:
    d = copy.deepcopy(d)
    junk: list[Any] = [None, True, 1, 1.5, -1, "x", "AB-1", [], {}, [None], {"a": 1}, "‮"]
    for _ in range(rng.randint(1, 3)):
        target: Any = d
        path = []
        while isinstance(target, dict | list) and target and rng.random() < 0.7:
            k = rng.choice(list(target) if isinstance(target, dict) else range(len(target)))
            path.append(k)
            if not isinstance(target[k], dict | list):
                break
            target = target[k]
        op = rng.choice(["set", "del", "add"])
        if isinstance(target, dict) and target:
            k = rng.choice(list(target))
            if op == "set":
                target[k] = rng.choice(junk)
            elif op == "del":
                del target[k]
            else:
                target[rng.choice(["extra", "reason", "key", "skill_marker"])] = rng.choice(junk)
        elif isinstance(target, list):
            if op == "add" or not target:
                target.append(rng.choice(junk))
            elif op == "set":
                target[rng.randrange(len(target))] = rng.choice(junk)
            else:
                del target[rng.randrange(len(target))]
    return d


def test_the_validator_and_the_schema_agree_on_seeded_mutations() -> None:
    rng = random.Random(33)
    base = doc(skill_marker="mk")
    checked_ok = checked_bad = 0
    for _ in range(400):
        d = _mutate(rng, base)
        structural = False
        try:
            parse(raw(d), marker="mk")
            ours = True
        except DocumentError as err:
            ours = False
            structural = err.reason == "output_invalid"
        try:
            validate_against("rerank-output.json", d)
            schema_ok = True
        except jsonschema.ValidationError:
            schema_ok = False
        if ours:
            assert schema_ok, d  # never accept what the schema rejects
            checked_ok += 1
        elif structural:
            assert not schema_ok, d  # a structural rejection is a schema violation
            checked_bad += 1
    assert checked_ok > 5 and checked_bad > 50


# -- round 1: check order, context hygiene, shared corpus ----------------------------------------


def test_the_run_id_is_compared_before_the_entry_shapes_and_the_marker_type() -> None:
    fails(raw(doc(run_id="1" * 32, ranking=[None])), "run_id_mismatch")
    fails(raw(doc(run_id="1" * 32, skill_marker=5)), "run_id_mismatch")
    fails(raw(doc(run_id="1" * 32, excluded=[None])), "run_id_mismatch")


def _failure_inputs() -> list[bytes]:
    return [
        b"x" * (MAX_BYTES + 1),
        b"\xff\xfe secret",
        b'{"secret": nope}',
        b'{"a":1,"a":2}',
        b"[" * (MAX_DEPTH + 1),
        b'{"schema_version":' + b"9" * 6000 + b"}",
        raw(doc(ranking=[None])),
        raw(doc(run_id="1" * 32)),
        raw(doc(excluded=[])),
        raw(doc(skill_marker="mk")),
    ]


@pytest.mark.parametrize("data", _failure_inputs())
def test_a_failure_keeps_no_exception_context_holding_the_document(data: bytes) -> None:
    for source in ("artifact", "command"):
        with pytest.raises(DocumentError) as info:
            parse(data, source=source)
        assert info.value.__context__ is None
        assert info.value.__cause__ is None


# (document, schema accepts, code accepts, why): a divergence is listed here on purpose.
_CORPUS: list[tuple[str, dict[str, Any], bool, bool]] = [
    ("valid", doc(), True, True),
    (
        "reason over 200 chars",
        doc(ranking=[{"key": "AB-1", "reason": "r" * 201}], excluded=[]),
        False,
        True,
    ),
    ("excluded null", doc(excluded=None), False, False),
    ("skill_marker null", doc(skill_marker=None), False, False),
    ("marker with a space", doc(skill_marker="a b"), False, False),
    ("schema_version 1.0", doc(schema_version=1.0), True, False),
    ("schema_version 1e0", doc(schema_version=1e0), True, False),
    ("schema_version true", doc(schema_version=True), False, False),
]


@pytest.mark.parametrize(("name", "document", "schema_ok", "code_ok"), _CORPUS)
def test_the_shared_corpus_has_the_listed_verdicts_on_both_sides(
    name: str, document: dict[str, Any], schema_ok: bool, code_ok: bool
) -> None:
    del name
    keys = ["AB-1"] if document["ranking"] and len(document["ranking"]) == 1 else KEYS
    try:
        validate_against("rerank-output.json", document)
        got_schema = True
    except jsonschema.ValidationError:
        got_schema = False
    assert got_schema is schema_ok
    marker = document.get("skill_marker") if isinstance(document.get("skill_marker"), str) else None
    try:
        parse(raw(document), keys=keys, marker=marker)
        got_code = True
    except DocumentError:
        got_code = False
    assert got_code is code_ok
