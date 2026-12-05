"""Golden files for the 1.x outputs: the ``tickets`` and ``views`` validate checks, the
``unreadable_rows`` warning, a pre-claim pass-over and the rerank ``max_cost`` skips (issue #44).

Clocks are pinned to fixed 2036 instants and the cost rigs run the custom-command slot, so nothing
here reads the real clock for a value that reaches a golden file.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.claimhelpers import claim_rows
from tests.cmdhelpers import run
from tests.fakes import FakeBins
from tests.golden import assert_golden
from tests.helpers import validate_against
from tests.junkhelpers import JUNK, inject
from tests.manualhelpers import CONFIG, config_file, sql
from tests.preclaimhelpers import single
from tests.readhelpers import add_claim, seed_ok, set_account
from tests.rerankhelpers import Clock, seed_three
from tests.rerankhelpers import config as rerank_config
from tests.test_junk_rows import build
from tests.test_pre_claim import VETO_FIRST, cfg_for, live_pair, seed_pair
from tests.test_rerank_max_cost import make_rig
from ticket_queue import cmd_claims, nextclaim

NOW = datetime(2036, 12, 1, 9, 0, 0, tzinfo=UTC)


@pytest.fixture
def utc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The process time zone is UTC (the rerank rig's clock is a local wall-clock time)."""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def stable(text: str) -> str:
    """Replace the values that differ between runs: a measured duration, a random run id and the
    input hash (it covers the per-test command path)."""
    text = re.sub(r'"duration_ms": \d+', '"duration_ms": 0', text)
    text = re.sub(r'"run_id": "[0-9a-f]{32}"', '"run_id": "' + "0" * 32 + '"', text)
    return re.sub(r'"input_hash": "[0-9a-f]{64}"', '"input_hash": "' + "0" * 64 + '"', text)


def emit(
    capsys: pytest.CaptureFixture[str],
    cfg: Path,
    name: str,
    schema: str,
    *argv: str,
    code: int = 0,
) -> str:
    got, out, _ = run(capsys, cfg, *argv, "--json")
    assert got == code, out
    validate_against(f"cli/{schema}.json", json.loads(out))
    assert_golden(f"{name}.json", out)
    return out


def test_validate_with_the_tickets_and_views_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
) -> None:
    views = "views:\n  - {name: Mine, query: mine}\n  - 5\n"
    cfg = build(tmp_path, monkeypatch, JUNK["invalid_json"], config_text=CONFIG + views)
    inject("ZZ-2", JUNK["list"])
    emit(capsys, cfg, "validate-damaged", "validate", "validate", code=12)


def test_claims_with_the_unreadable_rows_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return NOW

    monkeypatch.setattr(cmd_claims, "datetime", Clock)
    set_account("me-1")
    seed_ok("AB-1", title="Fix it")
    add_claim("AB-1", holder="agent-1", labels=["run=7"])
    sql("UPDATE claims SET claimed_at='2036-12-01T08:00:00Z', renewed_at='2036-12-01T08:30:00Z'")
    sql("UPDATE claims SET expires_at='2036-12-01T12:00:00Z', ttl_s = 14400")
    sql(
        "INSERT INTO boards(name, last_refresh_at, last_full_at, status) "
        "VALUES ('zeta', '2036-12-01T08:59:00Z', '2036-12-01T08:59:00Z', 'ok')"
    )
    inject("ZZ-1", JUNK["invalid_json"])
    inject("ZZ-2", JUNK["list"])
    out = emit(capsys, config_file(tmp_path), "claims-unreadable", "claims", "claims")
    assert "ZZ-" not in out  # only the count is reported (D-40)


def test_next_claim_passes_over_a_vetoed_candidate(
    tmp_path: Path,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(nextclaim, "_now", lambda: NOW)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    seed_pair()
    live_pair(fakebin)
    flag = hooks / "allow"  # never created: the first candidate stays vetoed
    cfg = cfg_for(tmp_path, single(hooks, VETO_FIRST.replace("FLAG", str(flag))))
    out = emit(capsys, cfg, "next-claim-vetoed", "next", "next", "--claim", "--holder", "agent-1")
    assert "pre_claim_vetoed" in out and len(claim_rows()) == 1 and str(tmp_path) not in out


@pytest.mark.parametrize(
    ("name", "costs", "max_cost", "reason"),
    [
        ("refresh-rerank-max-cost", [0.5], 0.3, "max_cost"),
        ("refresh-rerank-max-cost-unknown", [None], 5, "max_cost_unknown"),
    ],
)
def test_refresh_reports_the_rerank_max_cost_skips(
    name: str,
    costs: list[float | None],
    max_cost: float,
    reason: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fakebin: FakeBins,
    monkeypatch: pytest.MonkeyPatch,
    utc: None,
) -> None:
    rig, cfg = make_rig(tmp_path, capsys, fakebin, monkeypatch, costs, max_cost=max_cost)
    assert rig.go() == ("ok", None)
    cfg.write_text(re.sub(r"goals: .*", "goals: other", cfg.read_text()))
    rig.clock.advance(minutes=5)
    code, out, _ = run(capsys, cfg, "refresh", "--board", "zeta", "--json")
    assert code == 0, out
    body = json.loads(out)
    validate_against("cli/refresh.json", body)
    assert body["rerank"][0]["reason"] == reason
    assert_golden(f"{name}.json", stable(out))


def test_rerank_result(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, utc: None
) -> None:
    Clock(monkeypatch, datetime(2036, 6, 15, 10, 0, tzinfo=UTC))
    seed_three()
    code, out, _ = run(capsys, rerank_config(tmp_path), "rerank", "--json")
    assert code == 0, out
    validate_against("cli/rerank.json", json.loads(out))
    assert_golden("rerank.json", stable(out))
