"""``claim KEY``: live read, transaction, TTL and renewal (issue #25)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.golden import assert_golden
from ticket_queue import cmd_claim, liveread, store
from ticket_queue.exitcodes import TqError

from .claimhelpers import (
    FakeBins,
    claim,
    claim_rows,
    config_file,
    fails,
    good,
    live,
    ok,
    sql,
    when,
)
from .manualhelpers import dump, events, run, seed
from .readhelpers import add_claim, add_pin, add_skip, seed_ok, stamp

NOW = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    return config_file(tmp_path)


def hidden_cfg(tmp_path: Path) -> Path:
    return config_file(
        tmp_path,
        "ticketctl: {default_site: main}\nhidden: {projects: [SEC]}\n"
        "boards:\n  zeta: {source: {query: q}}\n",
    )


# --- taking a claim ------------------------------------------------------------------------------


def test_a_new_claim_reads_live_stores_and_prints_the_claim(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1", title="live title"))
    before = datetime.now(UTC).replace(microsecond=0)
    body = claim(capsys, cfg, "ab-1", "--holder", "agent-1", "--label", "run=7")
    c = body["claim"]
    assert body["renewed"] is False and body["dry_run"] is False and body["warnings"] == []
    assert body["complete"] is True and body["errors"] == []
    assert (c["key"], c["site"], c["ref"], c["holder"]) == ("AB-1", "main", "main:AB-1", "agent-1")
    assert c["labels"] == ["run=7"] and c["board"] == "zeta" and c["ttl_s"] == 72 * 3600
    assert body["ticket"]["ref"] == "main:AB-1" and body["ticket"]["title"] == "live title"
    assert body["ticket"]["claim"]["ref"] == c["ref"]
    assert when(c["expires_at"]) >= before + timedelta(hours=72)
    assert c["claimed_at"] == c["renewed_at"]
    argv = fakebin.argvs("ticketctl")[0]
    assert "get" in argv and "AB-1" in argv and "main" in argv
    row = claim_rows()[0]
    assert (row["holder"], row["claimed_key"], row["ttl_s"]) == ("agent-1", "AB-1", 72 * 3600)
    assert json.loads(row["labels_json"]) == ["run=7"]
    # the live read replaced the stored title through the single writer
    assert "live title" in sql("SELECT ticket_json FROM tickets")[0][0]
    rec = events("claim")[-1]
    assert (rec["key"], rec["holder"], rec["renewed"], rec["board"]) == (
        "AB-1",
        "agent-1",
        False,
        "zeta",
    )
    assert rec["expires_at"] == c["expires_at"] and rec["actor_source"] == "default"


def test_a_claim_without_a_holder_is_never_renewed(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    body = claim(capsys, cfg, "AB-1")
    assert body["claim"]["holder"] is None
    fails(capsys, cfg, "claim", "AB-1", code=20, error="refused", reason="claimed")
    fails(capsys, cfg, "claim", "AB-1", "--holder", "h", code=20, error="refused", reason="claimed")
    assert len(claim_rows()) == 1


def test_a_ticket_in_no_pool_and_an_unknown_key_are_claimable(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed("ZZ-1", board=None)
    live(fakebin, good("ZZ-1"), good("NEW-1"))
    for key in ("ZZ-1", "new-1"):
        body = claim(capsys, cfg, key, "--holder", "h")
        assert body["claim"]["board"] is None and body["ticket"]["board"] is None
    assert [r["key"] for r in claim_rows()] == ["NEW-1", "ZZ-1"]
    assert sql("SELECT count(*) FROM board_members") == [(0,)]


def test_soft_rules_that_fail_are_warnings_not_refusals(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1", estimate=None, sprints=[], blocked={"value": True, "by": []}))
    body = claim(capsys, cfg, "AB-1", "--holder", "h")
    warned = {w["rule"] for w in body["warnings"] if w["code"] == "soft_rule_overridden"}
    assert {"pointed", "sprint", "unblocked"} <= warned
    assert all(w["key"] == "AB-1" for w in body["warnings"])


def test_a_pinned_ticket_is_claimable_and_keeps_its_pin(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    add_pin("AB-1", 1)
    live(fakebin, good("AB-1"))
    claim(capsys, cfg, "AB-1", "--holder", "h")
    assert sql("SELECT key FROM pins") == [("AB-1",)]


# --- renewal -------------------------------------------------------------------------------------


def test_the_same_holder_renews_with_a_new_expiry_ttl_and_labels(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="h", labels=["a=1"], ttl=timedelta(minutes=10))
    first = claim_rows()[0]
    live(fakebin, good("AB-1"))
    body = claim(
        capsys, cfg, "AB-1", "--holder", "h", "--ttl", "5h", "--label", "b=2", "--label", "a=1"
    )
    assert body["renewed"] is True
    row = claim_rows()[0]
    assert row["claimed_at"] == first["claimed_at"] and row["ttl_s"] == 5 * 3600
    assert when(row["expires_at"]) >= datetime.now(UTC) + timedelta(hours=4, minutes=59)
    assert json.loads(row["labels_json"]) == ["a=1", "b=2"]  # an identical pair is a no-op
    assert events("claim")[-1]["renewed"] is True


def test_a_renewal_without_ttl_uses_the_stored_ttl(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="h", ttl=timedelta(minutes=30))
    live(fakebin, good("AB-1"))
    claim(capsys, cfg, "AB-1", "--holder", "h", "--renew")
    row = claim_rows()[0]
    assert row["ttl_s"] == 1800
    assert abs((when(row["expires_at"]) - datetime.now(UTC)).total_seconds() - 1800) < 5


def test_renew_needs_a_live_claim_of_this_holder(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    fails(capsys, cfg, "claim", "AB-1", "--renew", code=20, error="refused", reason="not_held")
    assert fakebin.argvs("ticketctl") == []  # no holder: nothing is held, no live read
    fails(
        capsys,
        cfg,
        "claim",
        "AB-1",
        "--holder",
        "h",
        "--renew",
        code=20,
        error="refused",
        reason="not_held",
    )
    add_claim("AB-2", holder="h", ttl=timedelta(minutes=-1))  # lapsed
    seed_ok("AB-2")
    live(fakebin, good("AB-1"), good("AB-2"))
    fails(
        capsys,
        cfg,
        "claim",
        "AB-2",
        "--holder",
        "h",
        "--renew",
        code=20,
        error="refused",
        reason="not_held",
    )
    add_claim("AB-1", holder="other")
    fails(
        capsys,
        cfg,
        "claim",
        "AB-1",
        "--holder",
        "h",
        "--renew",
        code=20,
        error="refused",
        reason="claimed",
    )
    assert [r["holder"] for r in claim_rows()] == ["other", "h"]


def test_a_different_holder_is_refused_and_nothing_changes(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="h")
    live(fakebin, good("AB-1"))
    before = claim_rows()
    fails(
        capsys,
        cfg,
        "claim",
        "AB-1",
        "--holder",
        "x",
        "--label",
        "z=1",
        code=20,
        error="refused",
        reason="claimed",
    )
    assert claim_rows() == before


def test_an_expired_claim_is_taken_over_and_logged_as_lapsed(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="old", ttl=timedelta(minutes=-5))
    live(fakebin, good("AB-1"))
    body = claim(capsys, cfg, "AB-1", "--holder", "new")
    assert body["renewed"] is False
    assert [r["holder"] for r in claim_rows()] == ["new"]
    lapsed = events("release")[-1]
    assert (lapsed["key"], lapsed["holder"], lapsed["reason"]) == ("AB-1", "old", "lapsed")
    assert lapsed["actor"] == "auto:ticket-queue" and lapsed["actor_source"] == "system"


def test_the_same_holder_on_a_lapsed_claim_makes_a_new_claim(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="h", ttl=timedelta(minutes=-5))
    live(fakebin, good("AB-1"))
    body = claim(capsys, cfg, "AB-1", "--holder", "h")
    assert body["renewed"] is False
    assert when(claim_rows()[0]["claimed_at"]) >= datetime.now(UTC) - timedelta(seconds=30)


def test_a_holders_renewal_survives_done_and_skipped_with_warnings(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="h")
    add_skip("AB-1")
    live(fakebin, good("AB-1", status={"name": "Done", "category": "done"}))
    body = claim(capsys, cfg, "AB-1", "--holder", "h")
    assert body["renewed"] is True
    assert {w["code"] for w in body["warnings"]} >= {"ticket_done", "ticket_skipped"}


def test_a_renewal_of_a_reassigned_ticket_warns(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="h")
    sql(
        "INSERT INTO accounts(site, account_id, display_name, fetched_at) "
        "VALUES ('main','me','Me',?)",
        stamp(),
    )
    live(fakebin, good("AB-1", assignee={"account_id": "other", "display_name": "O"}))
    body = claim(capsys, cfg, "AB-1", "--holder", "h")
    assert body["renewed"] is True and "reassigned" in {w["code"] for w in body["warnings"]}


def test_a_renewal_follows_a_moved_key_and_ends_moved(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("OLD-1")
    add_claim("OLD-1", holder="h")
    live(fakebin, good("NEW-1"), aliases={"OLD-1": "NEW-1"})
    body = claim(capsys, cfg, "OLD-1", "--holder", "h")
    assert body["renewed"] is True
    assert (body["claim"]["key"], body["claim"]["requested_keys"]) == ("NEW-1", ["OLD-1"])
    row = claim_rows()[0]
    assert (row["key"], row["claimed_key"]) == ("NEW-1", "NEW-1")
    assert body["claim"]["ticket_state"] == "ok"


def test_a_new_claim_on_a_moved_key_lands_on_the_canonical_key(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    live(fakebin, good("NEW-2"), aliases={"OLD-2": "NEW-2"})
    body = claim(capsys, cfg, "OLD-2", "--holder", "h")
    assert (body["claim"]["key"], body["ticket"]["key"]) == ("NEW-2", "NEW-2")
    assert body["claim"]["requested_keys"] == ["OLD-2"]
    assert [r["key"] for r in claim_rows()] == ["NEW-2"]


# --- hard refusals -------------------------------------------------------------------------------


def test_a_new_claim_refuses_done_skipped_and_gone(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")
    live(fakebin, good("AB-1", status={"name": "Done", "category": "done"}), good("AB-2"))
    fails(capsys, cfg, "claim", "AB-1", "--holder", "h", code=20, error="refused", reason="done")
    add_skip("AB-2")
    fails(capsys, cfg, "claim", "AB-2", "--holder", "h", code=20, error="refused", reason="skipped")
    assert claim_rows() == []


def test_a_key_the_live_read_does_not_find_is_gone_when_stored_else_not_found(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    live(fakebin)
    fails(capsys, cfg, "claim", "AB-1", "--holder", "h", code=20, error="refused", reason="gone")
    assert sql("SELECT gone_at IS NOT NULL FROM tickets WHERE key = 'AB-1'") == [(1,)]
    fails(capsys, cfg, "claim", "NO-1", "--holder", "h", code=10, error="not_found")
    assert claim_rows() == [] and sql("SELECT count(*) FROM tickets") == [(1,)]


def test_a_renewal_of_a_gone_ticket_is_refused(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="h")
    live(fakebin)
    before = claim_rows()
    fails(capsys, cfg, "claim", "AB-1", "--holder", "h", code=20, error="refused", reason="gone")
    assert claim_rows() == before


def test_a_hidden_ticket_is_refused_even_for_its_holder_and_never_described(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, fakebin: FakeBins
) -> None:
    secret = "TOPSECRET-TITLE"
    live(fakebin, good("SEC-1", title=secret), good("SEC-2", title=secret))
    cfg = hidden_cfg(tmp_path)
    for argv in (("SEC-1",), ("SEC-1", "--holder", "h")):
        code, out, err = run(capsys, cfg, "claim", *argv, "--json")
        body = json.loads(out)
        assert code == 20 and body["error"]["reason"] == "hidden"
        assert secret not in out + err
    seed("SEC-2", board=None)
    add_claim("SEC-2", holder="h")
    code, out, err = run(capsys, cfg, "claim", "SEC-2", "--holder", "h", "--json")
    assert code == 20 and json.loads(out)["error"]["reason"] == "hidden" and secret not in out + err
    assert [r["key"] for r in claim_rows()] == [
        "SEC-2"
    ]  # the old claim stays (a tombstone keeps it)
    assert secret not in sql("SELECT ticket_json FROM tickets WHERE key = 'SEC-2'")[0][0]


# --- ttl and labels ------------------------------------------------------------------------------


def test_ttl_default_from_config_rounding_and_the_maximum(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, fakebin: FakeBins
) -> None:
    cfg = config_file(
        tmp_path,
        "ticketctl: {default_site: main}\nclaim: {ttl: 1h, max_ttl: 2h}\n"
        "boards:\n  zeta: {source: {query: q}}\n",
    )
    live(fakebin, good("AB-1"), good("AB-2"), good("AB-3"))
    assert claim(capsys, cfg, "AB-1")["claim"]["ttl_s"] == 3600
    assert claim(capsys, cfg, "AB-2", "--ttl", "1500ms")["claim"]["ttl_s"] == 2
    assert claim(capsys, cfg, "AB-3", "--ttl", "2h")["claim"]["ttl_s"] == 7200
    fails(capsys, cfg, "claim", "AB-4", "--ttl", "121m", code=2, error="invalid_argument")
    fails(capsys, cfg, "claim", "AB-4", "--ttl", "0s", code=2, error="invalid_argument")
    assert len(fakebin.argvs("ticketctl")) == 3  # a bad ttl is refused before any live read


def test_labels_beyond_the_limits_exit_2_including_a_renewal_that_adds_them(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    many = [x for i in range(10) for x in ("--label", f"k{i}=v")]
    claim(capsys, cfg, "AB-1", "--holder", "h", *many)
    more = [x for i in range(10, 20) for x in ("--label", f"k{i}=v")]
    before = claim_rows()
    fails(
        capsys,
        cfg,
        "claim",
        "AB-1",
        "--holder",
        "h",
        *more[:14],
        code=2,
        error="invalid_argument",
        reason="too_many_labels",
    )
    assert claim_rows() == before and len(json.loads(before[0]["labels_json"])) == 10
    claim(capsys, cfg, "AB-1", "--holder", "h", *more[:12])  # 16 pairs is the limit
    fails(
        capsys,
        cfg,
        "claim",
        "AB-1",
        "--holder",
        "h",
        *more[12:14],
        code=2,
        error="invalid_argument",
        reason="too_many_labels",
    )
    assert len(json.loads(claim_rows()[0]["labels_json"])) == 16


# --- site and key resolution ---------------------------------------------------------------------


def test_a_key_on_two_sites_is_ambiguous_unless_a_site_is_named(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-1", site="other")
    fakebin.scenario(
        "ticketctl", sites=["main", "other"], default_site="main",
        tickets=[good("AB-1"), good("AB-1", site="other")],
    )  # fmt: skip
    body = fails(capsys, cfg, "claim", "AB-1", code=21, error="ambiguous_key")
    assert body["error"]["details"]["candidates"] == [
        {"site": "main", "key": "AB-1"},
        {"site": "other", "key": "AB-1"},
    ]
    assert fakebin.argvs("ticketctl") == []
    assert claim(capsys, cfg, "other:AB-1")["claim"]["site"] == "other"
    assert claim(capsys, cfg, "AB-1", "--site", "main")["claim"]["ref"] == "main:AB-1"


def test_an_ambiguous_key_never_names_a_hidden_candidate(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, fakebin: FakeBins
) -> None:
    seed("SEC-1", board=None)
    seed("SEC-1", board=None, site="other")
    cfg = hidden_cfg(tmp_path)
    live(fakebin)
    fails(capsys, cfg, "claim", "SEC-1", code=20, error="refused", reason="hidden")


def test_an_unknown_key_with_no_site_to_read_needs_one(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, fakebin: FakeBins
) -> None:
    two = config_file(
        tmp_path,
        "boards:\n  a: {site: s1, source: {query: q}}\n  b: {site: s2, source: {query: q}}\n",
    )
    fails(capsys, two, "claim", "NO-1", code=2, error="invalid_argument", reason="site_required")
    assert fakebin.argvs("ticketctl") == []


@pytest.mark.parametrize(
    "arg",
    ["ab-1\n", "AB-1\x00", "AB-１", "AB-1;x", "a:b:c-1", "../AB-1", "", "AB-" + "9" * 200, "‮AB-1"],
)
def test_odd_key_bytes_exit_2_before_any_read_or_write(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins, arg: str
) -> None:
    live(fakebin, good("AB-1"))
    code, out, _ = run(capsys, cfg, "claim", arg, "--json")
    assert code == 2 and json.loads(out)["error"]["code"] == "invalid_argument"
    assert fakebin.argvs("ticketctl") == [] and claim_rows() == []


# --- ticketctl failures --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exit_", "code_", "reason"),
    [
        (12, "rate_limited", None),
        (12, "auth_required", None),
        (12, "timeout", None),
        (12, "unavailable", "network"),
    ],
)
def test_a_ticketctl_failure_is_lower_failed_and_changes_nothing(
    capsys: pytest.CaptureFixture[str],
    cfg: Path,
    fakebin: FakeBins,
    exit_: int,
    code_: str,
    reason: str | None,
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="h")
    before = (claim_rows(), sql("SELECT ticket_json FROM tickets"))
    live(fakebin, key_errors={"AB-1": {"exit": exit_, "code": code_, "reason": reason}})
    for argv in (
        ("AB-1", "--holder", "h"),
        ("AB-1", "--holder", "x"),
        ("AB-1", "--holder", "h", "--renew"),
    ):
        body = fails(capsys, cfg, "claim", *argv, code=12, error="lower_failed")
        assert body["error"]["details"]["lower_error"]["code"] == code_
    assert (claim_rows(), sql("SELECT ticket_json FROM tickets")) == before  # expires_at kept


def test_a_hung_ticketctl_is_a_deadline_failure(
    capsys: pytest.CaptureFixture[str],
    cfg: Path,
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(liveread, "DEADLINE_S", 0.5)
    slow = {
        "match": ["get"],
        "sleep": 20,
        "stdout": {"tickets": [], "errors": []},
        "unchecked": True,
    }
    live(fakebin, responses=[slow])
    body = fails(
        capsys,
        cfg,
        "claim",
        "AB-1",
        "--holder",
        "h",
        code=12,
        error="lower_failed",
        reason="deadline",
    )
    assert body["error"]["details"]["tool"] == "ticketctl"
    assert claim_rows() == []


@pytest.mark.parametrize(
    "returned", [good("AB-2"), good("ZZ-5", site="evil")], ids=["other_key", "other_site"]
)
def test_the_live_read_must_be_the_ticket_asked_for(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins, returned: dict[str, Any]
) -> None:
    reply = {"match": ["get"], "stdout": {"tickets": [returned], "errors": []}, "unchecked": True}
    live(fakebin, responses=[reply])
    fails(capsys, cfg, "claim", "ZZ-5", "--holder", "h", code=12, error="lower_failed")
    assert claim_rows() == [] and sql("SELECT count(*) FROM tickets") == [(0,)]


# --- dry run, output, retry ----------------------------------------------------------------------


def test_dry_run_reads_live_evaluates_and_writes_nothing(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1", title="fresh"), good("NEW-1"))
    before = dump()
    body = ok(capsys, cfg, "claim", "AB-1", "--holder", "h", "--dry-run", schema="claim")
    assert body["dry_run"] is True and body["renewed"] is False
    assert body["claim"]["holder"] == "h" and body["ticket"]["title"] == "fresh"
    body = ok(capsys, cfg, "claim", "NEW-1", "--dry-run", schema="claim")
    assert body["dry_run"] is True
    assert dump() == before
    add_claim("AB-1", holder="h")
    snapshot = dump()
    body = ok(capsys, cfg, "claim", "AB-1", "--holder", "h", "--dry-run", schema="claim")
    assert body["renewed"] is True and dump() == snapshot
    fails(
        capsys,
        cfg,
        "claim",
        "AB-1",
        "--holder",
        "x",
        "--dry-run",
        code=20,
        error="refused",
        reason="claimed",
    )


def test_text_output_is_one_sanitized_line(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    live(fakebin, good("AB-1", title="\x1b[31mred\x1b]0;x\x07 ‮drow"))
    code, out, _ = run(capsys, cfg, "claim", "AB-1", "--holder", "hé")
    assert code == 2  # the holder grammar is ASCII
    code, out, _ = run(capsys, cfg, "claim", "AB-1", "--holder", "h")
    assert code == 0 and out.count("\n") == 1 and out.startswith("claimed AB-1")
    assert "\x1b" not in out and "\x07" not in out and "‮" not in out
    code, out, _ = run(capsys, cfg, "claim", "AB-1", "--holder", "h")
    assert out.startswith("renewed AB-1")


def _busy_on(monkeypatch: pytest.MonkeyPatch, fails_on: Any) -> dict[str, int]:
    """``Store.write`` raises ``contended`` on the numbered calls ``fails_on`` accepts."""
    real = store.Store.write
    calls = {"n": 0}

    def busy(self: store.Store) -> Any:
        calls["n"] += 1
        if fails_on(calls["n"]):
            raise TqError("unavailable", "busy", reason="contended")
        return real(self)

    monkeypatch.setattr(store.Store, "write", busy)
    return calls


def test_busy_is_retried_once_reading_again(
    capsys: pytest.CaptureFixture[str],
    cfg: Path,
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    _busy_on(monkeypatch, lambda n: n == 2)  # call 1 is the housekeeping sweep, 2 the transaction
    body = claim(capsys, cfg, "AB-1", "--holder", "h")
    assert body["renewed"] is False and len(claim_rows()) == 1
    assert len(fakebin.argvs("ticketctl")) == 2  # steps 2 to 4 ran twice


def test_busy_twice_exits_12_contended(
    capsys: pytest.CaptureFixture[str],
    cfg: Path,
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    _busy_on(monkeypatch, lambda n: n % 2 == 0)
    fails(
        capsys,
        cfg,
        "claim",
        "AB-1",
        "--holder",
        "h",
        code=12,
        error="unavailable",
        reason="contended",
    )
    assert len(fakebin.argvs("ticketctl")) == 2 and claim_rows() == []


def test_an_interrupt_inside_the_transaction_leaves_no_partial_row(
    capsys: pytest.CaptureFixture[str],
    cfg: Path,
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1", title="changed"))

    def interrupted(self: Any, log: Any, fields: dict[str, Any]) -> Any:
        if fields["event"] == "claim":
            raise KeyboardInterrupt
        return real(self, log, fields)

    real = store.Tx.append_log
    monkeypatch.setattr(store.Tx, "append_log", interrupted)
    before = sql("SELECT ticket_json FROM tickets")
    code, _, _ = run(capsys, cfg, "claim", "AB-1", "--holder", "h")
    assert code == 130
    assert claim_rows() == [] and sql("SELECT ticket_json FROM tickets") == before
    assert events("claim") == []


def test_a_claim_waits_for_a_concurrent_writer_instead_of_failing(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    import threading
    import time

    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    held = threading.Event()

    def writer() -> None:
        with store.Store.open() as s, s.write():
            held.set()
            time.sleep(1.5)

    t = threading.Thread(target=writer)
    t.start()
    assert held.wait(10)
    started = time.monotonic()
    try:
        body = claim(capsys, cfg, "AB-1", "--holder", "h")
    finally:
        t.join()
    assert time.monotonic() - started >= 1.0 and body["renewed"] is False


def test_a_second_claim_after_the_first_sees_the_arbiter_row(
    capsys: pytest.CaptureFixture[str],
    cfg: Path,
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row, not the earlier read, decides: a claim made between read and transaction wins."""
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    real = liveread.get_ticket

    def slip_in(cfg_: Any, site: str, key: str) -> dict[str, Any]:
        got = real(cfg_, site, key)
        add_claim("AB-1", holder="winner")  # lands after the live read, before the transaction
        return got

    monkeypatch.setattr(liveread, "get_ticket", slip_in)
    fails(
        capsys,
        cfg,
        "claim",
        "AB-1",
        "--holder",
        "loser",
        code=20,
        error="refused",
        reason="claimed",
    )
    assert [r["holder"] for r in claim_rows()] == ["winner"]


def test_goldens(
    capsys: pytest.CaptureFixture[str],
    cfg: Path,
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cmd_claim, "_now", lambda: NOW)
    seed_ok("AB-1", title="Fix the login")
    live(fakebin, good("AB-1", title="Fix the login", estimate=None))
    code, out, _ = run(
        capsys, cfg, "claim", "AB-1", "--holder", "agent-1", "--label", "run=7", "--json"
    )
    assert code == 0
    assert_golden("claim.json", out)
    code, out, _ = run(capsys, cfg, "claim", "AB-1", "--holder", "agent-1")
    assert code == 0
    assert_golden("claim-renewed.txt", out)
    code, out, _ = run(capsys, cfg, "claim", "AB-1", "--holder", "other", "--json")
    assert code == 20
    assert_golden("claim-refused.json", out)
