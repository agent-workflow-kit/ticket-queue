"""Identifier grammars: every one matched with fullmatch, accept and reject at the bounds."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest

from ticket_queue import grammars as g
from ticket_queue.exitcodes import TqError

A = "a"


def _bad(fn: Callable[..., Any], raw: str, *args: Any) -> TqError:
    with pytest.raises(TqError) as info:
        fn(raw, *args)
    assert info.value.code == "invalid_argument"
    assert info.value.exit_code == 2
    return info.value


HOSTILE_SUFFIXES = [
    "\n",
    "\r\n",
    " ",
    "\x00",
    "\x1b[31m",
    "\u202e",  # bidi override
    "\u200b",  # zero width space
    "\u00a0",
    "\udc80",  # lone surrogate (surrogateescape)
    "\u00e9",
]

# name: (function, accepted, rejected). Bounds are spelled out per grammar.
CASES: dict[str, tuple[Callable[..., Any], list[str], list[str]]] = {
    "site": (
        g.site_name,
        ["a", "A", "0", "a-b_c", "a" * 64, "9x"],
        ["", "_a", "-a", "a" * 65, "a.b", "a b", "a:b", "é", "ａ"],
    ),
    "board": (
        g.board_name,
        ["a", "a0", "a-b_c", "a" * 64],
        ["", "A", "0a", "_a", "-a", "a" * 65, "a.b", "aB", "ａ"],
    ),
    "holder": (
        g.holder,
        ["a", "a" * 256, "agent-1@host:2/x#y+z=1,2.3_4", "="],
        ["", "a" * 257, "a b", "a\n", "é", "a;b", "a$b", "a'b", "a(b)"],
    ),
    "decision_id": (
        g.decision_id,
        ["a", "a" * 128, "a.b_c:d@e/f-g"],
        ["", "a" * 129, "a b", "a#b", "a=b", "a+b", "é", "a,b"],
    ),
    "label_key": (
        g.label_key,
        ["a", "0", "a" * 64, "a.b_c-d", "0a"],
        ["", "A", "_a", "-a", ".a", "a" * 65, "a b", "a=b", "é"],
    ),
    "label_value": (
        g.label_value,
        ["", "a", "a" * 256, "A=b:c/d#e@f+g,h.i_j-k"],
        ["a" * 257, "a b", "\u00e9", "a;b", "a\n"],
    ),
}


@pytest.mark.parametrize("name", list(CASES))
def test_accepts_and_rejects(name: str) -> None:
    fn, ok, bad = CASES[name]
    for raw in ok:
        assert fn(raw) == raw, (name, raw)
    for raw in bad:
        _bad(fn, raw)


@pytest.mark.parametrize("name", list(CASES))
@pytest.mark.parametrize("suffix", HOSTILE_SUFFIXES)
def test_trailing_hostile_text_is_rejected(name: str, suffix: str) -> None:
    fn, ok, _ = CASES[name]
    for raw in ok:
        _bad(fn, raw + suffix)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("proj-12", "PROJ-12"), ("A-1", "A-1"), ("a_b2-0", "A_B2-0"), ("Ab-9", "AB-9")],
)
def test_key_is_printed_upper_case(raw: str, expected: str) -> None:
    assert g.ticket_key(raw) == expected


@pytest.mark.parametrize(
    "raw", ["", "A", "A-", "-1", "A-1x", "A-1\n", "A-\uff11", "\u017f-1", "\u0131-1"]
)
def test_key_rejects(raw: str) -> None:
    _bad(g.ticket_key, raw)


def test_key_length_bound() -> None:
    assert g.ticket_key("A" * 125 + "-12") == "A" * 125 + "-12"  # 128 characters
    _bad(g.ticket_key, "A" * 126 + "-12")  # 129


def test_key_homoglyphs_and_nfkc_forms_are_not_folded() -> None:
    # fullwidth letters, Cyrillic letters, fullwidth digit, non-breaking hyphen, Kelvin sign
    for raw in ("\uff21\uff22-1", "\u0410\u0412-1", "AB-\uff11", "AB\u2011" + "1", "\u212a-1"):
        _bad(g.ticket_key, raw)
    assert g.ticket_key("k-1") == "K-1"


def test_ticket_arg_plain_and_site_prefixed() -> None:
    assert g.ticket_arg("proj-1") == "PROJ-1"
    assert g.ticket_arg("Site_1:proj-1") == "Site_1:PROJ-1"
    assert g.parse_ticket_arg("s:a-1") == ("s", "A-1")
    assert g.parse_ticket_arg("a-1") == (None, "A-1")


@pytest.mark.parametrize(
    "raw",
    [
        "",
        ":A-1",
        "s:",
        "s:s:A-1",
        "s::A-1",
        "-s:A-1",
        "s :A-1",
        "https://example.invalid/browse/A-1",
        "http://x/A-1",
        "a" * 65 + ":A-1",
        "s:" + "A" * 127 + "-1",
        "A-1/../../etc/passwd",
        "../A-1",
        "s/x:A-1",
    ],
)
def test_ticket_arg_rejects(raw: str) -> None:
    _bad(g.ticket_arg, raw)


def test_ticket_arg_site_bound() -> None:
    assert g.parse_ticket_arg("a" * 64 + ":A-1")[0] == "a" * 64


# --- labels ---------------------------------------------------------------------------------------


def test_label_splits_at_first_equals() -> None:
    assert g.parse_label("k=v=w") == ("k", "v=w")
    assert g.parse_label("k=") == ("k", "")
    assert g.label("a.b=1:2") == "a.b=1:2"


@pytest.mark.parametrize("raw", ["", "k", "=v", "K=v", "k=v w", "k=é", "k=" + "v" * 257, "k\n=v"])
def test_label_rejects(raw: str) -> None:
    _bad(g.label, raw)


def test_label_bounds() -> None:
    g.label("k" * 64 + "=" + "v" * 256)
    _bad(g.label, "k" * 65 + "=v")


def test_label_set_limits() -> None:
    g.check_labels([f"k{i}=v" for i in range(16)])
    with pytest.raises(TqError) as info:
        g.check_labels([f"k{i}=v" for i in range(17)])
    assert (info.value.code, info.value.reason, info.value.exit_code) == (
        "invalid_argument",
        "too_many_labels",
        2,
    )
    g.check_labels(["k=" + "v" * 256] * 7 + ["k=v"])  # 7 * 258 + 3 = 1809
    with pytest.raises(TqError) as info:
        g.check_labels(["k=" + "v" * 256] * 8)  # 2064 bytes
    assert info.value.reason == "too_many_labels"
    g.check_labels([])


def test_label_set_total_is_exactly_2_kib() -> None:
    one = "k=" + "v" * 254  # 256
    g.check_labels([one] * 8)  # 2048
    with pytest.raises(TqError):
        g.check_labels([one] * 8 + ["k="])  # 2050


# --- durations ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "delta"),
    [
        ("1ms", timedelta(milliseconds=1)),
        ("1s", timedelta(seconds=1)),
        ("90m", timedelta(minutes=90)),
        ("12h", timedelta(hours=12)),
        ("3d", timedelta(days=3)),
        ("2w", timedelta(weeks=2)),
        ("5214w", timedelta(weeks=5214)),
        ("0s", timedelta(0)),
        ("000001s", timedelta(seconds=1)),
    ],
)
def test_parse_duration(raw: str, delta: timedelta) -> None:
    assert g.parse_duration(raw) == delta


@pytest.mark.parametrize(
    "raw",
    ["", "1", "s", "1x", "1S", "-1s", "+1s", "1.5s", "1 s", "1s ", "1s\n", "1m1s", "1999999s"]
    + ["1_0s", "１s", "1ｓ", "0x10s", "1e3s", "1ss", "1sm", "1Ms"],
)
def test_parse_duration_rejects(raw: str) -> None:
    _bad(g.parse_duration, raw)


def test_duration_digit_bound() -> None:
    assert g.parse_duration("999999s") == timedelta(seconds=999999)
    _bad(g.parse_duration, "1000000s")


def test_duration_cap_is_one_hundred_years() -> None:
    assert g.MAX_DURATION == timedelta(seconds=3_153_600_000)
    for ok in ("36500d", "876000h", "5214w"):
        assert g.parse_duration(ok) <= g.MAX_DURATION
    assert g.parse_duration("36500d") == g.MAX_DURATION
    assert g.parse_duration("876000h") == g.MAX_DURATION
    for over in ("36501d", "876001h", "5215w", "999999w", "999999d"):
        err = _bad(g.parse_duration, over, "--for")
        assert "--for" in err.message and "100 years" in err.message


def test_interval_flag_allows_zero_but_not_garbage() -> None:
    assert g.interval_flag("0s", "--interval") == "0s"
    assert g.interval_flag("30s", "--interval") == "30s"
    _bad(g.interval_flag, "1x", "--interval")
    _bad(g.interval_flag, "999999w", "--interval")


def test_positive_duration_flag_rejects_zero() -> None:
    assert g.duration_flag("1s", "--for") == "1s"
    err = _bad(g.duration_flag, "0s", "--for")
    assert "--for" in err.message
    _bad(g.duration_flag, "0ms", "--expires")


def test_ttl_is_at_least_one_second() -> None:
    assert g.ttl("1s") == "1s"
    assert g.ttl("1000ms") == "1000ms"
    assert g.ttl("2d") == "2d"
    _bad(g.ttl, "999ms")
    _bad(g.ttl, "0s")
    _bad(g.ttl, "1d ")


def test_ttl_seconds_rounds_up() -> None:
    assert g.ttl_seconds("1500ms") == 2
    assert g.ttl_seconds("1001ms") == 2
    assert g.ttl_seconds("1000ms") == 1
    assert g.ttl_seconds("2m") == 120


# --- cron interval --------------------------------------------------------------------------------


@pytest.mark.parametrize("raw", sorted(g.CRON_INTERVALS))
def test_cron_interval_accepts_the_listed_values(raw: str) -> None:
    assert g.cron_interval(raw) == raw


def test_cron_interval_list_is_the_interface_list() -> None:
    assert g.CRON_INTERVALS == (
        "1m 2m 3m 4m 5m 6m 10m 12m 15m 20m 30m 1h 2h 3h 4h 6h 8h 12h 24h".split()
    )


@pytest.mark.parametrize(
    "raw", ["", "7m", "60m", "5", "5M", "05m", "1d", "25h", "0m", "5m\n", "x" * 5000]
)
def test_cron_interval_rejects_with_reason(raw: str) -> None:
    err = _bad(g.cron_interval, raw)
    assert err.reason == "invalid_interval"
    assert "15m" in err.message and "24h" in err.message


def test_errors_never_echo_unsafe_or_huge_values() -> None:
    err = _bad(g.holder, "\x1b]0;x\x07" + "a" * 100_000)
    assert "\x1b" not in err.message and "\x07" not in err.message
    assert len(err.message) < 400


# --- bounded matching -----------------------------------------------------------------------------


@pytest.mark.parametrize("fn", [g.ticket_arg, g.label, g.holder, g.decision_id, g.parse_duration])
@pytest.mark.parametrize(
    "payload",
    [
        "a" * 1_000_000,
        "A-" + "1" * 1_000_000,
        "a_" * 500_000 + "!",
        ":" * 1_000_000,
        "=" * 1_000_000,
    ],
)
def test_huge_input_rejected_fast(fn: Callable[[str], Any], payload: str) -> None:
    start = time.monotonic()
    with pytest.raises(TqError):
        fn(payload)
    assert time.monotonic() - start < 1
