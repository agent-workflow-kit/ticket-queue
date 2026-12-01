"""release, consecutive failures and the auto skip (issue #26)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ticket_queue import cmd_release, identity
from ticket_queue.store import Store, Tx

from .cmdhelpers import run, run_json
from .golden import assert_golden
from .releasehelpers import (
    FIVE_MAX,
    FROZEN,
    LOW_MAX,
    claim_keys,
    config_file,
    dump,
    events,
    fails,
    failures,
    hold,
    log_records,
    ok,
    seed,
    set_failures,
    skip_rows,
    sql,
)


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    return config_file(tmp_path)


def release(capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str) -> dict:
    return ok(capsys, cfg, "release", *argv, schema="release")


def as_human(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(identity, "can_open_tty", lambda: True)
    monkeypatch.setattr(identity, "stderr_is_tty", lambda: True)


# --- a plain release -----------------------------------------------------------------------------


def test_the_holder_releases_its_claim_and_it_is_logged(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    hold("AB-1", "h", labels=["a=b"])
    set_failures(2)
    body = release(capsys, cfg, "AB-1", "--holder", "h")
    assert (body["released"], body["unchanged"], body["failed"], body["forced"]) == (
        True,
        False,
        False,
        False,
    )
    assert (body["key"], body["site"], body["auto_skip"]) == ("AB-1", "main", None)
    assert body["consecutive_failures"] == 0 and body["warnings"] == []
    assert claim_keys() == []
    assert failures() == 0  # a normal release resets the count
    (rec,) = events("release")
    assert rec["reason"] == "released" and rec["holder"] == "h" and rec["labels"] == ["a=b"]
    assert rec["failed"] is False and rec["forced"] is False and rec["board"] == "zeta"
    assert rec["consecutive_failures"] == 0 and rec["actor_source"] == "default"
    assert events("auto_skip") == []


def test_a_holderless_claim_is_released_without_a_holder(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    hold("AB-1", None)
    assert release(capsys, cfg, "AB-1")["released"] is True
    assert claim_keys() == []
    assert events("release")[0].get("holder") is None


@pytest.mark.parametrize(
    ("claim_holder", "argv"),
    [
        ("h", ["--holder", "other"]),
        ("h", []),
        (None, ["--holder", "h"]),  # a holder never matches a holderless claim
        ("h", ["--holder", "H"]),  # holders compare exactly
    ],
)
def test_a_non_holder_is_refused_and_nothing_changes(
    capsys: pytest.CaptureFixture[str],
    cfg: Path,
    claim_holder: str | None,
    argv: list[str],
) -> None:
    seed("AB-1")
    hold("AB-1", claim_holder)
    set_failures(1)
    before = dump()
    fails(
        capsys, cfg, "release", "AB-1", "--failed", *argv, code=20, error="refused",
        reason="holder_mismatch",
    )  # fmt: skip
    assert dump() == before  # no claim change, no count, no skip
    assert events("release") == []


def test_releasing_an_unclaimed_ticket_is_unchanged_and_counts_nothing(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    set_failures(2)
    before = dump()
    body = release(capsys, cfg, "AB-1", "--failed", "--holder", "h")
    assert (body["released"], body["unchanged"], body["failed"]) == (False, True, False)
    assert body["site"] is None and body["consecutive_failures"] == 2  # the stored count, unchanged
    assert dump() == before and events("release") == []


def test_an_unclaimed_auto_skipped_ticket_reports_its_stored_count(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    set_failures(2)
    hold("AB-1")
    release(capsys, cfg, "AB-1", "--failed", "--holder", "h")  # the third failure: auto skip
    assert failures() == 3 and len(skip_rows()) == 1
    before = dump()
    for arg in ("AB-1", "main:AB-1"):
        body = release(capsys, cfg, arg, "--holder", "h")
        assert body["unchanged"] is True and body["consecutive_failures"] == 3
    assert dump() == before


def test_an_unclaimed_ticket_on_two_sites_reports_no_count(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1", site="main")
    seed("AB-1", site="main2")
    set_failures(2, site="main")
    body = release(capsys, cfg, "AB-1")
    assert body["unchanged"] is True and body["consecutive_failures"] == 0
    assert release(capsys, cfg, "main:AB-1")["consecutive_failures"] == 2


def test_an_unclaimed_hidden_ticket_is_echoed_as_given_with_no_oracle(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-9")
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'OLD-9', 'AB-9')")
    set_failures(2, key="AB-9")
    sql("UPDATE tickets SET hidden_at = '2026-01-01T00:00:00Z' WHERE key = 'AB-9'")
    for arg, site in (("main:OLD-9", "main"), ("OLD-9", None), ("AB-9", None)):
        body = release(capsys, cfg, arg)
        want = arg.split(":")[-1]
        assert (body["key"], body["site"]) == (want, site)
        assert body["requested_keys"] == [] and body["consecutive_failures"] == 0
        assert body["unchanged"] is True
    assert release(capsys, cfg, "main:ZZ-9")["key"] == "ZZ-9"  # a missing key looks the same


def test_releasing_an_unknown_key_is_unchanged_with_a_null_site(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    body = release(capsys, cfg, "ZZ-9")
    assert (body["unchanged"], body["site"], body["requested_keys"]) == (True, None, [])


def test_a_lapsed_claim_is_ended_as_a_lapse_and_counts_nothing(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    hold("AB-1", "h", lapsed=True)
    set_failures(2)
    body = release(capsys, cfg, "AB-1", "--failed", "--holder", "other")  # no holder check
    assert body["unchanged"] is True and body["released"] is False and body["site"] == "main"
    assert claim_keys() == [] and failures() == 2
    (rec,) = events("release")
    assert rec["reason"] == "lapsed" and rec["actor"] == "auto:ticket-queue"
    assert rec["actor_source"] == "system" and rec["failed"] is False
    assert skip_rows() == []


def test_a_lapsed_claim_on_a_hidden_ticket_is_ended_but_leaks_nothing(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-9")
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'OLD-9', 'AB-9')")
    set_failures(2, key="AB-9")
    hold("AB-9", "h", lapsed=True)
    sql("UPDATE tickets SET hidden_at = '2026-01-01T00:00:00Z' WHERE key = 'AB-9'")
    body = release(capsys, cfg, "main:OLD-9", "--holder", "other")
    assert (body["key"], body["site"]) == ("OLD-9", "main")
    assert body["requested_keys"] == [] and body["consecutive_failures"] == 0
    assert body["unchanged"] is True and body["released"] is False
    assert claim_keys() == []
    (rec,) = events("release")
    assert rec["reason"] == "lapsed"


def test_a_second_release_is_unchanged(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    seed("AB-1")
    hold("AB-1")
    assert release(capsys, cfg, "AB-1", "--holder", "h")["unchanged"] is False
    assert release(capsys, cfg, "AB-1", "--holder", "h")["unchanged"] is True
    assert len(events("release")) == 1


def test_a_claim_on_a_hidden_ticket_can_be_released_and_nothing_is_described(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1", title="secret title")
    sql("UPDATE tickets SET hidden_at = '2026-01-01T00:00:00Z' WHERE key = 'AB-1'")
    hold("AB-1")
    code, out, _ = run(capsys, cfg, "release", "AB-1", "--holder", "h")
    assert code == 0 and "secret" not in out and out == "released AB-1\n"
    assert claim_keys() == []


# --- failures and the auto skip ------------------------------------------------------------------


def test_a_failed_release_counts_once_and_records_the_time(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    hold("AB-1")
    body = release(capsys, cfg, "AB-1", "--failed", "--holder", "h")
    assert (body["failed"], body["consecutive_failures"], body["auto_skip"]) == (True, 1, None)
    row = sql("SELECT consecutive_failures, last_failure_at FROM ticket_state")[0]
    assert row[0] == 1 and row[1] is not None
    assert (
        events("release")[0]["failed"] is True and events("release")[0]["consecutive_failures"] == 1
    )
    assert skip_rows() == []


def test_the_third_failure_creates_the_auto_skip_in_order(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    for n in (1, 2, 3):
        hold("AB-1")
        body = release(capsys, cfg, "AB-1", "--failed", "--holder", "h")
        assert body["consecutive_failures"] == n
        assert (body["auto_skip"] is None) == (n < 3)
    skip = body["auto_skip"]
    assert (skip["source"], skip["until"], skip["key"]) == ("auto", None, "AB-1")
    assert skip["reason"] and "3" in skip["reason"]
    assert failures() == 3  # the auto skip leaves the count alone
    release_rec, auto_rec = events("release")[-1], events("auto_skip")[0]
    assert release_rec["seq"] < auto_rec["seq"] and auto_rec["failures"] == 3
    assert len(events("auto_skip")) == 1


def test_an_auto_skip_replaces_a_human_skip(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    seed("AB-1")
    ok(capsys, cfg, "skip", "AB-1", "--for", "1h", schema="skip")
    set_failures(2)
    hold("AB-1")
    release(capsys, cfg, "AB-1", "--failed", "--holder", "h")
    ((_, _, source, _, until, _, _),) = skip_rows()
    assert source == "auto" and until is None


def test_a_lowered_limit_applies_at_the_next_failure(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    seed("AB-1")
    high = config_file(tmp_path, FIVE_MAX)
    hold("AB-1")
    set_failures(1)
    assert release(capsys, high, "AB-1", "--failed", "--holder", "h")["auto_skip"] is None
    low = config_file(tmp_path, LOW_MAX)
    hold("AB-1")
    body = release(capsys, low, "AB-1", "--failed", "--holder", "h")
    assert body["consecutive_failures"] == 3 and body["auto_skip"] is not None


def test_max_failures_one_skips_at_the_first_failure(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    seed("AB-1")
    hold("AB-1")
    low = config_file(tmp_path, LOW_MAX)
    assert release(capsys, low, "AB-1", "--failed", "--holder", "h")["auto_skip"] is not None


def test_a_success_resets_the_count_and_unskip_clears_an_auto_skip_count(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    set_failures(2)
    hold("AB-1")
    release(capsys, cfg, "AB-1", "--holder", "h")
    assert failures() == 0
    set_failures(2)
    hold("AB-1")
    release(capsys, cfg, "AB-1", "--failed", "--holder", "h")  # the third: auto skip
    assert failures() == 3 and len(skip_rows()) == 1
    ok(capsys, cfg, "skip", "AB-1", schema="skip")  # a human skip leaves the count
    assert failures() == 3
    ok(capsys, cfg, "unskip", "AB-1", schema="unskip")
    assert failures() == 0 and skip_rows() == []


def test_a_lapsed_release_leaves_the_count(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    seed("AB-1")
    set_failures(2)
    hold("AB-1", lapsed=True)
    release(capsys, cfg, "AB-1", "--holder", "h")
    assert failures() == 2


def test_a_normal_release_keeps_last_failure_at_and_creates_no_state_row(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    seed("AB-2")
    sql(
        "INSERT INTO ticket_state(site, key, consecutive_failures, last_failure_at) "
        "VALUES ('main', 'AB-1', 2, '2026-01-02T03:04:05Z')"
    )
    hold("AB-1")
    hold("AB-2")
    release(capsys, cfg, "AB-1", "--holder", "h")
    release(capsys, cfg, "AB-2", "--holder", "h")
    assert sql("SELECT key, consecutive_failures, last_failure_at FROM ticket_state") == [
        ("AB-1", 0, "2026-01-02T03:04:05Z")
    ]


@pytest.mark.parametrize("tty", [True, False])
def test_the_release_record_carries_tty_and_the_auto_skip_record_does_not(
    capsys: pytest.CaptureFixture[str], cfg: Path, monkeypatch: pytest.MonkeyPatch, tty: bool
) -> None:
    monkeypatch.setattr(identity, "stdin_is_tty", lambda: tty)
    seed("AB-1")
    set_failures(2)
    hold("AB-1")
    release(capsys, cfg, "AB-1", "--failed", "--holder", "h")
    assert events("release")[0]["tty"] is tty
    assert "tty" not in events("auto_skip")[0]


def test_every_database_write_precedes_the_log_appends(
    capsys: pytest.CaptureFixture[str], cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The log records are the last step before the commit (an interrupt leaves no orphan)."""
    seed("AB-1")
    set_failures(2)
    hold("AB-1")
    seen: list[tuple[str, int, int, int]] = []
    real = Tx.append_log

    def spy(self: Tx, log: object, fields: dict) -> dict:
        conn = self.conn
        seen.append(
            (
                fields["event"],
                conn.execute("SELECT count(*) FROM claims").fetchone()[0],
                conn.execute("SELECT consecutive_failures FROM ticket_state").fetchone()[0],
                conn.execute("SELECT count(*) FROM skips").fetchone()[0],
            )
        )
        return real(self, log, fields)  # type: ignore[arg-type]

    monkeypatch.setattr(Tx, "append_log", spy)
    release(capsys, cfg, "AB-1", "--failed", "--holder", "h")
    assert seen == [("release", 0, 3, 1), ("auto_skip", 0, 3, 1)]


# --- --force -------------------------------------------------------------------------------------


def test_force_by_a_human_overrides_the_holder(
    capsys: pytest.CaptureFixture[str], cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_human(monkeypatch)
    seed("AB-1")
    hold("AB-1", "h")
    body = release(capsys, cfg, "AB-1", "--force", "--actor", "human:me")
    assert (body["released"], body["forced"]) == (True, True)
    (rec,) = events("release")
    assert rec["reason"] == "forced" and rec["forced"] is True and rec["actor"] == "human:me"
    assert rec["actor_source"] == "flag" and rec["holder"] == "h"


def test_force_with_the_right_holder_is_not_a_forced_release(
    capsys: pytest.CaptureFixture[str], cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_human(monkeypatch)
    seed("AB-1")
    hold("AB-1", "h")
    body = release(capsys, cfg, "AB-1", "--force", "--holder", "h", "--actor", "human:me")
    assert body["forced"] is False and events("release")[0]["reason"] == "released"


def test_a_forced_failed_release_counts(
    capsys: pytest.CaptureFixture[str], cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    as_human(monkeypatch)
    seed("AB-1")
    hold("AB-1", "h")
    body = release(capsys, cfg, "AB-1", "--force", "--failed", "--actor", "human:me")
    assert body["consecutive_failures"] == 1 and body["forced"] is True


@pytest.mark.parametrize("actor", ["auto:ci", "auto:unknown"])
def test_force_needs_a_human_actor(
    capsys: pytest.CaptureFixture[str], cfg: Path, monkeypatch: pytest.MonkeyPatch, actor: str
) -> None:
    as_human(monkeypatch)
    seed("AB-1")
    hold("AB-1", "h")
    fails(
        capsys, cfg, "release", "AB-1", "--force", "--actor", actor,
        code=2, error="invalid_argument", reason="human_only",
    )  # fmt: skip
    assert claim_keys() == [("main", "AB-1")]


def test_force_needs_a_terminal(
    capsys: pytest.CaptureFixture[str], cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(identity, "can_open_tty", lambda: False)
    seed("AB-1")
    hold("AB-1", "h")
    fails(
        capsys, cfg, "release", "AB-1", "--force", "--actor", "human:me",
        code=2, error="invalid_argument", reason="human_only",
    )  # fmt: skip
    assert claim_keys() == [("main", "AB-1")]


# --- keys, sites, dry run ------------------------------------------------------------------------


def test_an_alias_resolves_to_the_canonical_key(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1")
    sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'OLD-1', 'AB-1')")
    hold("AB-1")
    body = release(capsys, cfg, "old-1", "--holder", "h")
    assert body["key"] == "AB-1" and body["requested_keys"] == ["OLD-1"]
    assert events("release")[0]["requested_keys"] == ["OLD-1"]


def test_a_key_claimed_on_two_sites_is_ambiguous_until_named(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1", site="main")
    seed("AB-1", site="main2")
    hold("AB-1", site="main")
    hold("AB-1", site="main2")
    body = fails(capsys, cfg, "release", "AB-1", "--holder", "h", code=21, error="ambiguous_key")
    assert {c["site"] for c in body["error"]["details"]["candidates"]} == {"main", "main2"}
    assert release(capsys, cfg, "main2:AB-1", "--holder", "h")["site"] == "main2"
    assert release(capsys, cfg, "AB-1", "--site", "main", "--holder", "h")["site"] == "main"
    assert claim_keys() == []


def test_ambiguity_needs_two_visible_candidates(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1", site="main")
    seed("AB-1", site="main2")
    seed("AB-1", site="main3")
    sql("UPDATE tickets SET hidden_at = '2026-01-01T00:00:00Z' WHERE site = 'main3'")
    for site in ("main", "main2", "main3"):
        hold("AB-1", site=site)
    # two visible: ambiguous, and the hidden candidate is never named
    body = fails(capsys, cfg, "release", "AB-1", "--holder", "h", code=21, error="ambiguous_key")
    assert [c["site"] for c in body["error"]["details"]["candidates"]] == ["main", "main2"]
    assert release(capsys, cfg, "main2:AB-1", "--holder", "h")["site"] == "main2"
    # one visible: it is released, the hidden claim is untouched and unnamed
    body = release(capsys, cfg, "AB-1", "--holder", "h")
    assert (body["released"], body["site"]) == (True, "main")
    assert claim_keys() == [("main3", "AB-1")]


def test_two_hidden_candidates_look_like_no_claim(
    capsys: pytest.CaptureFixture[str], cfg: Path
) -> None:
    seed("AB-1", site="main")
    seed("AB-1", site="main2")
    sql("UPDATE tickets SET hidden_at = '2026-01-01T00:00:00Z'")
    hold("AB-1", site="main")
    hold("AB-1", site="main2")
    before = dump()
    body = release(capsys, cfg, "AB-1", "--holder", "h")
    assert (body["unchanged"], body["site"]) == (True, None)
    assert dump() == before


@pytest.mark.parametrize(
    "arg", ["", "a b", "AB-1\x00", "AB-1\n", "../x", "-x", "a" * 400, "AB-1‮", "AB-1; drop"]
)
def test_odd_keys_are_usage_errors(capsys: pytest.CaptureFixture[str], cfg: Path, arg: str) -> None:
    code, body = run_json(capsys, cfg, "release", arg)
    assert code == 2 and body["error"]["code"] == "invalid_argument"


def test_dry_run_reports_and_writes_nothing(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    seed("AB-1")
    hold("AB-1")
    set_failures(2)
    before, log_before = dump(), log_records()
    body = release(capsys, cfg, "AB-1", "--failed", "--holder", "h", "--dry-run")
    assert body["dry_run"] is True and body["released"] is True
    assert body["consecutive_failures"] == 3 and body["auto_skip"]["source"] == "auto"
    assert dump() == before and log_records() == log_before


def test_the_write_lock_held_elsewhere_is_contended(
    capsys: pytest.CaptureFixture[str], cfg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed("AB-1")
    hold("AB-1")
    holder = Store.open()
    try:
        with holder.write():
            monkeypatch.setattr("ticket_queue.store.DEFAULT_BUSY_TIMEOUT_MS", 150)
            monkeypatch.setattr(cmd_release, "BUSY_TIMEOUT_MS", 150)
            fails(
                capsys, cfg, "release", "AB-1", "--holder", "h",
                code=12, error="unavailable", reason="contended",
            )  # fmt: skip
    finally:
        holder.close()
    assert claim_keys() == [("main", "AB-1")]


# --- output --------------------------------------------------------------------------------------


@pytest.fixture
def frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cmd_release, "_now", lambda: FROZEN)


def test_golden_outputs(
    capsys: pytest.CaptureFixture[str], cfg: Path, frozen: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed("AB-1")
    hold("AB-1", now=FROZEN)
    _, out, _ = run(capsys, cfg, "release", "AB-1", "--holder", "h", "--json")
    assert_golden("release.json", out)
    _, out, _ = run(capsys, cfg, "release", "AB-1", "--holder", "h", "--json")
    assert_golden("release-unchanged.json", out)
    _, out, _ = run(capsys, cfg, "release", "AB-1", "--holder", "h")
    assert_golden("release-unchanged.txt", out)
    set_failures(2)
    hold("AB-1", now=FROZEN)
    _, out, _ = run(capsys, cfg, "release", "AB-1", "--failed", "--holder", "h", "--json")
    assert_golden("release-auto-skip.json", out)
    set_failures(0)
    hold("AB-1", now=FROZEN)
    _, out, _ = run(capsys, cfg, "release", "AB-1", "--failed", "--holder", "h")
    assert_golden("release-failed.txt", out)
    hold("AB-1", now=FROZEN)
    _, out, _ = run(capsys, cfg, "release", "AB-1", "--holder", "h", "--dry-run")
    assert_golden("release-dry-run.txt", out)
    set_failures(2)
    _, out, _ = run(capsys, cfg, "release", "AB-1", "--holder", "h", "--failed", "--dry-run")
    assert_golden("release-dry-run-auto-skip.txt", out)
