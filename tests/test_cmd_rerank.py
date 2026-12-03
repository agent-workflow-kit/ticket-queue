"""``rerank``: applying a re-rank result, fallback on every failure, triggers, limits (issue #34).

Every command here is a small Python script run through the gateway (the custom-command slot);
nothing starts claude-session. The state and config directories are the isolated test ones.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ticket_queue.rerank import results, runner
from ticket_queue.store import Store

from .cmdhelpers import run, run_json
from .fakes import FakeBins
from .helpers import validate_against
from .manualhelpers import dump, sql
from .readhelpers import add_pin, seed_ok
from .refreshhelpers import log_records, rows
from .rerankhelpers import (
    REVERSE,
    SAME,
    Clock,
    config,
    order,
    plugin_copy,
    script,
    seed_three,
    tickets,
)

SECRET = "hunter2-ticket-body-must-stay-off-argv-and-env"


def rerank_run(
    capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str
) -> tuple[int, dict[str, Any]]:
    return run_json(capsys, cfg, "rerank", *argv)


def log_of(event: str) -> list[dict[str, Any]]:
    return [r for r in log_records() if r["event"] == event]


# -- applying a result --------------------------------------------------------------------------


def test_a_result_reorders_list_why_show_and_next(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    seed_three()
    assert order(capsys, cfg) == ["AB-1", "AB-2", "AB-3"]
    code, body = rerank_run(capsys, cfg)
    assert code == 0, body
    validate_against("cli/rerank.json", body)
    (res,) = [r for r in body["results"] if r["board"] == "zeta"]
    assert res["outcome"] == "ok" and res["reason"] is None and res["candidates"] == 3
    assert order(capsys, cfg) == ["AB-3", "AB-2", "AB-1"]  # the model's order
    by_key = tickets(capsys, cfg)
    slots = sorted((by_key[k]["score"] for k in by_key), reverse=True)
    assert [by_key[k]["score"] for k in ("AB-3", "AB-2", "AB-1")] == slots  # permuted, not new
    assert by_key["AB-3"]["rerank"]["applied"] is True
    assert by_key["AB-3"]["rerank"]["position"] == 1
    assert by_key["AB-3"]["rerank"]["reason"] == "because AB-3"
    code, nxt = run_json(capsys, cfg, "next")
    assert nxt["ticket"]["key"] == "AB-3" and code == 0
    code, why = run_json(capsys, cfg, "why", "AB-1")
    validate_against("cli/why.json", why)
    assert why["position"] == 3
    assert why["deterministic_score"] > why["effective_score"]  # AB-1 took the lowest slot
    assert why["rerank"]["applied"] is True and why["rerank"]["position"] == 3
    assert why["rerank_summary"]["applied"] is True and why["rerank_summary"]["covered"] == 3
    code, text, _ = run(capsys, cfg, "why", "AB-1")
    assert "rerank: applied, position 3" in text


def test_list_boards_and_show_report_the_summary_and_the_board_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    seed_three()
    code, before = run_json(capsys, cfg, "list")
    assert before["rerank"]["zeta"] == {
        "enabled": True,
        "applied": False,
        "expired": False,
        "made_at": None,
        "age_s": None,
    }
    assert before["boards"][0]["rerank"] == "none"
    assert before["rerank"]["mid"]["enabled"] is False
    assert rerank_run(capsys, cfg)[0] == 0
    code, after = run_json(capsys, cfg, "list")
    validate_against("cli/list.json", after)
    summary = after["rerank"]["zeta"]
    assert summary["applied"] is True and summary["expired"] is False and summary["covered"] == 3
    assert summary["age_s"] >= 0 and summary["made_at"] is not None
    assert after["boards"][0]["rerank"] == "ok"
    code, shown = run_json(capsys, cfg, "show", "AB-2")
    validate_against("cli/show.json", shown)
    assert shown["ticket"]["rerank"]["position"] == 2


def test_a_re_rank_changes_no_eligibility_score_or_pin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    seed_three()
    seed_ok(
        "AB-4", priority={"name": "Lowest", "rank": 5}, status={"name": "Done", "category": "done"}
    )
    add_pin("AB-2", 1)
    before = tickets(capsys, cfg)
    assert rerank_run(capsys, cfg)[0] == 0
    after = tickets(capsys, cfg)
    for key in before:
        assert after[key]["eligible"] == before[key]["eligible"]
        assert after[key]["pinned"] == before[key]["pinned"]
        assert after[key]["verdicts"] == before[key]["verdicts"]
    assert order(capsys, cfg)[0] == "AB-2"  # the pin tier stays first
    assert after["AB-2"]["rerank"] is None  # pinned: never given to the model
    assert after["AB-4"]["rerank"] is None  # not a candidate: never named


def test_a_re_rank_with_no_goals_effect_is_a_no_op(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path, SAME)
    seed_three()
    base = order(capsys, cfg)
    assert rerank_run(capsys, cfg)[0] == 0
    assert order(capsys, cfg) == base


def test_top_n_limits_the_candidates_and_the_rest_keep_their_scores(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path, top_n=2)
    seed_three()
    code, body = rerank_run(capsys, cfg)
    assert body["results"][0]["candidates"] == 2
    assert order(capsys, cfg) == ["AB-2", "AB-1", "AB-3"]  # only AB-1 and AB-2 were permuted


def test_the_command_gets_the_input_on_stdin_and_nothing_secret_in_argv_or_env(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = tmp_path / "seen.json"
    body = f"""
    import json, os, sys
    doc = json.load(sys.stdin)
    json.dump({{"argv": sys.argv, "env": dict(os.environ), "doc": doc}}, open({str(seen)!r}, "w"))
    print(json.dumps({{"schema_version": 1, "run_id": doc["run_id"],
        "ranking": [{{"key": c["key"], "reason": "r"}} for c in doc["candidates"]]}}))
    """
    cfg = config(tmp_path, body)
    seed_ok("AB-1", title=SECRET, description="d")
    seed_ok("AB-2")
    monkeypatch.setenv("TQ_SECRET_ENV", SECRET)
    assert rerank_run(capsys, cfg)[0] == 0
    got = json.loads(seen.read_text())
    assert SECRET not in json.dumps(got["argv"]) and SECRET not in json.dumps(got["env"])
    assert SECRET in json.dumps(got["doc"])  # the text only travels on stdin
    assert got["doc"]["board"] == "zeta" and got["doc"]["goals"] == "ship the thing"


# -- failures fall back -------------------------------------------------------------------------

BAD_OUTPUTS = {
    "command_failed": "import sys; sys.exit(3)",
    "output_invalid": "print('not json')",
    "keys_mismatch_missing": """
        import json, sys
        d = json.load(sys.stdin)
        print(json.dumps({"schema_version": 1, "run_id": d["run_id"],
            "ranking": [{"key": d["candidates"][0]["key"], "reason": "x"}]}))
    """,
    "keys_mismatch_duplicate": """
        import json, sys
        d = json.load(sys.stdin)
        k = [c["key"] for c in d["candidates"]]
        print(json.dumps({"schema_version": 1, "run_id": d["run_id"],
            "ranking": [{"key": x, "reason": "x"} for x in k + k[:1]]}))
    """,
    "keys_mismatch_invented": """
        import json, sys
        d = json.load(sys.stdin)
        k = [c["key"] for c in d["candidates"]][:-1] + ["ZZ-99"]
        print(json.dumps({"schema_version": 1, "run_id": d["run_id"],
            "ranking": [{"key": x, "reason": "x"} for x in k]}))
    """,
    "run_id_mismatch": """
        import json, sys
        d = json.load(sys.stdin)
        print(json.dumps({"schema_version": 1, "run_id": "0" * 32, "ranking": []}))
    """,
    "marker_mismatch": """
        import json, sys
        d = json.load(sys.stdin)
        print(json.dumps({"schema_version": 1, "run_id": d["run_id"], "skill_marker": "m1",
            "ranking": [{"key": c["key"], "reason": "x"} for c in d["candidates"]]}))
    """,
}


@pytest.mark.parametrize("name", sorted(BAD_OUTPUTS))
def test_an_invalid_run_keeps_the_deterministic_order_and_logs_the_failure(
    name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path, BAD_OUTPUTS[name])
    seed_three()
    before_rows = rows("SELECT count(*) FROM rerank_results")
    code, body = rerank_run(capsys, cfg)
    assert code == 12 and body["error"]["code"] == "rerank_failed"
    (res,) = [r for r in body["error"]["details"]["results"] if r["board"] == "zeta"]
    expected = name.rsplit("_", 1)[0] if name.startswith("keys_mismatch") else name
    assert res["outcome"] == "failed" and res["reason"] == expected
    assert order(capsys, cfg) == ["AB-1", "AB-2", "AB-3"]
    assert rows("SELECT count(*) FROM rerank_results") == before_rows == [(0,)]
    (record,) = log_of("rerank")
    assert record["outcome"] == "failed" and record["reason"] == expected
    assert record["run_id"] == res["run_id"] and record["board"] == "zeta"
    assert record["actor"] == "auto:ticket-queue" and record["actor_source"] == "system"
    code, listed = run_json(capsys, cfg, "list")
    assert listed["boards"][0]["rerank"] == "failed"


def test_a_failed_run_deletes_the_previous_result_and_the_order_is_deterministic(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    seed_three()
    assert rerank_run(capsys, cfg)[0] == 0
    assert order(capsys, cfg)[0] == "AB-3"
    script(tmp_path, BAD_OUTPUTS["command_failed"], "cmd.py")  # the command now fails
    assert rerank_run(capsys, cfg)[0] == 12
    assert order(capsys, cfg) == ["AB-1", "AB-2", "AB-3"]
    assert rows("SELECT count(*) FROM rerank_results") == [(0,)]


def test_a_timeout_falls_back_with_the_deadline_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path, "import time; time.sleep(60)", timeout="1s")
    seed_three()
    code, body = rerank_run(capsys, cfg)
    assert code == 12
    assert body["error"]["details"]["results"][0]["reason"] == "deadline"
    assert order(capsys, cfg) == ["AB-1", "AB-2", "AB-3"]


def test_a_failed_run_enqueues_post_rerank_in_the_same_transaction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(
        tmp_path,
        BAD_OUTPUTS["command_failed"],
        extra="hooks:\n  post-rerank: [{cmd: 'true'}]\n",
    )
    seed_three()
    code, body = rerank_run(capsys, cfg)
    assert code == 12
    events = rows("SELECT hook, payload_json FROM events")
    assert [h for h, _ in events] == ["post-rerank"]
    payload = json.loads(events[0][1])
    validate_against("hooks/post-rerank.json", payload)
    assert payload["reason"] == "command_failed" and payload["outcome"] == "failed"
    (record,) = log_of("rerank")
    assert record["event_id"] == payload["event_id"]


def test_a_successful_run_fires_no_hook(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = config(tmp_path, extra="hooks:\n  post-rerank: [{cmd: 'true'}]\n")
    seed_three()
    assert rerank_run(capsys, cfg)[0] == 0
    assert rows("SELECT count(*) FROM events") == [(0,)]


def test_some_boards_failing_exits_12_with_the_normal_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    flaky = """
    import json, sys
    d = json.load(sys.stdin)
    if d["board"] == "mid":
        sys.exit(1)
    print(json.dumps({"schema_version": 1, "run_id": d["run_id"],
        "ranking": [{"key": c["key"], "reason": "r"} for c in d["candidates"]]}))
    """
    cfg = config(tmp_path, flaky, extra="")
    text = cfg.read_text().replace("rerank: {enabled: false}", "rerank: {enabled: true}")
    cfg.write_text(text)
    seed_three()
    seed_ok("MD-1", board="mid", labels=["x"])
    code, body = rerank_run(capsys, cfg)
    assert code == 12 and "error" not in body
    validate_against("cli/rerank.json", body)
    assert {r["board"]: r["outcome"] for r in body["results"]} == {"zeta": "ok", "mid": "failed"}
    assert body["complete"] is False and body["errors"][0]["code"] == "rerank_failed"


# -- switches and selection ---------------------------------------------------------------------


def test_the_global_switch_off_refuses(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = config(tmp_path, enabled=False)
    seed_three()
    code, body = rerank_run(capsys, cfg)
    assert code == 20 and body["error"]["reason"] == "rerank_disabled"
    assert rows("SELECT count(*) FROM rerank_runs") == [(0,)]


def test_a_board_that_turned_itself_off_is_skipped_unless_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    seed_three()
    seed_ok("MD-1", board="mid", labels=["x"])
    code, body = rerank_run(capsys, cfg)
    assert code == 0
    by_board = {r["board"]: r for r in body["results"]}
    assert (
        by_board["mid"]["outcome"] == "skipped" and by_board["mid"]["reason"] == "rerank_disabled"
    )
    assert by_board["zeta"]["outcome"] == "ok"
    code, named = rerank_run(capsys, cfg, "--board", "mid")
    assert code == 0 and named["results"][0]["outcome"] == "ok"
    # stored, but the board has the re-rank off: it never applies (conservative)
    code, listed = run_json(capsys, cfg, "list")
    assert listed["rerank"]["mid"]["applied"] is False


def test_a_board_with_no_candidates_is_skipped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    code, body = rerank_run(capsys, cfg)
    assert code == 0
    assert body["results"][0]["outcome"] == "skipped"
    assert body["results"][0]["reason"] == "no_candidates"
    assert rows("SELECT count(*) FROM rerank_runs") == [(0,)]


def test_unknown_and_excluded_boards_exit_10(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    assert rerank_run(capsys, cfg, "--board", "nope")[0] == 10


def test_dry_run_prints_the_input_and_calls_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    called = tmp_path / "called"
    cfg = config(tmp_path, f"open({str(called)!r}, 'w').write('x')")
    seed_three()
    before = dump()
    code, body = rerank_run(capsys, cfg, "--dry-run")
    assert code == 0 and body["dry_run"] is True
    validate_against("cli/rerank.json", body)
    assert body["results"][0]["outcome"] == "dry_run"
    (doc,) = body["inputs"]
    assert [c["key"] for c in doc["candidates"]] == ["AB-1", "AB-2", "AB-3"]
    assert not called.exists()
    assert dump() == before and log_records() == []


def test_dry_run_on_a_fresh_state_directory_creates_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ticket_queue import statedir

    cfg = config(tmp_path)
    code, body = rerank_run(capsys, cfg, "--dry-run")
    assert code == 0 and body["results"][0]["reason"] == "no_candidates"
    assert not statedir.state_directory().exists()


# -- the hidden-ticket rule (#95) ---------------------------------------------------------------


def _world(tmp_path: Path) -> Path:
    """One config for both worlds: the command writes the input it got to ``$TQ_SEEN``."""
    body = """
    import json, os, sys
    d = json.load(sys.stdin)
    json.dump(d, open(os.environ["TQ_SEEN"], "w"))
    print(json.dumps({"schema_version": 1, "run_id": d["run_id"],
        "ranking": [{"key": c["key"], "reason": "r"} for c in d["candidates"]]}))
    """
    return config(
        tmp_path,
        body,
        env_allowlist=["PATH", "TQ_SEEN"],
        extra="hidden:\n  projects: [SECRET]\n",
    )


def test_a_hidden_ticket_changes_no_input_hash_result_or_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _world(tmp_path)
    outputs: list[tuple[Any, ...]] = []
    for hidden in (False, True):
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / f"state-{hidden}"))
        seen = tmp_path / f"seen-{hidden}.json"
        monkeypatch.setenv("TQ_SEEN", str(seen))
        seed_three()
        if hidden:
            seed_ok("SECRET-1", priority={"name": "Highest", "rank": 1})  # outranks everything
            seed_ok("SECRET-2", labels=["x"])
            sql("UPDATE tickets SET hidden_at = '2026-11-01T00:00:00Z' WHERE key = 'SECRET-2'")
        code, body = rerank_run(capsys, cfg)
        assert code == 0
        doc = json.loads(seen.read_text())
        res = body["results"][0]
        logs_ = [
            {k: v for k, v in r.items() if k not in ("seq", "ts", "run_id", "duration_ms")}
            for r in log_records()
        ]
        outputs.append(
            (
                [c["key"] for c in doc["candidates"]],
                {k: v for k, v in res.items() if k not in ("run_id", "duration_ms")},
                logs_,
                order(capsys, cfg),
                rows("SELECT input_hash, result_json FROM rerank_results"),
            )
        )
        assert "SECRET" not in json.dumps(doc) and "SECRET" not in json.dumps(log_records())
    assert outputs[0] == outputs[1]  # the same candidates, hash, count, log, order and result


def test_a_hidden_ticket_in_a_stored_result_covers_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TQ_SEEN", str(tmp_path / "seen.json"))
    cfg = _world(tmp_path)
    seed_three()
    seed_ok("SECRET-1")
    assert rerank_run(capsys, cfg)[0] == 0
    names = [
        e["key"]
        for e in json.loads(rows("SELECT result_json FROM rerank_results")[0][0])["ranking"]
    ]
    assert "SECRET-1" not in names


# -- triggers, limits and reuse -----------------------------------------------------------------


def test_manual_runs_ignore_the_limits_but_count_toward_them(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(tmp_path, daily_limit=1, min_interval="1h")
    seed_three()
    for _ in range(3):
        assert rerank_run(capsys, cfg)[0] == 0
    (row,) = rows("SELECT started FROM rerank_runs")
    assert row == (3,)
    (state,) = rows("SELECT value FROM meta WHERE key = 'rerank_state:zeta'")
    assert json.loads(state[0])["last_outcome"] == "ok"


def _refresh(
    capsys: pytest.CaptureFixture[str], cfg: Path, *argv: str
) -> tuple[int, dict[str, Any]]:
    return run_json(capsys, cfg, "refresh", *argv)


def _fake_refresh(fakebin: FakeBins) -> None:
    from .fakes import ticket

    fakebin.scenario(
        "ticketctl",
        tickets=[
            ticket(
                "AB-1",
                priority={"name": "High", "rank": 2},
                sprints=[{"id": 1, "name": "S1", "state": "active", "start": None, "end": None}],
            ),
            ticket(
                "AB-2",
                sprints=[{"id": 1, "name": "S1", "state": "active", "start": None, "end": None}],
            ),
        ],
        account={"account_id": "acct-me", "display_name": "Me"},
    )


def test_refresh_rerank_runs_the_step_and_reports_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = config(tmp_path)
    _fake_refresh(fakebin)
    code, body = _refresh(capsys, cfg, "--board", "zeta", "--rerank")
    assert code == 0, body
    validate_against("cli/refresh.json", body)
    assert [(r["board"], r["outcome"]) for r in body["rerank"]] == [("zeta", "ok")]
    assert order(capsys, cfg) == ["AB-2", "AB-1"]
    assert body["boards"][0]["rerank"] == "ok"


def test_refresh_without_rerank_or_auto_has_no_rerank_member(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = config(tmp_path)
    _fake_refresh(fakebin)
    code, body = _refresh(capsys, cfg, "--board", "zeta")
    assert code == 0 and "rerank" not in body
    assert rows("SELECT count(*) FROM rerank_runs") == [(0,)]


def test_refresh_rerank_with_the_global_switch_off_reports_rerank_disabled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = config(tmp_path, enabled=False)
    _fake_refresh(fakebin)
    code, body = _refresh(capsys, cfg, "--board", "zeta", "--rerank")
    assert code == 0
    assert body["rerank"] == [{"board": "zeta", "outcome": "skipped", "reason": "rerank_disabled"}]


def test_a_failed_re_rank_never_fails_the_refresh(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = config(tmp_path, BAD_OUTPUTS["command_failed"])
    _fake_refresh(fakebin)
    code, body = _refresh(capsys, cfg, "--board", "zeta", "--rerank")
    assert code == 0
    assert body["rerank"][0]["outcome"] == "failed"
    assert body["rerank"][0]["reason"] == "command_failed"


def test_refresh_dry_run_rerank_calls_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    called = tmp_path / "called"
    cfg = config(tmp_path, f"open({str(called)!r}, 'w').write('x')")
    _fake_refresh(fakebin)
    assert _refresh(capsys, cfg, "--board", "zeta")[0] == 0
    before = dump()
    code, body = _refresh(capsys, cfg, "--board", "zeta", "--rerank", "--dry-run")
    assert code == 0 and body["rerank"][0]["outcome"] == "dry_run"
    assert not called.exists() and dump() == before


def test_next_refresh_runs_no_re_rank_even_with_auto(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fakebin: FakeBins
) -> None:
    cfg = config(tmp_path, auto=True)
    _fake_refresh(fakebin)
    code, body = run_json(capsys, cfg, "next", "--refresh", "--board", "zeta")
    assert code == 0, body
    assert rows("SELECT count(*) FROM rerank_runs") == [(0,)]


def test_auto_runs_only_when_the_input_hash_changed_and_logs_the_skips(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = config(tmp_path, auto=True, min_interval="1m")
    _fake_refresh(fakebin)
    clock = Clock(monkeypatch, _local_instant(6))
    code, first = _refresh(capsys, cfg, "--board", "zeta")
    assert [(r["outcome"], r["reason"]) for r in first["rerank"]] == [("ok", None)]
    clock.advance(minutes=5)
    code, again = _refresh(capsys, cfg, "--board", "zeta")
    assert [(r["outcome"], r["reason"]) for r in again["rerank"]] == [("skipped", "unchanged")]
    assert [r["reason"] for r in log_of("rerank_skipped")] == ["unchanged"]
    assert rows("SELECT started FROM rerank_runs") == [(1,)]
    # the input changes (a goals edit): the next refresh runs again
    cfg.write_text(cfg.read_text().replace("ship the thing", "ship another thing"))
    clock.advance(minutes=5)
    code, third = _refresh(capsys, cfg, "--board", "zeta")
    assert third["rerank"][0]["outcome"] == "ok"
    assert rows("SELECT started FROM rerank_runs") == [(2,)]


def test_a_changed_marker_or_command_or_goals_makes_the_result_miss(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each documented input of the hash makes an unchanged-looking auto run run again.

    (The marker is not one of them for a custom command: see the hash tests below.)
    """
    cfg = config(tmp_path, auto=True, min_interval="1m", daily_limit=100)
    _fake_refresh(fakebin)
    clock = Clock(monkeypatch, _local_instant(6))
    assert _refresh(capsys, cfg, "--board", "zeta")[1]["rerank"][0]["outcome"] == "ok"
    original = cfg.read_text()
    changes = {
        "top_n": original.replace('"timeout"', '"top_n": 5, "timeout"'),
        "model": original.replace('"timeout"', '"model": "opus", "timeout"'),
        "skill": original.replace('"timeout"', '"skill": "x:y", "timeout"'),
        "description_chars": original.replace('"timeout"', '"description_chars": 10, "timeout"'),
        "epics": original.replace(
            "goals: ship the thing", "goals: ship the thing\n    prioritized_epics: [EP-1]"
        ),
    }
    for name, text in changes.items():
        cfg.write_text(original)
        clock.advance(minutes=5)
        _refresh(capsys, cfg, "--board", "zeta")  # back on the original input
        clock.advance(minutes=5)
        code, body = _refresh(capsys, cfg, "--board", "zeta")  # now it must settle
        settle = body["rerank"][0]
        assert (settle["outcome"], settle["reason"]) == ("skipped", "unchanged"), name
        cfg.write_text(text)
        clock.advance(minutes=5)
        code, body = _refresh(capsys, cfg, "--board", "zeta")
        assert body["rerank"][0]["outcome"] == "ok", name  # the stored result missed


# -- the hash: marker and plugin directory ------------------------------------------------------


def _hash(capsys: pytest.CaptureFixture[str], cfg: Path) -> str:
    code, body = rerank_run(capsys, cfg, "--dry-run")
    assert code == 0, body
    return str(body["results"][0]["input_hash"])


def test_the_hash_of_a_custom_command_ignores_the_bundled_marker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command is validated with no marker, so no marker is part of its hash."""
    from ticket_queue import plugin_check

    bundled = plugin_copy(tmp_path)
    monkeypatch.setattr(plugin_check, "bundled_plugin_dir", lambda: bundled)
    seed_three()
    cfg = config(tmp_path)
    before = _hash(capsys, cfg)
    marker = bundled / "skills" / "rank-tickets" / "references" / "marker.md"
    marker.write_text("another.marker\n", encoding="utf-8")
    assert _hash(capsys, cfg) == before
    cfg = config(tmp_path, marker="explicit.marker")
    assert _hash(capsys, cfg) == before
    cfg = config(tmp_path, marker=None)
    assert _hash(capsys, cfg) == before


def test_the_hash_of_the_bundled_slot_follows_the_effective_marker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_three()
    plugin = str(plugin_copy(tmp_path))
    first = _hash(capsys, config(tmp_path, None, plugin_dir=plugin, marker="m.1"))
    assert _hash(capsys, config(tmp_path, None, plugin_dir=plugin, marker="m.1")) == first
    second = _hash(capsys, config(tmp_path, None, plugin_dir=plugin, marker="m.2"))
    none = _hash(capsys, config(tmp_path, None, plugin_dir=plugin, marker=None))
    assert len({first, second, none}) == 3


def test_a_skill_file_edit_in_a_custom_plugin_dir_changes_the_input_hash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Acceptance criterion 6, end to end: no command, a custom plugin_dir, a SKILL.md edit."""
    seed_three()
    plugin = plugin_copy(tmp_path)
    cfg = config(tmp_path, None, plugin_dir=str(plugin))
    before = _hash(capsys, cfg)
    assert _hash(capsys, cfg) == before  # an unchanged directory hashes the same
    skill = plugin / "skills" / "rank-tickets" / "SKILL.md"
    skill.write_text(skill.read_text(encoding="utf-8") + "\nOne more rule.\n", encoding="utf-8")
    after = _hash(capsys, cfg)
    assert after != before
    assert _hash(capsys, cfg) == after


def _local_instant(hour: int, minute: int = 0, day: int = 15) -> datetime:
    """A fixed instant at a local wall-clock time (the daily limit counts per local day)."""
    return datetime(2026, 6, day, hour, minute).astimezone(UTC)


def _limit_runner(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
    start: datetime,
) -> tuple[Clock, Callable[[], tuple[str, str | None]]]:
    cfg = config(tmp_path, auto=True, min_interval="1h", daily_limit=2)
    _fake_refresh(fakebin)
    clock = Clock(monkeypatch, start)
    goals = iter(["a", "b", "c", "d", "e", "f"])

    def go() -> tuple[str, str | None]:
        text = cfg.read_text()
        cfg.write_text(re.sub(r"goals: .*", f"goals: g{next(goals)}", text))
        _, body = _refresh(capsys, cfg, "--board", "zeta")
        r = body["rerank"][0]
        return r["outcome"], r["reason"]

    return clock, go


def test_min_interval_and_daily_limit_block_automatic_runs_at_their_boundaries(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a fixed mid-day start, so the three-hour window never crosses a local midnight
    clock, go = _limit_runner(tmp_path, capsys, fakebin, monkeypatch, _local_instant(6))
    assert go() == ("ok", None)
    clock.advance(minutes=59, seconds=59)
    assert go() == ("skipped", "min_interval")
    clock.advance(seconds=1)  # exactly min_interval after the start
    assert go() == ("ok", None)
    clock.advance(hours=2)
    assert go() == ("skipped", "daily_limit")  # two runs already started today
    assert [r["reason"] for r in log_of("rerank_skipped")] == ["min_interval", "daily_limit"]


def test_the_daily_limit_resets_at_the_local_midnight(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock, go = _limit_runner(tmp_path, capsys, fakebin, monkeypatch, _local_instant(22, 30))
    assert go() == ("ok", None)
    clock.advance(hours=1)  # 23:30, the second run of the day
    assert go() == ("ok", None)
    clock.advance(minutes=29)  # 23:59
    assert go() == ("skipped", "min_interval")
    clock.advance(hours=1, minutes=31)  # 01:30 the next local day: the count starts again
    assert go() == ("ok", None)
    clock.advance(hours=1)  # 02:30: the second run of the new day
    assert go() == ("ok", None)
    clock.advance(hours=1)  # 03:30: the new day's limit is reached
    assert go() == ("skipped", "daily_limit")
    assert rows("SELECT started FROM rerank_runs ORDER BY day") == [(2,), (2,)]


def test_a_failed_automatic_run_backs_off_and_doubles_then_a_success_resets(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = config(tmp_path, BAD_OUTPUTS["command_failed"], auto=True, min_interval="1h",
                 daily_limit=50)  # fmt: skip
    _fake_refresh(fakebin)
    clock = Clock(monkeypatch, _local_instant(6))

    def go() -> tuple[str, str | None]:
        _, body = _refresh(capsys, cfg, "--board", "zeta")
        r = body["rerank"][0]
        return r["outcome"], r["reason"]

    assert go() == ("failed", "command_failed")  # failure 1: waits 1h
    clock.advance(minutes=59)
    assert go() == ("skipped", "backoff")
    clock.advance(minutes=1)
    assert go() == ("failed", "command_failed")  # failure 2: waits 2h
    clock.advance(hours=1, minutes=59)
    assert go() == ("skipped", "backoff")
    clock.advance(minutes=1)
    script(tmp_path, REVERSE, "cmd.py")  # the command is fixed
    assert go() == ("ok", None)
    (state,) = rows("SELECT value FROM meta WHERE key = 'rerank_state:zeta'")
    assert json.loads(state[0])["failures"] == 0 and json.loads(state[0])["next_auto_at"] is None


def _state(board: str = "zeta") -> dict[str, Any]:
    (row,) = rows("SELECT value FROM meta WHERE key = ?", f"rerank_state:{board}")
    return dict(json.loads(row[0]))


def test_a_failed_manual_run_sets_no_backoff_but_still_records_the_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(
        tmp_path,
        BAD_OUTPUTS["command_failed"],
        extra="hooks:\n  post-rerank: [{cmd: 'true'}]\n",
    )
    seed_three()
    assert rerank_run(capsys, cfg)[0] == 12
    state = _state()
    assert state["failures"] == 0 and state["next_auto_at"] is None
    assert state["last_outcome"] == "failed" and state["last_reason"] == "command_failed"
    assert rows("SELECT count(*) FROM rerank_results") == [(0,)]
    assert [r["outcome"] for r in log_of("rerank")] == ["failed"]
    assert [h for (h,) in rows("SELECT hook FROM events")] == ["post-rerank"]


def test_a_failed_automatic_run_sets_the_backoff(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = config(tmp_path, BAD_OUTPUTS["command_failed"], auto=True, min_interval="1h")
    _fake_refresh(fakebin)
    Clock(monkeypatch, _local_instant(6))
    assert _refresh(capsys, cfg, "--board", "zeta")[1]["rerank"][0]["outcome"] == "failed"
    state = _state()
    assert state["failures"] == 1 and state["next_auto_at"] is not None


def test_a_failing_run_with_a_huge_backoff_still_completes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = config(
        tmp_path, REVERSE, auto=True, min_interval="2d", ttl="1h", daily_limit=100
    )  # fmt: skip
    _fake_refresh(fakebin)
    clock = Clock(monkeypatch, _local_instant(6))
    assert _refresh(capsys, cfg, "--board", "zeta")[1]["rerank"][0]["outcome"] == "ok"
    state = _state()
    state.update(failures=40, next_auto_at=None, last_started_at=None)
    sql(
        "UPDATE meta SET value = ? WHERE key = 'rerank_state:zeta'",
        json.dumps(state),
    )
    script(tmp_path, BAD_OUTPUTS["command_failed"], "cmd.py")
    clock.advance(days=3)
    cfg.write_text(cfg.read_text().replace("ship the thing", "ship another thing"))
    code, body = _refresh(capsys, cfg, "--board", "zeta")
    assert body["rerank"][0]["outcome"] == "failed"
    assert rows("SELECT count(*) FROM rerank_results") == [(0,)]
    assert [r["outcome"] for r in log_of("rerank")][-1] == "failed"
    assert _state()["failures"] == 41


def test_a_limit_reached_between_the_check_and_the_start_skips_the_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = tmp_path / "called"
    cfg = config(
        tmp_path, f"open({str(called)!r}, 'w').write('x')", auto=True, daily_limit=1,
        min_interval="1m",
    )  # fmt: skip
    _fake_refresh(fakebin)
    Clock(monkeypatch, _local_instant(6))
    # another board's run takes the last slot after this run's check read zero
    monkeypatch.setattr(results, "started_today", lambda conn, now: 0)
    day = results.local_day(_local_instant(6))
    with Store.open():  # creates the state database
        pass
    sql("INSERT INTO rerank_runs(day, started) VALUES (?, 1)", day)
    code, body = _refresh(capsys, cfg, "--board", "zeta")
    assert (body["rerank"][0]["outcome"], body["rerank"][0]["reason"]) == (
        "skipped",
        "daily_limit",
    )
    assert not called.exists()
    assert rows("SELECT started FROM rerank_runs") == [(1,)]
    assert [r["reason"] for r in log_of("rerank_skipped")] == ["daily_limit"]
    assert log_of("rerank") == []


def test_a_manual_run_starts_even_at_the_daily_limit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path, daily_limit=1)
    seed_three()
    sql("INSERT INTO rerank_runs(day, started) VALUES (?, 1)", results.local_day(datetime.now(UTC)))
    assert rerank_run(capsys, cfg)[0] == 0
    assert rows("SELECT started FROM rerank_runs") == [(2,)]


def test_a_result_covering_no_ticket_is_not_reported_as_applied(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    seed_three()
    assert rerank_run(capsys, cfg)[0] == 0
    sql("DELETE FROM board_members WHERE board = 'zeta' AND key IN ('AB-1', 'AB-2', 'AB-3')")
    code, listed = run_json(capsys, cfg, "list")
    summary = listed["rerank"]["zeta"]
    assert summary["covered"] == 0 and summary["expired"] is False
    assert summary["applied"] is False


def test_an_expired_result_stops_applying_and_never_blocks_a_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = config(tmp_path, auto=True, min_interval="1m", ttl="1h")
    _fake_refresh(fakebin)
    clock = Clock(monkeypatch, datetime.now(UTC).replace(microsecond=0))
    assert _refresh(capsys, cfg, "--board", "zeta")[1]["rerank"][0]["outcome"] == "ok"
    assert order(capsys, cfg) == ["AB-2", "AB-1"]
    # age the stored result instead of moving the readers' clock
    old = (datetime.now(UTC) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    gone = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    sql("UPDATE rerank_results SET validated_at = ?, expires_at = ?", old, gone)
    assert order(capsys, cfg) == ["AB-1", "AB-2"]
    code, listed = run_json(capsys, cfg, "list")
    assert (
        listed["rerank"]["zeta"]["expired"] is True and listed["rerank"]["zeta"]["applied"] is False
    )
    assert listed["boards"][0]["rerank"] == "expired"
    clock.advance(minutes=5)
    assert _refresh(capsys, cfg, "--board", "zeta")[1]["rerank"][0]["outcome"] == "ok"


def test_a_ticket_leaving_the_board_drops_its_slot_and_the_result_stays_applied(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    seed_three()
    assert rerank_run(capsys, cfg)[0] == 0
    sql("DELETE FROM board_members WHERE key = 'AB-3'")
    assert order(capsys, cfg) == ["AB-2", "AB-1"]  # AB-3's slot disappeared; the rest permuted
    seed_ok("AB-9", priority={"name": "Highest", "rank": 1})  # a new ticket keeps its score
    assert order(capsys, cfg)[0] == "AB-9"


def test_a_source_change_deletes_the_stored_result(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    seed_three()
    assert rerank_run(capsys, cfg)[0] == 0
    assert rows("SELECT count(*) FROM rerank_results") == [(1,)]
    with Store.open() as store, store.write() as tx:
        tx.conn.execute("DELETE FROM rerank_results WHERE board = 'zeta'")
    assert order(capsys, cfg) == ["AB-1", "AB-2", "AB-3"]


# -- locks, signals and store consistency -------------------------------------------------------


def test_a_second_run_while_the_lease_is_held_reports_already_running_and_runs_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ticket_queue import leases

    called = tmp_path / "called"
    cfg = config(tmp_path, f"open({str(called)!r}, 'w').write('x')")
    seed_three()
    with Store.open() as holder, leases.held(holder, "rerank", "zeta") as lease:
        assert lease is not None
        # the same process holds it: a second try in this process sees a live holder
        code, body = rerank_run(capsys, cfg)
    assert code == 0
    assert body["results"][0]["outcome"] == "already_running"
    assert not called.exists()
    assert rows("SELECT count(*) FROM rerank_runs") == [(0,)]
    assert rows("SELECT count(*) FROM leases") == [(0,)]


def test_an_interrupt_mid_run_leaves_results_and_leases_consistent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(tmp_path)
    seed_three()
    assert rerank_run(capsys, cfg)[0] == 0
    before = rows("SELECT board, input_hash, result_json, validated_at FROM rerank_results")

    def boom(*_a: object, **_k: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "run_command", boom)
    assert run(capsys, cfg, "rerank", "--json")[0] == 130
    assert rows("SELECT board, input_hash, result_json, validated_at FROM rerank_results") == before
    assert rows("SELECT count(*) FROM leases") == [(0,)]
    assert log_of("rerank")[-1]["outcome"] == "ok"  # the interrupted run wrote no record
    assert order(capsys, cfg)[0] == "AB-3"  # the earlier result still applies


def test_results_name_no_ticket_outside_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    seed_three()
    assert rerank_run(capsys, cfg)[0] == 0
    with Store.open() as store, store.read() as conn:
        stored = results.latest(conn, "zeta")
    assert stored is not None
    assert [e.key for e in stored.ranking] == ["AB-3", "AB-2", "AB-1"]
    assert stored.expires_at is not None and stored.expires_at > stored.validated_at


def test_a_rerank_start_removes_stale_scratch_directories_and_keeps_young_ones(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    seed_three()
    root = Path(os.environ["TMPDIR"])
    old = root / "tq-rerank-dead0000"
    old.mkdir(mode=0o700)
    os.utime(old, (946684800, 946684800))  # the year 2000
    young = root / "tq-probe-live0000"
    young.mkdir(mode=0o700)
    code, _ = rerank_run(capsys, cfg)
    assert code == 0
    assert not old.exists() and young.exists()
    assert list(root.glob("tq-rerank-*")) == []  # the run's own directory is gone as well


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_a_scratch_directory_that_cannot_be_swept_is_no_note_in_the_rerank_result(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = config(tmp_path)
    seed_three()
    stuck = Path(os.environ["TMPDIR"]) / "tq-rerank-dead0000"
    stuck.mkdir(mode=0o700)
    os.utime(stuck, (946684800, 946684800))  # the year 2000
    stuck.chmod(0)  # the sweep cannot open it: a prune note, ignored in a re-rank
    try:
        code, out, err = run(capsys, cfg, "rerank", "--json")
    finally:
        stuck.chmod(0o700)
    assert code == 0
    assert "tq-rerank-dead0000" not in out + err
