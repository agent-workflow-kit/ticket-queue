"""The commands that cause events: claim, release, refresh, boards, validate (issue #30)."""
# ruff: noqa: E501

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from .claimhelpers import FakeBins, claim_rows, good, live, sql
from .cmdhelpers import run, run_json, write_config
from .helpers import validate_against
from .manualhelpers import events, seed
from .outboxhelpers import payloads, rows, update
from .readhelpers import add_claim, seed_ok
from .refreshhelpers import CONFIG as REFRESH_CONFIG
from .refreshhelpers import refresh, seed_pool
from .test_failures import canned, err


def config_with(
    tmp_path: Path,
    out: Path,
    *,
    hooks: tuple[str, ...] = ("post-claim", "post-release", "post-auto-skip", "post-refresh"),
    extra: str = "",
    failing: bool = False,
    base: str | None = None,
) -> Path:
    cmd = "exit 9" if failing else 'cat > "' + str(out) + '/$TICKET_QUEUE_HOOK.$$.json"'
    text = base or (
        "ticketctl: {default_site: main}\nboards:\n  zeta: {source: {query: q}}\nclaim: {max_failures: 1}\n"
    )
    hook_doc = {h: [{"cmd": cmd}] for h in hooks}
    return write_config(tmp_path, text + extra + "hooks: " + json.dumps(hook_doc) + "\n")


@pytest.fixture
def out(tmp_path: Path) -> Path:
    path = tmp_path / "hook-out"
    path.mkdir()
    return path


def test_claim_enqueues_and_delivers_post_claim_and_the_log_names_the_event(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_with(tmp_path, out)
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    code, body = run_json(capsys, cfg, "claim", "AB-1", "--holder", "agent-1", "--label", "run=7")
    assert code == 0
    (got,) = payloads(out)
    validate_against("hooks/post-claim.json", got)
    assert (got["object_id"], got["holder"], got["labels"], got["renewed"], got["board"]) == (
        "main:AB-1", "agent-1", ["run=7"], False, "zeta",
    )  # fmt: skip
    assert got["expires_at"] == body["claim"]["expires_at"]
    assert events("claim")[-1]["event_id"] == got["event_id"]
    assert [r["delivered_at"] is not None for r in rows()] == [True]


def test_a_plain_renewal_fires_nothing_and_a_renewal_with_a_new_label_fires(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_with(tmp_path, out)
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    run(capsys, cfg, "claim", "AB-1", "--holder", "h", "--label", "a=1")
    run(capsys, cfg, "claim", "AB-1", "--holder", "h", "--label", "a=1")
    assert len(rows()) == 1 and "event_id" not in events("claim")[-1]
    run(capsys, cfg, "claim", "AB-1", "--holder", "h", "--label", "b=2")
    got = payloads(out)
    assert [p["renewed"] for p in got] == [False, True] and got[1]["labels"] == ["a=1", "b=2"]


def test_a_dry_run_and_a_refusal_enqueue_nothing(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_with(tmp_path, out)
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    run(capsys, cfg, "claim", "AB-1", "--holder", "h", "--dry-run")
    assert rows() == [] and claim_rows() == []
    run(capsys, cfg, "claim", "AB-1", "--holder", "h")
    run(capsys, cfg, "claim", "AB-1", "--holder", "other")  # refused: claimed
    assert len(rows()) == 1


def test_next_claim_enqueues_one_event_for_the_claimed_ticket(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_with(tmp_path, out)
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    code, _, _ = run(capsys, cfg, "next", "--claim", "--holder", "h", "--json")
    assert code == 0
    (got,) = payloads(out)
    assert got["hook"] == "post-claim" and got["key"] == "AB-1"


def test_no_entry_for_the_hook_means_no_event_and_no_event_id_in_the_log(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_with(tmp_path, out, hooks=("post-release",))
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    run(capsys, cfg, "claim", "AB-1", "--holder", "h")
    assert rows() == [] and "event_id" not in events("claim")[-1]


def test_a_failed_release_at_the_limit_writes_post_release_then_post_auto_skip(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_with(tmp_path, out)
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    run(capsys, cfg, "claim", "AB-1", "--holder", "h")
    code, body = run_json(capsys, cfg, "release", "AB-1", "--holder", "h", "--failed")
    assert code == 0 and body["auto_skip"] is not None
    got = [p for p in payloads(out) if p["hook"] != "post-claim"]
    assert [p["hook"] for p in got] == ["post-release", "post-auto-skip"]
    release, skip = got
    validate_against("hooks/post-release.json", release)
    validate_against("hooks/post-auto-skip.json", skip)
    assert skip["caused_by"] == release["event_id"] and skip["seq"] > release["seq"]
    assert (release["failed"], release["reason"], release["consecutive_failures"]) == (
        True,
        "released",
        1,
    )
    assert events("release")[-1]["event_id"] == release["event_id"]
    assert events("auto_skip")[-1]["event_id"] == skip["event_id"]


def test_a_dry_run_release_enqueues_nothing(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_with(tmp_path, out, hooks=("post-release", "post-auto-skip"))
    seed_ok("AB-1")
    add_claim("AB-1", holder="h")
    run(capsys, cfg, "release", "AB-1", "--holder", "h", "--failed", "--dry-run")
    assert rows() == []


def test_a_lapsed_claim_ended_by_a_new_claim_writes_post_release_lapsed(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_with(tmp_path, out)
    seed_ok("AB-1")
    add_claim("AB-1", holder="old", ttl=timedelta(seconds=-60))
    live(fakebin, good("AB-1"))
    run(capsys, cfg, "claim", "AB-1", "--holder", "new")
    got = payloads(out)
    assert [(p["hook"], p.get("reason")) for p in got] == [
        ("post-release", "lapsed"),
        ("post-claim", None),
    ]
    validate_against("hooks/post-release.json", got[0])
    assert got[0]["holder"] == "old" and got[0]["actor"] == "auto:ticket-queue"


def test_a_hidden_ticket_generates_no_event_and_no_count(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    base = "ticketctl: {default_site: main}\nhidden: {projects: [SEC]}\nboards:\n  zeta: {source: {query: q}}\nclaim: {max_failures: 1}\n"
    cfg = config_with(tmp_path, out, failing=True, base=base)
    seed_ok("AB-1")
    seed("SEC-1")
    add_claim("SEC-1", holder="h")
    _, before = run_json(capsys, cfg, "boards")
    code, body = run_json(capsys, cfg, "release", "SEC-1", "--holder", "h", "--failed")
    assert code == 0 and body["released"] is True
    assert rows() == [] and "SEC" not in json.dumps(rows())
    _, after = run_json(capsys, cfg, "boards")
    assert before["undelivered_events"] == after["undelivered_events"] == 0
    assert all("event_id" not in r for r in events("release", "auto_skip"))


def test_undelivered_events_counts_in_boards_and_validate(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_with(tmp_path, out, failing=True)
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    run(capsys, cfg, "claim", "AB-1", "--holder", "h")
    code, body = run_json(capsys, cfg, "boards")
    assert body["undelivered_events"] == 1
    validate_against("cli/boards.json", body)
    assert events("hook_failed")[-1]["final"] is False
    # an edited entry orphans the row; validate warns and counts
    edited = config_with(
        tmp_path, out, extra="x_edit: 1\n".replace("x_edit: 1\n", ""), failing=True
    )
    other = write_config(tmp_path, edited.read_text().replace("exit 9", "exit 8"), "other.yaml")
    code, body = run_json(capsys, other, "validate")
    assert body["undelivered_events"] == 1
    assert [w["code"] for w in body["warnings"]] == ["orphan_events"]
    validate_against("cli/validate.json", body)


def test_a_command_never_fails_because_a_hook_fails(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_with(tmp_path, out, failing=True)
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    code, outtxt, errtxt = run(capsys, cfg, "claim", "AB-1", "--holder", "h", "--json")
    assert code == 0 and json.loads(outtxt)["claim"]["holder"] == "h" and errtxt == ""


def test_read_commands_never_deliver(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config_with(tmp_path, out)
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    update_cfg = config_with(tmp_path, out, hooks=("post-claim",))
    run(capsys, update_cfg, "claim", "AB-1", "--holder", "h")
    update("UPDATE events SET delivered_at = NULL, lease_until = NULL, next_attempt_at = NULL")
    for command in (["boards"], ["list"], ["claims"], ["show", "AB-1"]):
        run(capsys, cfg, *command)
    assert rows()[0]["delivered_at"] is None and rows()[0]["attempts"] == 1
    run(capsys, cfg, "release", "AB-1", "--holder", "h")  # a writing command delivers
    assert rows()[0]["delivered_at"] is not None


# --- refresh -------------------------------------------------------------------------------------


def refresh_cfg(tmp_path: Path, out: Path, *, repeat: str = "6h") -> Path:
    cmd = 'cat > "' + str(out) + '/$TICKET_QUEUE_HOOK.$$.json"'
    return write_config(
        tmp_path,
        REFRESH_CONFIG
        + "hooks: "
        + json.dumps({"post-refresh": [{"cmd": cmd}], "refresh_repeat": repeat}).replace(
            "refresh_repeat", "refresh_repeat"
        )
        + "\n",
    )


def fail_main(fakebin: FakeBins, kind: str = "forbidden") -> None:
    seed_pool(fakebin, responses=[{**canned(12, err(kind)), "match": ["search", "--project=APP"]}])


def test_a_first_failure_fires_post_refresh_and_a_repeat_waits_for_the_reminder(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = refresh_cfg(tmp_path, out)
    fail_main(fakebin)
    code, _, _ = refresh(capsys, cfg)
    assert code == 12
    (got,) = payloads(out)
    validate_against("hooks/post-refresh.json", got)
    assert got["object_type"] == "board" and got["object_id"] == "main"
    assert [
        (b["board"], b["status"], b["previous_status"], b["error_code"]) for b in got["boards"]
    ] == [("main", "refresh_failed", None, "lower_failed")]
    refresh(capsys, cfg)  # the same failure again: no change, inside the reminder window
    assert len(rows()) == 1
    update_boards = "UPDATE boards SET last_notified_at = '2000-01-01T00:00:00Z'"
    sql(update_boards)
    refresh(capsys, cfg)  # the reminder
    assert len(rows()) == 2


def test_recovery_fires_post_refresh_with_the_previous_status(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = refresh_cfg(tmp_path, out)
    fail_main(fakebin)
    refresh(capsys, cfg)
    seed_pool(fakebin)
    code, _, _ = refresh(capsys, cfg, "--full")
    assert code == 0
    last = payloads(out)[-1]
    assert [(b["board"], b["status"], b["previous_status"]) for b in last["boards"]] == [
        ("main", "ok", "refresh_failed")
    ]


def test_a_healthy_first_refresh_fires_nothing(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = refresh_cfg(tmp_path, out)
    seed_pool(fakebin)
    assert refresh(capsys, cfg)[0] == 0
    assert refresh(capsys, cfg)[0] == 0
    assert rows() == []


def test_quiet_prints_a_failing_board_to_stderr_only_when_it_fires(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = refresh_cfg(tmp_path, out)
    fail_main(fakebin)
    code, outtxt, errtxt = run(capsys, cfg, "refresh", "--quiet")
    assert code == 12 and "board main: refresh_failed" in errtxt and outtxt
    code, outtxt, errtxt = run(capsys, cfg, "refresh", "--quiet")
    assert code == 12 and errtxt == ""
    code, outtxt, errtxt = run(capsys, cfg, "refresh")
    assert "board main: refresh_failed" in errtxt  # without --quiet every note prints


def test_a_dry_run_refresh_enqueues_nothing_and_moves_no_notice(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = refresh_cfg(tmp_path, out)
    fail_main(fakebin)
    code, _, errtxt = run(capsys, cfg, "refresh", "--dry-run", "--quiet")
    assert code == 12 and "board main" in errtxt
    assert not list(out.glob("*.json"))
    code, _, errtxt = run(capsys, cfg, "refresh", "--quiet")
    assert "board main" in errtxt and len(rows()) == 1


def test_a_claimed_tickets_state_change_fires_in_either_direction(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = refresh_cfg(tmp_path, out)
    seed_pool(fakebin)
    refresh(capsys, cfg)
    add_claim("APP-1", holder="h", ttl=timedelta(hours=2))
    assert refresh(capsys, cfg)[0] == 0  # first look records the state: nothing to report
    assert rows() == []
    done = {"name": "Done", "category": "done"}
    from .fakes import ticket as fake_ticket

    fakebin.scenario(
        "ticketctl",
        tickets=[fake_ticket("APP-1", status=done), fake_ticket("APP-2"), fake_ticket("BCK-1")],
        account={"account_id": "acct-me", "display_name": "Me"},
    )
    assert refresh(capsys, cfg, "--full")[0] == 0
    (got,) = payloads(out)
    validate_against("hooks/post-refresh.json", got)
    assert got["boards"] == [] and [
        (c["key"], c["ticket_state"], c["previous_state"]) for c in got["changed_claims"]
    ] == [("APP-1", "done", "ok")]
    seed_pool(fakebin)
    refresh(capsys, cfg, "--full")
    assert [c["ticket_state"] for c in payloads(out)[-1]["changed_claims"]] == ["ok"]


def test_a_flood_of_max_size_claim_changes_fits_the_cap_and_is_reported_in_pages(
    tmp_path: Path, out: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    from ticket_queue import outbox

    from .fakes import ticket as fake_ticket

    cfg = refresh_cfg(tmp_path, out)
    keys = [f"APP-{n}" for n in range(1, 121)]
    account = {"account_id": "acct-me", "display_name": "Me"}
    fakebin.scenario("ticketctl", tickets=[fake_ticket(k) for k in keys], account=account)
    refresh(capsys, cfg)
    labels = [f"k{i}={'v' * 250}" for i in range(6)]
    for n, key in enumerate(keys):
        add_claim(key, holder=f"{n:03d}" + "h" * 253, labels=labels)
    assert refresh(capsys, cfg)[0] == 0  # first look records every state
    assert rows() == []
    done = {"name": "Done", "category": "done"}
    fakebin.scenario(
        "ticketctl", tickets=[fake_ticket(k, status=done) for k in keys], account=account
    )
    assert refresh(capsys, cfg, "--full")[0] == 0  # must not fail on the payload size
    (first,) = rows()
    assert len(first["payload_json"]) <= outbox.MAX_PAYLOAD_BYTES
    reported = len(json.loads(first["payload_json"])["changed_claims"])
    assert 0 < reported < 100
    # the claims past the cut keep their old state, so the next refresh reports them
    assert len(sql("SELECT key FROM claims WHERE last_state = 'ok'")) == 120 - reported
    assert refresh(capsys, cfg, "--full")[0] == 0
    assert len(rows()) == 2
    seen = [c["key"] for r in rows() for c in json.loads(r["payload_json"])["changed_claims"]]
    assert len(seen) == len(set(seen)) and len(seen) > reported


def test_max_size_ticket_payloads_fit_the_cap() -> None:
    from ticket_queue import outbox
    from ticket_queue.store import Store

    from .outboxhelpers import hooks_cfg

    names = ("post_claim", "post_release", "post_auto_skip")
    cfg = hooks_cfg(**{h: [{"cmd": "true"}] for h in names})
    site, key = "S" * 64, "K" * 126 + "-1"
    assert len(key) == 128
    labels = [f"{'l' * 63}={'v' * 256}" for _ in range(16)]
    other = [f"{'A' * 125}-{n}" for n in range(20)]
    extra = {
        "post-claim": {"renewed": True, "claimed_at": "2026-12-01T09:00:00Z",
                       "expires_at": "2026-12-04T09:00:00Z", "ttl_s": 259200},
        "post-release": {"failed": True, "reason": "released", "forced": True,
                         "actor": "human:" + "a" * 64, "claimed_at": "2026-12-01T09:00:00Z",
                         "consecutive_failures": 999999},
        "post-auto-skip": {"skip_source": "auto", "failures": 999999, "caused_by": "c" * 32},
    }  # fmt: skip
    for hook, expected in extra.items():
        with Store.open() as store, store.write() as tx:
            wrote = outbox.enqueue_ticket(
                tx, cfg.hooks, hook, outbox.new_event_id(), site=site, key=key, board="b" * 64,
                holder="h" * 256, labels=labels, requested_keys=other, extra=expected,
            )  # fmt: skip
            assert wrote
    found = rows()
    assert len(found) == 3
    assert all(len(r["payload_json"]) <= outbox.MAX_PAYLOAD_BYTES for r in found)
    assert all(json.loads(r["payload_json"])["object_id"] == f"{site}:{key}" for r in found)
    assert all(json.loads(r["payload_json"])["key"] == key for r in found)
    for r in found:
        validate_against(f"hooks/{r['hook']}.json", json.loads(r["payload_json"]))


def test_a_hook_event_that_cannot_be_written_never_fails_the_refresh(
    tmp_path: Path,
    out: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ticket_queue import outbox

    cfg = refresh_cfg(tmp_path, out)

    def too_large(*a: object, **k: object) -> bool:
        raise ValueError("a hook payload is too large")

    monkeypatch.setattr(outbox, "enqueue_board", too_large)
    fail_main(fakebin)
    assert refresh(capsys, cfg)[0] == 12  # the board failure is the result, not an internal error
    assert rows() == []
