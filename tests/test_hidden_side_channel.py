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
from tests.helpers import validate_against
from tests.manualhelpers import CONFIG, config_file
from tests.readhelpers import (
    add_claim,
    add_pin,
    add_skip,
    mark_refreshed,
    seed_ok,
    set_account,
    sql,
)
from ticket_queue import boardstate, departures, statedir, ticketstore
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


# --- pin writes (issue #95, round 1) -------------------------------------------------------------

MANUAL_CONFIG = CONFIG + "hidden:\n  projects: [SECRET]\n  labels: [secret]\n"
KINDS = ["tombstone", "config"]


def store_hidden(kind: str, key: str, *, site: str = "main", board: str | None = "zeta") -> None:
    """A hidden row: a tombstone, or a full row that only the current config hides (unswept)."""
    over: dict[str, Any] = {"labels": ["secret"]} if not key.startswith("SECRET") else {}
    if kind == "tombstone":
        raw = ticket(key, site=site, **over)
        with Store.open() as store, store.write() as tx:
            ticketstore.write_ticket(
                tx,
                raw,
                read_at=datetime.now(UTC) - timedelta(hours=1),
                hidden=HiddenRules(projects=["SECRET"], labels=["secret"]),
                board=board,
            )
    else:
        seed_ok(key, site=site, board=board, **over)


def log_records() -> list[Any]:
    log = statedir.state_directory() / "log.jsonl"
    return sanitize([json.loads(x) for x in log.read_text().splitlines()]) if log.exists() else []


def run_all(
    cfg: Path, capsys: pytest.CaptureFixture[str], steps: list[tuple[str, ...]]
) -> list[Any]:
    out: list[Any] = []
    for argv in steps:
        code, text, err = run(capsys, cfg, *argv, "--json")
        out.append(
            {
                "argv": argv,
                "code": code,
                "out": sanitize(json.loads(text)) if text.strip() else None,
                "err": TS.sub("<ts>", err),
            }
        )
    out.append(log_records())
    return out


PIN_STEPS: list[tuple[str, ...]] = [
    ("pin", "AB-1"),
    ("pin", "AB-2", "--top"),
    ("pin", "AB-2", "--top"),
    ("pin", "AB-4", "--top", "--dry-run"),
    ("move", "AB-1", "--to", "1"),
    ("move", "AB-1", "--to", "1"),
    ("move", "AB-4", "--to", "1"),
    ("move", "AB-4", "--after", "AB-1"),
    ("move", "AB-2", "--before", "AB-4"),
    ("move", "AB-2", "--to", "9"),
    ("move", "AB-3", "--to", "2"),
    ("unpin", "AB-1"),
    ("unpin", "AB-1"),
    ("pin", "AB-4", "--top"),
]


def pin_world(world: Path, monkeypatch: pytest.MonkeyPatch, kind: str, slot: int | None) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(world / "state"))
    set_account("acct-me")
    for k in ("AB-1", "AB-2", "AB-3", "AB-4"):
        seed_ok(k)
    add_pin("AB-4", 1)
    if slot is not None:
        store_hidden(kind, "SECRET-3")
        sql("UPDATE pins SET pin_position = pin_position + 1 WHERE pin_position >= ?", slot)
        add_pin("SECRET-3", slot)
    mark_refreshed("zeta")
    return config_file(world, MANUAL_CONFIG)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("slot", [1, 2, 3, 5])
def test_a_hidden_pin_changes_no_pin_move_or_unpin_output(
    kind: str,
    slot: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plain = run_all(pin_world(tmp_path / "a", monkeypatch, kind, None), capsys, PIN_STEPS)
    hidden = run_all(pin_world(tmp_path / "b", monkeypatch, kind, slot), capsys, PIN_STEPS)
    found = differences(plain, hidden)
    assert not found, "\n".join(found)


ANCHOR_STEPS: list[tuple[str, ...]] = [
    ("unpin", "SECRET-3"),
    ("unskip", "SECRET-3"),
    ("move", "AB-4", "--before", "SECRET-3"),
    ("move", "AB-4", "--after", "SECRET-3"),
]


def anchor_world(world: Path, monkeypatch: pytest.MonkeyPatch, kind: str, stored: bool) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(world / "state"))
    set_account("acct-me")
    seed_ok("AB-4")
    add_pin("AB-4", 1)
    store_hidden(kind, "SECRET-3")
    if stored:
        add_pin("SECRET-3", 2)
        add_skip("SECRET-3")
    mark_refreshed("zeta")
    return config_file(world, MANUAL_CONFIG)


@pytest.mark.parametrize("kind", KINDS)
def test_unpin_unskip_and_move_anchor_refuse_a_hidden_key_pinned_or_not(
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plain = run_all(anchor_world(tmp_path / "a", monkeypatch, kind, False), capsys, ANCHOR_STEPS)
    stored = run_all(anchor_world(tmp_path / "b", monkeypatch, kind, True), capsys, ANCHOR_STEPS)
    found = differences(plain, stored)
    assert not found, "\n".join(found)
    assert [step["code"] for step in plain[:-1]] == [20, 20, 20, 20]


def test_a_hidden_pin_takes_no_printed_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = pin_world(tmp_path, monkeypatch, "config", 1)  # stored: SECRET-3 at 1, AB-4 at 2
    code, text, _ = run(capsys, cfg, "pin", "AB-1", "--json")
    body = json.loads(text)
    assert code == 0
    assert body["pin"]["pin_position"] == 2
    assert [p["key"] for p in body["pins"]] == ["AB-4", "AB-1"]
    validate_against("cli/pin.json", body)
    _, text, _ = run(capsys, cfg, "move", "AB-1", "--to", "1", "--json")
    validate_against("cli/move.json", json.loads(text))
    _, text, _ = run(capsys, cfg, "unpin", "AB-1", "--json")
    validate_against("cli/unpin.json", json.loads(text))


@pytest.mark.parametrize("kind", KINDS)
def test_an_expired_hidden_pin_is_not_named_in_the_log(
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = pin_world(tmp_path, monkeypatch, kind, 1)
    sql(
        "UPDATE pins SET expires_at = ? WHERE key = 'SECRET-3'",
        (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    run(capsys, cfg, "pin", "AB-1", "--json")
    assert "SECRET-3" not in json.dumps(log_records())
    assert sql("SELECT 1 FROM pins WHERE key = 'SECRET-3'") == []  # still dropped


# --- ambiguity (issue #95, round 1) --------------------------------------------------------------

AMBIGUOUS_STEPS: list[tuple[str, ...]] = [
    ("pin", "AB-7"),
    ("move", "AB-4", "--after", "AB-7"),
    ("move", "AB-7", "--top"),
    ("skip", "AB-7", "--for", "1h"),
    ("unskip", "AB-7"),
    ("unpin", "AB-7"),
    ("unpin", "AB-7"),
]


def ambiguity_world(
    world: Path, monkeypatch: pytest.MonkeyPatch, kind: str, *, with_hidden: bool
) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(world / "state"))
    set_account("acct-me")
    for k in ("AB-4", "AB-7"):
        seed_ok(k)
    add_pin("AB-4", 1)
    if with_hidden:
        store_hidden(kind, "AB-7", site="other", board=None)
        add_pin("AB-7", 2, site="other")
        add_skip("AB-7", site="other")
    mark_refreshed("zeta")
    return config_file(world, MANUAL_CONFIG)


@pytest.mark.parametrize("kind", KINDS)
def test_a_hidden_twin_on_another_site_makes_no_key_ambiguous(
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = ambiguity_world(tmp_path / "a", monkeypatch, kind, with_hidden=False)
    plain = run_all(cfg, capsys, AMBIGUOUS_STEPS)
    cfg = ambiguity_world(tmp_path / "b", monkeypatch, kind, with_hidden=True)
    hidden = run_all(cfg, capsys, AMBIGUOUS_STEPS)
    found = differences(plain, hidden)
    assert not found, "\n".join(found)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    "argv",
    [
        ("pin", "SECRET-5"),
        ("move", "SECRET-5", "--top"),
        ("unpin", "SECRET-5"),
        ("skip", "SECRET-5"),
        ("unskip", "SECRET-5"),
        ("move", "AB-4", "--after", "SECRET-5"),
    ],
)
def test_a_key_hidden_on_every_site_is_refused_not_ambiguous(
    kind: str,
    argv: tuple[str, ...],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    seed_ok("AB-4")
    add_pin("AB-4", 1)
    for site in ("main", "other"):
        store_hidden(kind, "SECRET-5", site=site)
        add_pin("SECRET-5", 2 if site == "main" else 3, site=site)
        add_skip("SECRET-5", site=site)
    cfg = config_file(tmp_path, MANUAL_CONFIG)
    code, text, _ = run(capsys, cfg, *argv, "--json")
    body = json.loads(text)
    assert code == 20
    assert body["error"]["reason"] == "hidden"
    assert "candidates" not in json.dumps(body)


# --- refresh counters (issue #95, round 1) -------------------------------------------------------

TWO_BOARDS = """\
ticketctl:
  default_site: main
boards:
  main:
    source: {projects: [APP]}
    rules: {sprint: false}
  side:
    source: {projects: [SIDE, SECRET]}
    rules: {sprint: false}
hidden:
  projects: [SECRET]
"""


def departures_world(
    world: Path,
    monkeypatch: pytest.MonkeyPatch,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    *,
    with_hidden: bool,
) -> list[Any]:
    monkeypatch.setenv("XDG_STATE_HOME", str(world / "state"))
    world.mkdir(parents=True, exist_ok=True)
    cfg = write_config(world, TWO_BOARDS)
    account = {"account_id": "acct-me", "display_name": "Me"}
    visible = [ticket("APP-1"), ticket("SIDE-1")]
    extra = [ticket("SECRET-1")] if with_hidden else []
    if with_hidden and kind == "config":
        seed_ok("SECRET-1", board="side")  # a full row that only the config hides
    steps = [
        (visible, ("refresh", "--board", "main")),
        ([*visible, *extra], ("refresh", "--board", "side")),
        ([*visible, *extra], ("refresh", "--board", "side", "--dry-run")),
        ([*visible, *extra], ("refresh", "--board", "side")),
        ([*visible, *extra], ("refresh",)),
        ([*visible, *extra], ("boards",)),
    ]
    results: list[Any] = []
    for i, (tickets, argv) in enumerate(steps):
        if i == 2 and with_hidden:
            add_claim("SECRET-1")  # claimed, so re-read, but in no count
        fakebin.scenario("ticketctl", tickets=tickets, account=account)
        code, text, err = run(capsys, cfg, *argv, "--json")
        results.append(
            {
                "code": code,
                "out": sanitize(json.loads(text)) if text.strip() else None,
                "err": TS.sub("<ts>", err),
            }
        )
    results.append(log_records())
    return results


@pytest.mark.parametrize("kind", KINDS)
def test_a_hidden_claimed_ticket_changes_no_departure_counter(
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fakebin: FakeBins,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plain = departures_world(tmp_path / "a", monkeypatch, fakebin, capsys, kind, with_hidden=False)
    hidden = departures_world(tmp_path / "b", monkeypatch, fakebin, capsys, kind, with_hidden=True)
    found = differences(plain, hidden)
    assert not found, "\n".join(found)


@pytest.mark.parametrize("kind", KINDS)
def test_a_hidden_unchecked_re_read_is_in_no_count(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    store_hidden(kind, "SECRET-1")
    seed_ok("APP-1")
    unchecked = (("main", "SECRET-1"), ("main", "APP-1"))
    result = departures.DepartureResult(unchecked=3, unchecked_keys=unchecked)  # 1 invalid key
    with Store.open() as store, store.write() as tx:
        applied = departures.apply(tx, result, hidden=HiddenRules(projects=["SECRET"]))
    assert (applied.checked, applied.unchecked) == (0, 2)


def test_a_gone_key_a_hidden_moved_ticket_landed_on_is_not_marked_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    seed_ok("APP-1")
    now = datetime.now(UTC)
    moved = departures.RereadTicket("main", "APP-1", ticket("SECRET-9"), now, requested_key="APP-1")
    result = departures.DepartureResult(
        tickets=(moved,), gone=(departures.GoneKey("main", "SECRET-9", now),)
    )
    marked: list[tuple[str, str]] = []
    monkeypatch.setattr(
        ticketstore, "mark_gone", lambda tx, site, key, **kw: marked.append((site, key))
    )
    with Store.open() as store, store.write() as tx:
        applied = departures.apply(tx, result, hidden=HiddenRules(projects=["SECRET"]))
    assert marked == []
    assert (applied.checked, applied.unchecked) == (0, 0)


def test_a_corrupt_member_row_degrades_estimate_ambiguous_to_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    seed_ok("AB-1", incomplete=["estimate"])
    seed_ok("AB-2", incomplete=["estimate"])
    with Store.open() as store, store.read() as conn:
        assert boardstate.estimate_ambiguous(conn, "zeta")
    sql("UPDATE tickets SET ticket_json = 'not json' WHERE key = 'AB-2'")
    with Store.open() as store, store.read() as conn:
        assert not boardstate.estimate_ambiguous(conn, "zeta")
