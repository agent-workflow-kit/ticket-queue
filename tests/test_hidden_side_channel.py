"""A hidden ticket changes no output of any read command (#95).

Differential: the same visible world is built twice in two private state directories, once with
hidden tickets in the pool (a tombstone and a stored row that only the current config hides) and
once without; every command's sanitized JSON must be identical.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.cmdhelpers import run, write_config
from tests.fakes import FakeBins, ticket
from tests.manualhelpers import CONFIG, config_file
from tests.readhelpers import add_claim, add_pin, add_skip, mark_refreshed, seed_ok, set_account
from ticket_queue import statedir, ticketstore
from ticket_queue.hiddenrules import HiddenRules
from ticket_queue.store import Store

HIDDEN_CONFIG = CONFIG + "hidden:\n  projects: [SECRET]\n"
TS = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")

COMMANDS: list[tuple[str, ...]] = [
    ("list",),
    ("list", "--all"),
    ("list", "--board", "zeta"),
    ("list", "--claimed"),
    ("list", "--skipped"),
    ("boards",),
    ("claims",),
    ("claims", "--board", "zeta"),
    ("next",),
    ("show", "AB-1"),
    ("why", "AB-1"),
    ("why", "AB-3"),
]


def tombstone(key: str, board: str = "zeta") -> None:
    raw = ticket(key)
    with Store.open() as store, store.write() as tx:
        ticketstore.write_ticket(
            tx,
            raw,
            read_at=datetime.now(UTC) - timedelta(hours=1),
            hidden=HiddenRules(projects=["SECRET"]),
            board=board,
        )


def build(world: Path, monkeypatch: pytest.MonkeyPatch, *, with_hidden: bool) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(world / "state"))
    set_account("acct-me")
    for k in ("AB-1", "AB-2", "AB-3", "AB-4"):
        seed_ok(k)
    seed_ok("AB-5", board="mid", incomplete=["estimate"])
    add_claim("AB-2")
    add_skip("AB-3")
    if with_hidden:
        seed_ok("SECRET-3")  # stored in full: only the current config hides it
        add_pin("SECRET-3", 1)  # a hidden ticket's pin keeps its slot but is not counted
        add_pin("AB-4", 2)
    else:
        add_pin("AB-4", 1)
    if with_hidden:
        tombstone("SECRET-1")
        tombstone("SECRET-2", board="mid")
        seed_ok("SECRET-4", board="mid")
    mark_refreshed("zeta")
    mark_refreshed("mid")
    return config_file(world, HIDDEN_CONFIG)


def sanitize(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: sanitize(v) for k, v in value.items() if not k.endswith(("_s", "_ms"))}
    if isinstance(value, list):
        return [sanitize(v) for v in value]
    if isinstance(value, str):
        return TS.sub("<ts>", value)
    return value


def differences(a: Any, b: Any, path: str = "") -> list[str]:
    """The JSON paths where two documents differ (so a failure names the leaking field)."""
    if isinstance(a, dict) and isinstance(b, dict):
        out: list[str] = []
        for k in sorted(a.keys() | b.keys()):
            if k not in a or k not in b:
                out.append(f"{path}/{k}: only in one")
            else:
                out += differences(a[k], b[k], f"{path}/{k}")
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [
            d
            for i, (x, y) in enumerate(zip(a, b, strict=True))
            for d in differences(x, y, f"{path}[{i}]")
        ]
    return [] if a == b else [f"{path}: {a!r} != {b!r}"]


def outputs(cfg: Path, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for argv in COMMANDS:
        code, text, err = run(capsys, cfg, *argv, "--json")
        out[" ".join(argv)] = {
            "code": code,
            "out": sanitize(json.loads(text)) if text.strip() else None,
            "err": TS.sub("<ts>", err),
        }
    return out


def test_hidden_tickets_in_the_pool_change_no_read_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plain = outputs(build(tmp_path / "a", monkeypatch, with_hidden=False), capsys)
    hidden = outputs(build(tmp_path / "b", monkeypatch, with_hidden=True), capsys)
    assert hidden.keys() == plain.keys()
    found = differences(plain, hidden)
    assert not found, "\n".join(found)


def test_pool_counts_the_visible_members_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = build(tmp_path / "c", monkeypatch, with_hidden=True)
    _, text, _ = run(capsys, cfg, "boards", "--json")
    pools = {b["board"]: b.get("pool") for b in json.loads(text)["boards"]}
    assert pools["zeta"] == 4
    assert pools["mid"] == 1


REFRESH_CONFIG = """\
ticketctl:
  default_site: main
boards:
  main:
    source: {projects: [APP, SECRET]}
    rules: {sprint: false}
hidden:
  projects: [SECRET]
"""


def refresh_world(
    world: Path,
    monkeypatch: pytest.MonkeyPatch,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    *,
    with_hidden: bool,
) -> list[Any]:
    monkeypatch.setenv("XDG_STATE_HOME", str(world / "state"))
    world.mkdir(parents=True, exist_ok=True)
    cfg = write_config(world, REFRESH_CONFIG)
    extra = [ticket("SECRET-1")] if with_hidden else []
    account = {"account_id": "acct-me", "display_name": "Me"}
    steps = [
        ([ticket("APP-1"), ticket("APP-2"), *extra], ("refresh", "--dry-run")),
        ([ticket("APP-1"), ticket("APP-2"), *extra], ("refresh",)),
        ([ticket("APP-1"), ticket("APP-2"), *extra], ("refresh", "--full")),
        ([ticket("APP-1")], ("refresh", "--full")),  # the hidden member leaves the pool
        ([ticket("APP-1")], ("boards",)),
        ([ticket("APP-1")], ("list", "--all")),
    ]
    results: list[Any] = []
    for i, (tickets, argv) in enumerate(steps):
        if i == 2 and with_hidden:
            add_pin("SECRET-1", 1)  # a hidden pinned ticket is no re-read and no count
        fakebin.scenario("ticketctl", tickets=tickets, account=account)
        code, text, err = run(capsys, cfg, *argv, "--json")
        results.append(
            {
                "code": code,
                "out": sanitize(json.loads(text)) if text.strip() else None,
                "err": TS.sub("<ts>", err),
            }
        )
    log = statedir.state_directory() / "log.jsonl"
    records = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    results.append(sanitize(records))
    return results


def test_hidden_tickets_in_a_fetch_change_no_refresh_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plain = refresh_world(tmp_path / "a", monkeypatch, fakebin, capsys, with_hidden=False)
    hidden = refresh_world(tmp_path / "b", monkeypatch, fakebin, capsys, with_hidden=True)
    found = differences(plain, hidden)
    assert not found, "\n".join(found)
