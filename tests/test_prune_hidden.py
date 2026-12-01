"""A hidden ticket changes no output of ``prune`` or of the sweep (#95; issue #32).

Differential, as in ``test_hidden_side_channel``: the same visible world is built twice in two
private state directories, the second one with hidden tickets in every place prune looks at (a
tombstone nothing keeps, a stored row only the current config hides, hidden claims, pins and
member rows, a re-rank result naming one). The output of ``prune`` (JSON, text, dry run) and the
records of ``log.jsonl`` must be identical.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ticket_queue import ticketstore
from ticket_queue.hiddenrules import HiddenRules
from ticket_queue.store import Store

from .cmdhelpers import run
from .fakes import ticket
from .prunehelpers import (
    CONFIG,
    add_claim,
    add_member,
    add_pin,
    add_rerank,
    age,
    config_file,
    events,
    log_records,
    make_done,
    seed_ok,
    sql,
    stamp,
)

HIDDEN_CONFIG = CONFIG + "hidden:\n  projects: [SECRET]\n"
TS = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def tombstone(key: str, board: str | None = None) -> None:
    with Store.open() as store, store.write() as tx:
        ticketstore.write_ticket(
            tx,
            ticket(key),
            read_at=datetime.now(UTC) - timedelta(days=60),
            hidden=HiddenRules(projects=["SECRET"]),
            board=board,
        )
    age(key, 60)


def build(world: Path, monkeypatch: pytest.MonkeyPatch, *, with_hidden: bool) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(world / "state"))
    seed_ok("AB-1", board=None)
    age("AB-1", 60)  # a visible ticket that goes
    seed_ok("AB-2")
    add_claim("AB-2", ttl=timedelta(minutes=-1))  # a visible lapse
    make_done("AB-3", 9)
    add_claim("AB-3", ttl=timedelta(days=20))  # a visible dead_grace release
    seed_ok("AB-4", board=None)
    age("AB-4", 60)
    add_pin("AB-4", 1)  # a visible retention drop
    add_member("AB-1", "alpha")
    add_rerank("ghost", "h", expires_days=-1)
    if with_hidden:
        tombstone("SECRET-1")  # nothing keeps it
        tombstone("SECRET-2", board="alpha")  # with a member row of an excluded board
        seed_ok("SECRET-3", board=None)  # stored in full, only the config hides it
        age("SECRET-3", 60)
        seed_ok("SECRET-4")
        add_claim("SECRET-4", ttl=timedelta(minutes=-1))  # a hidden lapse
        make_done("SECRET-5", 30)
        add_claim("SECRET-5", ttl=timedelta(days=20))  # a hidden dead claim
        seed_ok("SECRET-6", board=None)
        age("SECRET-6", 60)
        add_pin("SECRET-6", 2)  # a hidden dormant pin past retention
        add_member("SECRET-7", "alpha")  # an orphan hidden member row
        seed_ok("SECRET-8")
        sql(
            "INSERT INTO pins(site, key, pin_position, created_at, expires_at) "
            "VALUES ('main','SECRET-8',3,?,?)",
            stamp(days=1),
            stamp(hours=1),
        )  # a hidden expired pin
        add_rerank("zeta", "hh", expires_days=-1, keys=["SECRET-4"])
        sql("INSERT INTO aliases(site, alias_key, key) VALUES ('main', 'SECRET-9', 'SECRET-1')")
    return config_file(world, HIDDEN_CONFIG)


def sanitized(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: sanitized(v) for k, v in value.items() if k not in ("ts",)}
    if isinstance(value, list):
        return [sanitized(v) for v in value]
    if isinstance(value, str):
        return TS.sub("<ts>", value)
    return value


def outputs(cfg: Path, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, flags in (("dry", ["--dry-run"]), ("real", [])):
        for style in ("--json", "--verbose"):
            code, text, err = run(capsys, cfg, "prune", *flags, style)
            out[f"{name} {style}"] = {"code": code, "out": TS.sub("<ts>", text), "err": err}
    out["log"] = sanitized([dict(r) for r in log_records()])
    return out


def test_hidden_tickets_change_no_prune_output_or_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plain = outputs(build(tmp_path / "a", monkeypatch, with_hidden=False), capsys)
    hidden = outputs(build(tmp_path / "b", monkeypatch, with_hidden=True), capsys)
    for name in plain:
        assert hidden[name] == plain[name], name
    assert json.loads(plain["real --json"]["out"])["removed"]["tickets"] >= 1


def test_the_hidden_world_is_really_cleaned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = build(tmp_path / "b", monkeypatch, with_hidden=True)
    run(capsys, cfg, "prune")
    left = [r[0] for r in sql("SELECT key FROM tickets ORDER BY key")]
    assert not [k for k in left if k.startswith("SECRET") and k not in ("SECRET-4", "SECRET-5")]
    assert sql("SELECT key FROM claims WHERE key LIKE 'SECRET%'") == [("SECRET-5",)]  # not lapsed
    assert [r[0] for r in sql("SELECT key FROM pins")] == []
    assert all("SECRET" not in json.dumps(r) for r in events("release", "pin_dropped", "prune"))
