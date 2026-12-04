"""``claim KEY KEY... --renew``: batch renewal, one transaction per key (issue #47)."""

from __future__ import annotations

import json
import os
import signal
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.golden import assert_golden
from ticket_queue import cmd_claim
from ticket_queue.exitcodes import TqError

from .claimhelpers import FakeBins, claim_rows, config_file, good, live, sql, when
from .cmdhelpers import run, run_json, write_config
from .helpers import validate_against
from .manualhelpers import events
from .outboxhelpers import payloads, rows
from .readhelpers import add_claim, seed_ok

NOW = datetime(2036, 12, 1, 9, 0, 0, tzinfo=UTC)


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    return config_file(tmp_path)


def hidden_cfg(tmp_path: Path) -> Path:
    return config_file(
        tmp_path,
        "ticketctl: {default_site: main}\nhidden: {projects: [SEC]}\n"
        "boards:\n  zeta: {source: {query: q}}\n",
    )


def batch(
    capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str, code: int = 0
) -> dict[str, Any]:
    got, body = run_json(capsys, cfg, "claim", *argv)
    assert got == code, body
    validate_against("cli/claim-batch.json", body)
    return body


def renew(*keys: str) -> tuple[str, ...]:
    return (*keys, "--holder", "h", "--renew")


def outcomes(body: dict[str, Any]) -> list[tuple[str, str]]:
    return [
        (r["key"], "ok" if r["ok"] else f"{r['error']['code']}/{r['error']['reason']}")
        for r in body["results"]
    ]


def hold(*keys: str, holder: str = "h", ttl: timedelta = timedelta(minutes=10)) -> None:
    for key in keys:
        seed_ok(key)
        add_claim(key, holder=holder, ttl=ttl)


# --- all succeed -----------------------------------------------------------------------------


def test_every_key_renews_in_input_order_with_the_single_result_shape(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    hold("AB-3", "AB-1", "AB-2")
    live(fakebin, good("AB-1"), good("AB-2"), good("AB-3"))
    before = datetime.now(UTC).replace(microsecond=0)
    body = batch(capsys, cfg, *renew("AB-3", "AB-1", "AB-2"), "--ttl", "5h")
    assert outcomes(body) == [("AB-3", "ok"), ("AB-1", "ok"), ("AB-2", "ok")]
    assert (body["succeeded"], body["failed"], body["complete"], body["errors"]) == (3, 0, True, [])
    assert [r["result"]["claim"]["key"] for r in body["results"]] == ["AB-3", "AB-1", "AB-2"]
    assert all(r["result"]["renewed"] is True for r in body["results"])
    rows_ = claim_rows()
    assert [r["ttl_s"] for r in rows_] == [5 * 3600] * 3  # --ttl applies to every key
    assert all(when(r["expires_at"]) >= before + timedelta(hours=5) for r in rows_)
    assert len(events("claim")) == 3  # one log record per renewed key


def test_the_text_form_has_one_line_per_key(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    hold("AB-1")
    live(fakebin, good("AB-1", title="Fix the login"))
    code, out, _ = run(capsys, cfg, "claim", *renew("AB-1", "AB-9"))
    assert code == 12
    lines = out.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("renewed AB-1 Fix the login until ")
    assert lines[1].startswith("failed AB-9: not_found")


# --- mixed batches ---------------------------------------------------------------------------


def test_a_mixed_batch_exits_12_keeps_order_and_each_key_is_independent(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    hold("AB-1", "AB-4")
    hold("AB-2", holder="other")  # live claim of another holder
    hold("AB-3", ttl=timedelta(minutes=-1))  # lapsed
    seed_ok("AB-5")  # stored, never claimed
    live(fakebin, good("AB-1"), good("AB-2"), good("AB-3"), good("AB-4"), good("AB-5"))
    body = batch(capsys, cfg, *renew("AB-1", "AB-2", "AB-3", "AB-9", "AB-4", "AB-5"), code=12)
    assert outcomes(body) == [
        ("AB-1", "ok"),
        ("AB-2", "refused/claimed"),
        ("AB-3", "refused/not_held"),
        ("AB-9", "not_found/None"),
        ("AB-4", "ok"),  # a failure before it did not stop it
        ("AB-5", "refused/not_held"),
    ]
    assert (body["succeeded"], body["failed"], body["complete"]) == (2, 4, True)
    (err,) = body["errors"]
    assert err["code"] == "partial_results"
    assert err["details"]["failed"] == ["AB-2", "AB-3", "AB-9", "AB-5"]
    # AB-1 was renewed before the failures and stays renewed; AB-2 is untouched
    by_key = {r["key"]: r for r in claim_rows()}
    assert by_key["AB-1"]["ttl_s"] == 600 and by_key["AB-2"]["holder"] == "other"
    assert when(by_key["AB-1"]["expires_at"]) > datetime.now(UTC) + timedelta(minutes=9)
    assert "AB-3" not in by_key  # the sweep ended the lapsed claim, as the single form does
    renewed = [e["key"] for e in events("claim")]
    assert renewed == ["AB-1", "AB-4"]


def test_all_failed_still_exits_12_with_the_batch_object(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    seed_ok("AB-2")
    live(fakebin, good("AB-1"), good("AB-2"))
    body = batch(capsys, cfg, *renew("AB-1", "AB-2"), code=12)
    assert (body["succeeded"], body["failed"]) == (0, 2)
    assert outcomes(body) == [("AB-1", "refused/not_held"), ("AB-2", "refused/not_held")]


def test_without_a_holder_every_key_is_not_held_and_nothing_is_read(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    body = batch(capsys, cfg, "AB-1", "AB-2", "--renew", code=12)
    assert outcomes(body) == [("AB-1", "refused/not_held"), ("AB-2", "refused/not_held")]
    assert fakebin.argvs("ticketctl") == []


def test_a_key_held_by_another_holder_is_claimed_not_renewed(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    hold("AB-1", holder="other")
    live(fakebin, good("AB-1"))
    first = claim_rows()
    body = batch(capsys, cfg, *renew("AB-1", "AB-2"), code=12)
    assert outcomes(body)[0] == ("AB-1", "refused/claimed")
    assert claim_rows() == first


def test_an_unreadable_label_list_fails_only_that_key(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    hold("AB-1", "AB-2")
    sql("UPDATE claims SET labels_json = 'not json' WHERE key = 'AB-1'")
    live(fakebin, good("AB-1"), good("AB-2"))
    body = batch(capsys, cfg, *renew("AB-1", "AB-2"), "--label", "b=2", code=12)
    assert outcomes(body) == [("AB-1", "unavailable/None"), ("AB-2", "ok")]
    assert sql("SELECT labels_json FROM claims WHERE key = 'AB-1'") == [("not json",)]


def test_a_gone_ticket_is_refused_gone_and_the_rest_renew(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    hold("AB-1", "AB-2")
    live(fakebin, good("AB-2"))  # the ticket system no longer has AB-1
    body = batch(capsys, cfg, *renew("AB-1", "AB-2"), code=12)
    assert outcomes(body) == [("AB-1", "refused/gone"), ("AB-2", "ok")]


# --- duplicates, limits, usage ---------------------------------------------------------------


def test_duplicates_are_processed_once_in_first_occurrence_order(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    hold("AB-1", "AB-2")
    live(fakebin, good("AB-1"), good("AB-2"))
    body = batch(capsys, cfg, *renew("AB-2", "ab-1", "AB-2", "AB-1"))
    assert outcomes(body) == [("AB-2", "ok"), ("AB-1", "ok")]
    assert len(events("claim")) == 2


def test_two_arguments_naming_one_key_keep_the_batch_shape(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    hold("AB-1")
    live(fakebin, good("AB-1"))
    body = batch(capsys, cfg, *renew("AB-1", "AB-1"))
    assert outcomes(body) == [("AB-1", "ok")]


def test_a_single_key_prints_the_single_shape(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    hold("AB-1")
    live(fakebin, good("AB-1"))
    code, body = run_json(capsys, cfg, "claim", *renew("AB-1"))
    assert code == 0 and "results" not in body
    validate_against("cli/claim.json", body)


def test_more_than_100_distinct_keys_is_a_usage_error_and_nothing_runs(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    hold("AB-1")
    live(fakebin, good("AB-1"))
    keys = [f"AB-{i}" for i in range(1, 102)]
    code, body = run_json(capsys, cfg, "claim", *renew(*keys))
    assert code == 2 and body["error"]["code"] == "invalid_argument"
    assert "100" in body["error"]["message"]
    assert fakebin.argvs("ticketctl") == [] and events("claim") == []


def test_exactly_100_distinct_keys_are_accepted_and_duplicates_do_not_count(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    live(fakebin)
    keys = [f"AB-{i}" for i in range(1, 101)]
    body = batch(capsys, cfg, *renew(*keys, *keys[:5]), code=12)
    assert len(body["results"]) == 100


def test_several_keys_need_renew(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    live(fakebin, good("AB-1"), good("AB-2"))
    code, body = run_json(capsys, cfg, "claim", "AB-1", "AB-2", "--holder", "h")
    assert code == 2 and body["error"]["code"] == "invalid_argument"
    assert "--renew" in body["error"]["message"]
    assert fakebin.argvs("ticketctl") == []


def test_no_key_is_a_usage_error(capsys: pytest.CaptureFixture[str], cfg: Path) -> None:
    code, body = run_json(capsys, cfg, "claim", "--holder", "h", "--renew")
    assert code == 2 and body["error"]["code"] == "invalid_argument"


def test_a_bad_key_in_the_list_exits_2_before_anything_runs(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    hold("AB-1")
    live(fakebin, good("AB-1"))
    code, body = run_json(capsys, cfg, "claim", *renew("AB-1", "not a key"))
    assert code == 2 and body["error"]["code"] == "invalid_argument"
    assert fakebin.argvs("ticketctl") == [] and events("claim") == []


def test_a_bad_ttl_exits_2_before_any_key(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    hold("AB-1")
    live(fakebin, good("AB-1"))
    code, _ = run_json(capsys, cfg, "claim", *renew("AB-1", "AB-2"), "--ttl", "0s")
    assert code == 2 and fakebin.argvs("ticketctl") == []


def test_a_ttl_above_the_maximum_exits_2_before_any_read(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, fakebin: FakeBins
) -> None:
    cfg = write_config(tmp_path, "ticketctl: {default_site: main}\nclaim: {ttl: 1h, max_ttl: 2h}\n")
    hold("AB-1")
    live(fakebin, good("AB-1"))
    code, body = run_json(capsys, cfg, "claim", *renew("AB-1", "AB-2"), "--ttl", "3h")
    assert code == 2 and body["error"]["code"] == "invalid_argument"
    assert fakebin.argvs("ticketctl") == [] and events("claim") == []


# --- late failures and signals keep the committed results -------------------------------------


def fail_second_output(
    monkeypatch: pytest.MonkeyPatch, failure: BaseException, *, before: bool = False
) -> None:
    """Make the output step of the second key (the first to run ``_output`` twice) raise."""
    real = cmd_claim._output
    calls: list[str] = []

    def patched(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append("x")
        if len(calls) == 2:
            if before:
                os.kill(os.getpid(), signal.SIGTERM)  # our own pid
            raise failure
        return real(*args, **kwargs)

    monkeypatch.setattr(cmd_claim, "_output", patched)


def assert_only_first_renewed(first: list[dict[str, Any]]) -> None:
    """AB-1 got a later expiry; AB-2 and AB-3 rows are exactly as before (a log line may stay)."""
    after = {r["key"]: r for r in claim_rows()}
    before = {r["key"]: r for r in first}
    assert when(after["AB-1"]["expires_at"]) > when(before["AB-1"]["expires_at"])
    assert after["AB-2"] == before["AB-2"] and after["AB-3"] == before["AB-3"]


def test_a_signal_and_a_failure_in_a_later_key_still_print_the_committed_keys(
    capsys: pytest.CaptureFixture[str],
    cfg: Path,
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hold("AB-1", "AB-2", "AB-3")
    live(fakebin, good("AB-1"), good("AB-2"), good("AB-3"))
    first = claim_rows()
    fail_second_output(monkeypatch, TqError("unavailable", "boom"), before=True)
    code, out, err = run(capsys, cfg, "claim", *renew("AB-1", "AB-2", "AB-3"), "--json")
    assert code == 143 and err == "ticket-queue: terminated by SIGTERM\n"
    body = json.loads(out)
    validate_against("cli/claim-batch.json", body)
    assert outcomes(body) == [("AB-1", "ok"), ("AB-2", "unavailable/None")]  # AB-3 not attempted
    assert (body["succeeded"], body["failed"], body["complete"]) == (1, 1, False)
    assert_only_first_renewed(first)


def test_an_unexpected_exception_in_a_later_key_stops_the_run_and_keeps_the_earlier_keys(
    capsys: pytest.CaptureFixture[str],
    cfg: Path,
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hold("AB-1", "AB-2", "AB-3")
    live(fakebin, good("AB-1"), good("AB-2"), good("AB-3"))
    first = claim_rows()
    fail_second_output(monkeypatch, RuntimeError("secret detail"))
    code, out, err = run(capsys, cfg, "claim", *renew("AB-1", "AB-2", "AB-3"), "--json")
    assert code == 12 and "secret detail" not in out + err
    body = json.loads(out)
    validate_against("cli/claim-batch.json", body)
    assert outcomes(body) == [("AB-1", "ok"), ("AB-2", "internal/None")]
    assert body["results"][1]["error"]["message"] == "internal error (RuntimeError)"
    assert (body["succeeded"], body["failed"], body["complete"]) == (1, 1, False)
    assert body["errors"][0]["details"]["failed"] == ["AB-2"]
    assert_only_first_renewed(first)  # AB-2 rolled back, AB-3 not run


def test_an_internal_error_code_stops_the_run_after_that_key(
    capsys: pytest.CaptureFixture[str],
    cfg: Path,
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hold("AB-1", "AB-2", "AB-3")
    live(fakebin, good("AB-1"), good("AB-2"), good("AB-3"))
    first = claim_rows()
    fail_second_output(monkeypatch, TqError("internal", "the log is full"))
    code, out, _ = run(capsys, cfg, "claim", *renew("AB-1", "AB-2", "AB-3"), "--json")
    assert code == 12
    body = json.loads(out)
    validate_against("cli/claim-batch.json", body)
    assert outcomes(body) == [("AB-1", "ok"), ("AB-2", "internal/None")]
    assert body["complete"] is False
    assert_only_first_renewed(first)


# --- dry run ---------------------------------------------------------------------------------


def test_dry_run_reports_every_key_and_writes_nothing(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    hold("AB-1", "AB-2")
    live(fakebin, good("AB-1"), good("AB-2"))
    first = claim_rows()
    body = batch(capsys, cfg, *renew("AB-1", "AB-2", "AB-9"), "--ttl", "5h", "--dry-run", code=12)
    assert body["dry_run"] is True
    assert outcomes(body) == [("AB-1", "ok"), ("AB-2", "ok"), ("AB-9", "not_found/None")]
    assert all(r["result"]["dry_run"] for r in body["results"] if r["ok"])
    assert claim_rows() == first and events("claim") == []


# --- hidden safety ---------------------------------------------------------------------------


def test_each_key_fails_exactly_as_the_single_form_does_hidden_stored_or_missing(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, fakebin: FakeBins
) -> None:
    secret = "TOPSECRET-TITLE"
    cfg = hidden_cfg(tmp_path)
    live(
        fakebin,
        good("SEC-1", title=secret),
        good("SEC-2", title=secret),
        good("AB-1"),
        good("AB-2"),
    )
    from .manualhelpers import seed

    seed("SEC-2", board=None)  # a stored ticket the config hides
    add_claim("SEC-2", holder="h")
    seed_ok("AB-1")  # visible, not held
    keys = ["SEC-1", "SEC-2", "AB-1", "AB-9"]
    singles: dict[str, tuple[int, dict[str, Any]]] = {}
    for key in keys:
        singles[key] = run_json(capsys, cfg, "claim", *renew(key))
    code, out, err = run(capsys, cfg, "claim", *renew(*keys), "--json")
    assert code == 12 and secret not in out + err
    body = json.loads(out)
    validate_against("cli/claim-batch.json", body)
    for entry in body["results"]:
        single_code, single = singles[entry["key"]]
        assert entry["ok"] is False
        assert entry["error"] == single["error"]  # the batch reveals nothing the single form hides
        assert single_code in (10, 20)
    by = {e["key"]: e["error"] for e in body["results"]}
    assert (by["SEC-1"]["code"], by["SEC-1"]["reason"]) == (
        by["SEC-2"]["code"],
        by["SEC-2"]["reason"],
    )
    assert by["SEC-1"]["reason"] == "hidden"
    assert by["AB-1"]["reason"] == "not_held" and by["AB-9"]["code"] == "not_found"


def test_a_hidden_key_never_fires_an_event_or_changes_its_claim(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, fakebin: FakeBins
) -> None:
    cfg = hidden_cfg(tmp_path)
    from .manualhelpers import seed

    seed("SEC-2", board=None)
    add_claim("SEC-2", holder="h")
    live(fakebin, good("SEC-2"), good("AB-1"))
    seed_ok("AB-1")
    add_claim("AB-1", holder="h")
    first = {r["key"]: r for r in claim_rows()}
    body = batch(capsys, cfg, *renew("SEC-2", "AB-1"), code=12)
    assert outcomes(body) == [("SEC-2", "refused/hidden"), ("AB-1", "ok")]
    after = {r["key"]: r for r in claim_rows()}
    assert after["SEC-2"] == first["SEC-2"]
    assert [e["key"] for e in events("claim")] == ["AB-1"]


def test_an_unreadable_stored_row_fails_its_key_like_a_hidden_one(
    capsys: pytest.CaptureFixture[str], cfg: Path, fakebin: FakeBins
) -> None:
    hold("AB-1", "AB-2")
    sql("UPDATE tickets SET ticket_json = '{not json' WHERE key = 'AB-1'")
    live(fakebin, good("AB-1"), good("AB-2"))
    code, single = run_json(capsys, cfg, "claim", *renew("AB-1"))
    assert code == 20 and single["error"]["reason"] == "hidden"
    code, out, err = run(capsys, cfg, "claim", *renew("AB-1", "AB-2"), "--json")
    assert code == 12 and "{not json" not in out + err and "internal" not in out + err
    body = json.loads(out)
    validate_against("cli/claim-batch.json", body)
    assert body["results"][0]["error"] == single["error"]
    assert outcomes(body) == [("AB-1", "refused/hidden"), ("AB-2", "ok")]


# --- hooks -----------------------------------------------------------------------------------


def test_one_post_claim_event_per_key_that_adds_a_label_and_none_for_failures(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, fakebin: FakeBins
) -> None:
    out = tmp_path / "hook-out"
    out.mkdir()
    cmd = 'cat > "' + str(out) + '/$TICKET_QUEUE_HOOK.$$.json"'
    cfg = write_config(
        tmp_path,
        "ticketctl: {default_site: main}\nboards:\n  zeta: {source: {query: q}}\n"
        "hooks: " + json.dumps({"post-claim": [{"cmd": cmd}]}) + "\n",
    )
    hold("AB-1", "AB-2", "AB-3")
    add_claim("AB-4", holder="other")
    seed_ok("AB-4")
    live(fakebin, good("AB-1"), good("AB-2"), good("AB-3"), good("AB-4"))
    body = batch(capsys, cfg, *renew("AB-1", "AB-4", "AB-2"), "--label", "run=7", code=12)
    assert outcomes(body) == [("AB-1", "ok"), ("AB-4", "refused/claimed"), ("AB-2", "ok")]
    got = payloads(out)
    assert sorted(p["key"] for p in got) == ["AB-1", "AB-2"]
    assert all(p["renewed"] is True and p["labels"] == ["run=7"] for p in got)
    assert len(rows()) == 2
    # a plain renewal (no new label) fires nothing, exactly as the single form
    batch(capsys, cfg, *renew("AB-1", "AB-2"), "--label", "run=7")
    assert len(rows()) == 2


# --- golden ----------------------------------------------------------------------------------


def test_goldens(
    capsys: pytest.CaptureFixture[str],
    cfg: Path,
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cmd_claim, "_now", lambda: NOW)
    seed_ok("AB-1", title="Fix the login")
    live(fakebin, good("AB-1", title="Fix the login", estimate=None))
    run(capsys, cfg, "claim", "AB-1", "--holder", "agent-1", "--label", "run=7")
    code, out, _ = run(
        capsys, cfg, "claim", "AB-1", "AB-2", "--holder", "agent-1", "--renew", "--json"
    )
    assert code == 12
    assert_golden("claim-batch-partial.json", out)
    code, out, _ = run(capsys, cfg, "claim", "AB-1", "AB-2", "--holder", "agent-1", "--renew")
    assert code == 12
    assert_golden("claim-batch-partial.txt", out)
