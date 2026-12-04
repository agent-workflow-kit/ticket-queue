"""Benchmark of the read commands on a large synthetic pool (issue #89), not in ``make verify``.

    python scripts/bench_large_pool.py DIR build [--tickets 20000] [--eligible-every 10]
    python scripts/bench_large_pool.py DIR run [--profile] [--only TEXT] [--tui]

``build`` makes a private store and log in DIR (HOME and the XDG directories are pointed
there; the real ones are never read or written): TICKETS tickets over 4 boards (5% hidden by a
label), 100 claims, 100 skips, 50 pins and a log of 160,000 records in 5 files. ``run`` times each
command in process (CPU time, cold then warm) and with ``--tui`` the view-model functions of the TUI
(snapshot load, detail load, history scan; no Textual). ``--profile`` prints the cProfile top.
The figures depend on the machine: compare runs of the same machine.
"""

from __future__ import annotations

import argparse
import contextlib
import cProfile
import io
import json
import os
import pstats
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

BOARDS = ["b1", "b2", "b3", "b4"]
CONFIG = """\
ticketctl:
  default_site: main
hidden:
  labels: [secret]
boards:
  b1: {source: {query: q1}}
  b2: {source: {query: q2}}
  b3: {source: {query: q3}}
  b4: {source: {query: q4}}
"""
ACTIVE = {"id": 1, "name": "S1", "state": "active", "start": None, "end": None}
COMMANDS = [
    ["list"],
    ["list", "--limit", "1"],
    ["list", "--query", "priority = 'P'", "--limit", "5"],
    ["list", "--board", "b1", "--limit", "1"],
    ["list", "--all", "--limit", "50"],
    ["list", "--skipped", "--limit", "1"],
    ["list", "--skipped"],
    ["list", "--claimed", "--limit", "1"],
    ["list", "--claimed"],
    ["show", "AB-7"],
    ["boards"],
    ["why", "AB-5"],
]


def isolate(root: Path) -> None:
    for name, sub in (("HOME", "home"), ("XDG_CONFIG_HOME", "home/config"),
                      ("XDG_STATE_HOME", "home/state"), ("TMPDIR", "tmp")):  # fmt: skip
        os.environ[name] = str(root / sub)
        (root / sub).mkdir(parents=True, exist_ok=True)


def build(root: Path, tickets: int, eligible_every: int) -> None:
    from tests.fakes import ticket
    from ticket_queue import logs, statedir, ticketstore
    from ticket_queue.hiddenrules import NO_HIDDEN
    from ticket_queue.store import Store

    config = root / "config.yaml"
    config.write_text(CONFIG)
    config.chmod(0o600)
    Store.open().close()
    at = datetime.now(UTC) - timedelta(hours=1)
    stamp = at.strftime("%Y-%m-%dT%H:%M:%SZ")
    later = (at + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with Store.open() as store, store.write() as tx:
        for i in range(1, tickets + 1):
            raw = ticket(
                f"AB-{i}",
                sprints=[ACTIVE] if i % eligible_every == 0 else [],
                created="2020-01-01T00:00:00Z",
                priority={"name": "P", "rank": 1 + i % 5},
                labels=["backend", "secret"] if i % 20 == 0 else ["backend"],
            )
            ticketstore.write_ticket(tx, raw, read_at=at, hidden=NO_HIDDEN, board=BOARDS[i % 4])
        for b in BOARDS:
            tx.conn.execute(
                "INSERT INTO boards(name, last_refresh_at, last_full_at, status) "
                "VALUES (?, ?, ?, 'ok')",
                (b, stamp, stamp),
            )
        for j in range(1, 101):
            key = f"AB-{j * 7}"
            tx.conn.execute(
                "INSERT OR IGNORE INTO claims(site, key, claimed_key, holder, labels_json, "
                "claimed_at, renewed_at, expires_at, ttl_s) "
                "VALUES ('main', ?, ?, 'a', '[]', ?, ?, ?, 7200)",
                (key, key, stamp, stamp, later),
            )
        for j in range(1, 101):
            tx.conn.execute(
                "INSERT OR IGNORE INTO skips(site, key, source, created_at) "
                "VALUES ('main', ?, 'human', ?)",
                (f"AB-{j * 13}", stamp),
            )
        for j in range(1, 51):
            tx.conn.execute(
                "INSERT INTO pins(site, key, pin_position, created_at) VALUES ('main', ?, ?, ?)",
                (f"AB-{j * 11}", j, stamp),
            )
    directory = statedir.state_directory()
    first = logs.LogFile(directory=directory, max_bytes=10 * 1024 * 1024, keep=4).append(
        {"event": "claim", "actor": "human:t", "actor_source": "flag", "decision_ids": [],
         "key": "AB-7", "site": "main", "requested_keys": [], "renewed": False,
         "expires_at": "2026-01-01T00:00:00Z"}
    )  # fmt: skip
    lines = []
    for n in range(1, 160000):
        rec = dict(first, seq=first["seq"] + n, key=f"AB-{(n * 7919) % tickets + 1}")
        lines.append(json.dumps(rec, separators=(",", ":")) + "\n")
    names = ["log.jsonl.4", "log.jsonl.3", "log.jsonl.2", "log.jsonl.1", "log.jsonl"]
    for k, name in enumerate(names):
        part = lines[k * 40000 : (k + 1) * 40000] if k < 4 else lines[4 * 40000 :]
        path = directory / name
        path.write_text("".join(part))
        path.chmod(0o600)
    size = sum(p.stat().st_size for p in directory.glob("log.jsonl*"))
    print(f"built {tickets} tickets, log {size} bytes in {directory}")


def timed(label: str, fn: Callable[[], object], args: argparse.Namespace) -> None:
    if args.only and args.only not in label:
        return
    t0 = time.process_time()
    fn()
    cold = time.process_time() - t0
    t0 = time.process_time()
    fn()
    warm = time.process_time() - t0
    print(f"{label:40s} cold {cold * 1000:9.1f} ms   warm {warm * 1000:9.1f} ms")
    if args.profile:
        pr = cProfile.Profile()
        pr.enable()
        fn()
        pr.disable()
        out = io.StringIO()
        pstats.Stats(pr, stream=out).sort_stats("cumulative").print_stats(15)
        print(out.getvalue())


def run(root: Path, args: argparse.Namespace) -> None:
    from ticket_queue.cli import _context, main

    config = str(root / "config.yaml")

    def cli(argv: list[str]) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--config", config, *argv, "--json"])
        assert code in (0, 22), (argv, code)

    if not args.tui:
        for argv in COMMANDS:
            timed(" ".join(argv), lambda a=argv: cli(a), args)
        return
    from ticket_queue.tui import detail, snapshot

    ctx = _context(["--config", config, "browse"])
    timed("tui snapshot load [all]", lambda: snapshot.load(ctx, snapshot.Request()), args)
    timed("tui snapshot load b1", lambda: snapshot.load(ctx, snapshot.Request(board="b1")), args)
    timed("tui detail load AB-7", lambda: detail.load(ctx, "main:AB-7"), args)
    timed("tui detail history AB-7", lambda: detail.history(ctx.cfg, "main", "AB-7"), args)


def main_() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state_dir", type=Path)
    parser.add_argument("action", choices=["build", "run"])
    parser.add_argument("--tickets", type=int, default=20000)
    parser.add_argument("--eligible-every", type=int, default=10)
    parser.add_argument("--profile", action="store_true")
    parser.add_argument("--only")
    parser.add_argument("--tui", action="store_true")
    args = parser.parse_args()
    root = args.state_dir.resolve()
    isolate(root)
    if args.action == "build":
        build(root, args.tickets, args.eligible_every)
    else:
        run(root, args)


if __name__ == "__main__":
    main_()
