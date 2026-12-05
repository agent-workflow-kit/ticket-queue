"""Golden files for the error envelope, one per distinct error family (issue #44).

``claim-refused.json`` and ``why-hidden.json`` already cover ``refused`` (claimed, hidden). The
others are one representative command each: not_found (10), invalid_argument (2), ambiguous_key
(21), vetoed (11), lower_failed (12, with ``lower_error``), rerank_failed (12, with ``results``)
and ``unavailable`` (12, a damaged store). ``internal`` has no golden (it must not occur).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.claimhelpers import good, live
from tests.cmdhelpers import run
from tests.fakes import FakeBins
from tests.golden import assert_golden
from tests.helpers import validate_against
from tests.manualhelpers import config_file, seed
from tests.preclaimhelpers import VETO, single
from tests.readhelpers import add_claim, seed_ok
from tests.rerankhelpers import config as rerank_config
from tests.test_golden_features import stable
from tests.test_pre_claim import cfg_for
from ticket_queue import statedir


def golden(
    capsys: pytest.CaptureFixture[str],
    cfg: Path | None,
    name: str,
    code: int,
    error: str,
    *argv: str,
    tmp: Path | None = None,
) -> dict[str, object]:
    got, out, _ = run(capsys, cfg, *argv, "--json")
    assert got == code, out
    body = json.loads(out)
    validate_against("cli/error.json", body)
    assert body["error"]["code"] == error
    text = stable(out)
    if tmp is not None:
        text = text.replace(str(tmp), "<TMP>")
    assert_golden(f"{name}.json", text)
    return body  # type: ignore[no-any-return]


def test_not_found(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    golden(capsys, config_file(tmp_path), "error-not-found", 10, "not_found", "show", "AB-9")


def test_invalid_argument_bad_query(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_ok("AB-1")
    body = golden(
        capsys,
        config_file(tmp_path),
        "error-invalid-argument",
        2,
        "invalid_argument",
        "list",
        "--query",
        "title = ",
    )
    assert body["error"]["reason"] == "bad_query"  # type: ignore[index]


def test_ambiguous_key(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed("AB-1", site="main")
    seed("AB-1", site="main2")
    golden(capsys, config_file(tmp_path), "error-ambiguous-key", 21, "ambiguous_key", "pin", "AB-1")


def test_vetoed(tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    seed_ok("AB-1")
    live(fakebin, good("AB-1"))
    cfg = cfg_for(tmp_path, single(hooks, VETO))
    golden(capsys, cfg, "error-vetoed", 11, "vetoed", "claim", "AB-1", "--holder", "agent-1")


def test_lower_failed(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_ok("AB-1")
    add_claim("AB-1", holder="agent-1")
    live(fakebin, key_errors={"AB-1": {"exit": 12, "code": "rate_limited", "reason": None}})
    golden(
        capsys,
        config_file(tmp_path),
        "error-lower-failed",
        12,
        "lower_failed",
        "claim",
        "AB-1",
        "--holder",
        "agent-1",
    )


def test_rerank_failed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from tests.rerankhelpers import seed_three

    cfg = rerank_config(tmp_path)
    (tmp_path / "goals.txt").write_text("g" * 3000)
    (tmp_path / "goals.txt").chmod(0o600)
    cfg.write_text(cfg.read_text().replace("goals: ship the thing", "goals_file: goals.txt"))
    seed_three()
    golden(capsys, cfg, "error-rerank-failed", 12, "rerank_failed", "rerank", tmp=tmp_path)


def test_unavailable_damaged_store(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    directory = statedir.state_directory()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    db = directory / "state.db"
    db.write_bytes(b"this is not a database " * 40)
    db.chmod(0o600)
    golden(
        capsys,
        config_file(tmp_path),
        "error-unavailable",
        12,
        "unavailable",
        "list",
        tmp=directory,
    )
