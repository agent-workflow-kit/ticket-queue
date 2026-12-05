"""Command-line entry point for ticket-queue.

The frame of the whole command surface: one parser per command of docs/interface.md (Commands),
the global flags, flag-combination rules, the exit-code table and the error envelope. Commands are
implemented by later issues; each is a handler in ``HANDLERS`` that takes a ``Context`` and returns
an ``Outcome`` or raises ``TqError``. Until its owner lands, a command's handler exits 12
``not_implemented``.

Structural checks live here (required groups, integer bounds, flag combinations). Identifier and
duration grammars are ``grammars.py`` functions used as argparse ``type=`` functions, so a bad
value exits 2 ``invalid_argument`` before any handler runs (the actor grammar is in ``identity``).
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import signal
import sys
import traceback
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, NoReturn

from . import __version__, cron, grammars, identity, logs, render
from .config import Config, load_config, validate_config
from .exitcodes import (
    EXIT_NO_CANDIDATE,
    EXIT_OK,
    EXIT_SIGHUP,
    EXIT_SIGINT,
    EXIT_SIGTERM,
    TqError,
    envelope,
    safe_message,
)

PROG = "ticket-queue"
DESCRIPTION = 'Answers "which ticket should I do next?" with filters, scoring and claims.'

LIMIT_MIN, LIMIT_MAX, LIMIT_DEFAULT = 1, 1000, 50


@dataclass(frozen=True)
class Context:
    """What a handler receives: the command, its parsed arguments and the resolved globals."""

    command: str
    args: argparse.Namespace
    json: bool
    config: str | None
    site: str | None
    verbose: bool
    quiet: bool
    yes: bool  # accepted and ignored: no command asks for confirmation
    dry_run: bool
    actor: str
    actor_source: str  # flag | default (tui and system are set by the code that causes them)
    cfg: Config  # the validated configuration (file, drop-ins and environment)
    decision_ids: list[str] = field(default_factory=list)


@dataclass
class Outcome:
    """A handler's result: exit 0, 12 (partial) or 22 (``next`` found nothing) with its output."""

    exit_code: int = EXIT_OK
    data: dict[str, Any] | None = None  # printed with --json
    text: str = ""  # printed without --json
    notes: list[str] = field(default_factory=list)  # non-error stderr lines (not with --quiet)
    # Lines (newline included) written to stdout as they are produced, whatever --json and --quiet
    # say: data, not a report. Only a command that prints JSON lines (export) sets it; text alone
    # follows the one-object rule.
    stream: Iterator[str] | None = None
    # stderr lines printed even with --quiet (refresh: a board failure that fires post-refresh)
    alerts: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.exit_code not in (EXIT_OK, 12, EXIT_NO_CANDIDATE):
            raise ValueError(f"an Outcome exits 0, 12 or 22, not {self.exit_code}")


Handler = Callable[[Context], Outcome]


# --- parsing -------------------------------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    """An argparse parser whose failures raise ``TqError`` instead of printing and exiting."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(**kwargs)

    def error(self, message: str) -> NoReturn:
        prefix = "" if self.prog == PROG else f"{self.prog}: "
        raise TqError("invalid_argument", f"{prefix}{message}")


def _int_range(low: int, high: int | None, what: str) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        try:
            value = int(raw, 10) if raw.isascii() and raw.lstrip("-").isdigit() else None
        except ValueError:
            value = None
        if value is None or value < low or (high is not None and value > high):
            bound = f"{low} to {high}" if high is not None else f"{low} or more"
            raise argparse.ArgumentTypeError(f"{what} must be an integer, {bound}")
        return value

    return parse


def _grammar(check: Callable[[str, str], str], what: str) -> Callable[[str], str]:
    """A ``grammars`` function as a ``type=`` function; it raises ``TqError`` (exit 2) itself."""

    def parse(raw: str) -> str:
        return check(raw, what)

    return parse


_SITE = _grammar(grammars.site_name, "--site")
_BOARD = _grammar(grammars.board_name, "--board")
_HOLDER = _grammar(grammars.holder, "--holder")
_LABEL = _grammar(grammars.label, "--label")
_DECISION_ID = _grammar(grammars.decision_id, "--decision-id")
_TICKET = _grammar(grammars.ticket_arg, "a ticket")
_TTL = _grammar(grammars.ttl, "--ttl")
_EXPIRES = _grammar(grammars.duration_flag, "--expires")
_FOR = _grammar(grammars.duration_flag, "--for")
_CRON_INTERVAL = _grammar(grammars.cron_interval, "--interval")
_BROWSE_INTERVAL = _grammar(grammars.interval_flag, "--interval")


def _add_globals(p: argparse.ArgumentParser, suffix: str) -> None:
    """The global flags. ``suffix`` keeps a flag given before and after the command apart.

    Each parser level has its own suffix (``""``, ``_cron``, ``_sub``) so a default of an inner
    parser never overwrites a value given at an outer one; ``_merge_globals`` merges the levels.
    """
    s = suffix
    p.add_argument("--json", dest=f"json{s}", action="store_true", help="machine-readable JSON")
    p.add_argument("--config", dest=f"config{s}", metavar="PATH", help="config file")
    p.add_argument(
        "--site", dest=f"site{s}", metavar="NAME", type=_SITE, help="select a ticketctl site"
    )
    p.add_argument("--verbose", dest=f"verbose{s}", action="store_true", help="more detail")
    p.add_argument("--quiet", dest=f"quiet{s}", action="store_true", help="no output on success")
    p.add_argument("--yes", dest=f"yes{s}", action="store_true", help="accepted and ignored")
    p.add_argument("--actor", dest=f"actor{s}", metavar="ACTOR", help="advisory actor")
    p.add_argument(
        "--decision-id",
        dest=f"decision_id{s}",
        action="append",
        default=[],
        metavar="ID",
        type=_DECISION_ID,
        help="decision id, repeatable",
    )
    p.add_argument(
        "--dry-run", dest=f"dry_run{s}", action="store_true", help="report, change nothing"
    )


def _add_board(p: argparse.ArgumentParser) -> None:
    p.add_argument("--board", metavar="B", type=_BOARD, help="one board")


def _add_query(p: argparse.ArgumentParser) -> None:
    g = p.add_mutually_exclusive_group()
    g.add_argument("--query", metavar="Q", help="query text")
    g.add_argument("--query-file", metavar="F", help="query from a file, or - for stdin")
    p.add_argument("--default-query", action="store_true", help="apply browse.query")


def _add_claim_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--holder", metavar="H", type=_HOLDER, help="claim holder")
    p.add_argument("--ttl", metavar="D", type=_TTL, help="claim time to live")
    p.add_argument(
        "--label", action="append", default=[], metavar="k=v", type=_LABEL, help="claim label"
    )


def _key(p: argparse.ArgumentParser) -> None:
    p.add_argument("key", metavar="KEY", type=_TICKET, help="KEY or <site>:KEY")


def _args_refresh(p: argparse.ArgumentParser) -> None:
    _add_board(p)
    p.add_argument("--full", action="store_true", help="full rebuild")
    p.add_argument("--rerank", action="store_true", help="run the re-rank after the refresh")


def _args_list(p: argparse.ArgumentParser) -> None:
    _add_board(p)
    p.add_argument("--all", action="store_true", help="every ticket of the pools")
    p.add_argument("--skipped", action="store_true", help="skipped tickets")
    p.add_argument("--claimed", action="store_true", help="claimed tickets")
    _add_query(p)
    p.add_argument(
        "--limit",
        type=_int_range(LIMIT_MIN, LIMIT_MAX, "--limit"),
        default=LIMIT_DEFAULT,
        metavar="N",
        help=f"{LIMIT_MIN} to {LIMIT_MAX}",
    )


def _args_next(p: argparse.ArgumentParser) -> None:
    _add_board(p)
    p.add_argument(
        "--claim",
        action="store_true",
        help="claim the ticket (a pre-claim hook may pass candidates over)",
    )
    _add_claim_options(p)
    _add_query(p)
    p.add_argument("--refresh", action="store_true", help="refresh stale boards first")


class _KeyList(argparse.Action):
    """``KEY...``: the list in ``keys``, the first key in ``key`` (a single-key reader's view)."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        namespace.keys = list(values)
        setattr(namespace, self.dest, values[0])


def _args_claim(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "key",
        metavar="KEY",
        nargs="+",
        action=_KeyList,
        type=_TICKET,
        help="KEY or <site>:KEY; several KEYs (adjacent, at most 100 distinct) need --renew",
    )
    _add_claim_options(p)
    p.add_argument("--renew", action="store_true", help="renew only (several KEYs: each its own)")


def _args_release(p: argparse.ArgumentParser) -> None:
    _key(p)
    p.add_argument("--failed", action="store_true", help="count a failure")
    p.add_argument("--holder", metavar="H", type=_HOLDER, help="claim holder")
    p.add_argument("--force", action="store_true", help="human only: override the holder")


def _args_claims(p: argparse.ArgumentParser) -> None:
    p.add_argument("--holder", metavar="H", type=_HOLDER, help="claim holder")
    p.add_argument(
        "--label", action="append", default=[], metavar="k=v", type=_LABEL, help="claim label"
    )
    _add_board(p)


def _args_pin(p: argparse.ArgumentParser) -> None:
    _key(p)
    p.add_argument("--top", action="store_true", help="put it first")
    p.add_argument("--expires", metavar="D", type=_EXPIRES, help="expire after a duration")


def _args_move(p: argparse.ArgumentParser) -> None:
    _key(p)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--to", type=_int_range(1, None, "--to"), metavar="N", help="1-based position")
    g.add_argument("--top", action="store_true", help="first")
    g.add_argument("--before", metavar="KEY", type=_TICKET, help="before a pinned ticket")
    g.add_argument("--after", metavar="KEY", type=_TICKET, help="after a pinned ticket")


def _args_skip(p: argparse.ArgumentParser) -> None:
    _key(p)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--for", dest="for_", metavar="D", type=_FOR, help="skip for a duration")
    g.add_argument("--until", metavar="T", help="skip until an RFC 3339 instant")
    p.add_argument("--reason-file", metavar="F", help="reason text from a file, or - for stdin")


def _args_rerank(p: argparse.ArgumentParser) -> None:
    _add_board(p)


def _args_validate(p: argparse.ArgumentParser) -> None:
    p.add_argument("--probe", action="store_true", help="also make one real re-rank call")


def _args_cron(p: argparse.ArgumentParser) -> None:
    p.add_argument("--interval", metavar="D", type=_CRON_INTERVAL, help="schedule interval")


def _args_export(p: argparse.ArgumentParser) -> None:
    p.add_argument("--since", metavar="T", help="records since an instant")
    p.add_argument(
        "--after-seq",
        type=_int_range(0, logs.MAX_SEQ, "--after-seq"),
        metavar="N",
        help="after a seq",
    )


def _args_browse(p: argparse.ArgumentParser) -> None:
    p.add_argument("--focus", metavar="KEY", type=_TICKET, help="focus a ticket")
    _add_board(p)
    # The grammar is checked here; ``tui.options`` owns the bounds (0, or 5s to 1d).
    p.add_argument("--interval", metavar="D", type=_BROWSE_INTERVAL, help="refresh interval")
    p.add_argument("--result-file", metavar="PATH", help="write the result here")


def _args_none(p: argparse.ArgumentParser) -> None:
    pass


@dataclass(frozen=True)
class CommandSpec:
    key: str  # "refresh", "cron install"
    summary: str
    add_args: Callable[[argparse.ArgumentParser], None]
    owner: int  # the issue that implements it (the not-implemented seam)


# The command surface of docs/interface.md (Commands). A test compares these keys with that table.
SPECS: tuple[CommandSpec, ...] = (
    CommandSpec("refresh", "read each board's pool through ticketctl", _args_refresh, 21),
    CommandSpec("list", "print candidates in order", _args_list, 23),
    CommandSpec("show", "print one stored ticket", _key, 23),
    CommandSpec("why", "explain a ticket's score and verdicts", _key, 24),
    CommandSpec("next", "print the top eligible ticket, optionally claiming it", _args_next, 24),
    CommandSpec(
        "claim",
        "reserve a ticket or renew a claim (exit 11: a pre-claim hook vetoed)",
        _args_claim,
        25,
    ),
    CommandSpec("release", "end a claim", _args_release, 26),
    CommandSpec("claims", "list live claims", _args_claims, 29),
    CommandSpec("pin", "append a ticket to the pin list", _args_pin, 28),
    CommandSpec("unpin", "remove a pin", _key, 28),
    CommandSpec("move", "reorder within the pin list", _args_move, 28),
    CommandSpec("skip", "remove a ticket from candidates", _args_skip, 28),
    CommandSpec("unskip", "end a skip", _key, 28),
    CommandSpec("rerank", "run the model re-rank", _args_rerank, 34),
    CommandSpec("boards", "list the configured boards", _args_none, 10),
    CommandSpec(
        "validate", "check config, plugin, sibling tools and stored rows", _args_validate, 10
    ),
    CommandSpec("cron install", "install the crontab block", _args_cron, 31),
    CommandSpec("cron uninstall", "remove the crontab block", _args_cron, 31),
    CommandSpec("export", "print log.jsonl records", _args_export, 9),
    CommandSpec("prune", "remove old records", _args_none, 32),
    CommandSpec("browse", "terminal UI", _args_browse, 39),
)

# Commands that change local state and so take --dry-run (interface: Commands). ``next`` takes it
# only with --claim.
DRY_RUN_COMMANDS = frozenset(
    {
        "refresh",
        "claim",
        "release",
        "pin",
        "unpin",
        "move",
        "skip",
        "unskip",
        "rerank",
        "prune",
        "next",
        "cron install",
        "cron uninstall",
    }
)


def _not_implemented(spec: CommandSpec) -> Handler:
    def handler(ctx: Context) -> Outcome:
        # The owner issue replaces this handler in HANDLERS with the real command.
        raise TqError(
            "not_implemented",
            f"{PROG} {spec.key} is not implemented yet (tracked by issue #{spec.owner})",
            details={"command": spec.key, "issue": spec.owner},
        )

    return handler


def _lazy(module: str, name: str) -> Handler:
    """A handler living in ``ticket_queue.<module>``, imported at the first call.

    Command modules import ``Context`` and ``Outcome`` from here, so this module cannot import
    them at load time (a cycle); the owner issue of a command registers it below by name.
    """

    def handler(ctx: Context) -> Outcome:
        found: Handler = getattr(importlib.import_module(f"{__package__}.{module}"), name)
        return found(ctx)

    return handler


def _export(ctx: Context) -> Outcome:
    """``export``: JSON lines of the log (exempt from the one-object rule, so also with --json)."""
    since = None if ctx.args.since is None else logs.parse_since(ctx.args.since)
    log = logs.LogFile.from_config(ctx.cfg)
    skipped: list[str] = []
    lines = logs.export_lines(log, since=since, after_seq=ctx.args.after_seq, skipped=skipped)
    notes = [f"skipped {name}: it is not a private regular file (mode 0600)" for name in skipped]
    return Outcome(notes=notes, stream=lines)


HANDLERS: dict[str, Handler] = {spec.key: _not_implemented(spec) for spec in SPECS}
HANDLERS["export"] = _export
HANDLERS["boards"] = _lazy("cmd_boards", "boards")
HANDLERS["validate"] = _lazy("cmd_validate", "validate")
HANDLERS["refresh"] = _lazy("cmd_refresh", "refresh")
HANDLERS["list"] = _lazy("cmd_list", "list_")
HANDLERS["show"] = _lazy("cmd_show", "show")
HANDLERS["why"] = _lazy("cmd_why", "why")
HANDLERS["next"] = _lazy("cmd_next", "next_")
HANDLERS["claim"] = _lazy("cmd_claim", "claim")
HANDLERS["release"] = _lazy("cmd_release", "release")
HANDLERS["claims"] = _lazy("cmd_claims", "claims")
HANDLERS["prune"] = _lazy("cmd_prune", "prune")
HANDLERS["rerank"] = _lazy("cmd_rerank", "rerank")
HANDLERS["browse"] = _lazy("cmd_browse", "browse")
for _name in ("pin", "unpin", "move", "skip", "unskip"):
    HANDLERS[_name] = _lazy("manual", _name)


def _cron_install(ctx: Context) -> Outcome:
    result = cron.install(ctx.args.interval, ctx.cfg.cron.env_file, dry_run=ctx.dry_run)
    return Outcome(data=result.data(), text=result.text())


def _cron_uninstall(ctx: Context) -> Outcome:
    result = cron.uninstall(dry_run=ctx.dry_run)
    return Outcome(data=result.data(), text=result.text())


HANDLERS["cron install"] = _cron_install
HANDLERS["cron uninstall"] = _cron_uninstall


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog=PROG, description=DESCRIPTION)
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    _add_globals(parser, "")
    sub = parser.add_subparsers(dest="command", metavar="<command>", parser_class=_Parser)
    cron: Any = None
    for spec in SPECS:
        name, _, action = spec.key.partition(" ")
        if action:
            if cron is None:
                cron_parser = sub.add_parser("cron", help="manage the crontab block")
                _add_globals(cron_parser, "_cron")
                cron = cron_parser.add_subparsers(
                    dest="cron_action", metavar="install|uninstall", required=True
                )
            p = cron.add_parser(action, help=spec.summary)
        else:
            p = sub.add_parser(name, help=spec.summary)
        _add_globals(p, "_sub")
        spec.add_args(p)
    return parser


def _command_key(args: argparse.Namespace) -> str:
    if args.command == "cron":
        return f"cron {args.cron_action}"
    return str(args.command)


_LEVELS = ("", "_cron", "_sub")  # the parser levels of _add_globals: top, cron, command


def _merge_globals(args: argparse.Namespace) -> dict[str, Any]:
    """Merge the flags of every parser level: booleans OR, strings last wins, decision ids join."""
    g = vars(args)

    def flag(name: str) -> bool:
        return any(bool(g.get(f"{name}{lv}")) for lv in _LEVELS)

    def last(name: str) -> Any:
        value = None
        for lv in _LEVELS:
            if g.get(f"{name}{lv}") is not None:
                value = g[f"{name}{lv}"]
        return value

    return {
        "json": flag("json"),
        "config": last("config"),
        "site": last("site"),
        "verbose": flag("verbose"),
        "quiet": flag("quiet"),
        "yes": flag("yes"),
        "dry_run": flag("dry_run"),
        "actor": last("actor"),
        "decision_ids": [i for lv in _LEVELS for i in g.get(f"decision_id{lv}") or []],
    }


CLAIM_BATCH_MAX = 100  # distinct KEYs of one ``claim KEY... --renew``


def _usage(message: str, reason: str | None = None) -> TqError:
    return TqError("invalid_argument", message, reason=reason)


def _check_flags(key: str, flags: dict[str, Any], args: argparse.Namespace) -> None:
    """Flag-combination rules that argparse cannot express."""
    if flags["verbose"] and flags["quiet"]:
        raise _usage("--verbose and --quiet cannot be used together")
    if flags["dry_run"] and key not in DRY_RUN_COMMANDS:
        raise _usage(f"--dry-run does not apply to {key}: it changes no local state")
    if key == "next" and not args.claim:
        for opt, given in (
            ("--holder", args.holder is not None),
            ("--ttl", args.ttl is not None),
            ("--label", bool(args.label)),
            ("--dry-run", flags["dry_run"]),
        ):
            if given:
                raise _usage(f"{opt} needs --claim", "claim_required")
    if key == "claim":
        distinct = list(dict.fromkeys(args.keys))
        if len(args.keys) > 1 and not args.renew:
            raise _usage("claim with several KEYs renews only: add --renew")
        if len(distinct) > CLAIM_BATCH_MAX:
            raise _usage(f"claim --renew takes at most {CLAIM_BATCH_MAX} distinct KEYs")
    if key == "claim" or (key == "next" and args.claim):
        # an identical pair is a no-op, so the count limit applies to the distinct pairs
        grammars.check_labels(list(dict.fromkeys(args.label)))


def _context(argv: Sequence[str]) -> Context:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        raise TqError("invalid_argument", "a command is required (see --help)")
    key = _command_key(args)
    flags = _merge_globals(args)
    _check_flags(key, flags, args)
    # ``cron uninstall`` needs no configuration, so a broken or missing config never blocks it
    # (it is how a user removes the cron entry of a tool whose config no longer loads).
    cfg = validate_config({}) if key == "cron uninstall" else load_config(flags["config"])
    actor, source = identity.resolve_actor(
        flags["actor"], stdin_is_tty=identity.stdin_is_tty(), me_name=cfg.me_name
    )
    flags["actor"] = actor
    return Context(command=key, args=args, actor_source=source, cfg=cfg, **flags)


# --- running -------------------------------------------------------------------------------------


class _Signalled(BaseException):
    """Raised by the SIGINT and SIGTERM handlers; a BaseException so no handler swallows it."""

    def __init__(self, exit_code: int, name: str) -> None:
        super().__init__(name)
        self.exit_code = exit_code
        self.name = name


_held: dict[str, Any] = {"on": False, "pending": None, "notify": None, "sticky": False}


def notify_on_signal(notify: Callable[[], None] | None) -> None:
    """While signals are held, call ``notify`` (from the handler) when the first one arrives.

    ``browse`` uses it to wake its event loop: an exception raised from a handler inside a loop
    step is stored on the task or logged and dropped by asyncio, so the app would never exit.
    A signal that already arrived calls ``notify`` at once. ``None`` removes it.
    """
    _held["notify"] = notify
    if notify is not None and _held["pending"] is not None:
        notify()


def hold_signals(*, sticky: bool = False) -> None:
    """From now on a signal is remembered, not raised, until the output is written.

    A claim command calls this once its claim transaction is about to commit: the signal then
    exits 130, 143 or 129 only after the result was printed (docs/interface.md, signals).
    Without the ``_signal_exits`` handlers installed (a thread) it does nothing.

    ``sticky`` (``browse`` only) makes the hold survive ``release_signals()`` calls of the commands
    it runs in process, until ``release_signals(final=True)``.
    """
    _held["on"] = True
    if sticky:
        _held["sticky"] = True


def signal_pending() -> bool:
    """True when a signal arrived while signals were held (the exit will be 130, 143 or 129)."""
    return _held["pending"] is not None


def release_signals(*, final: bool = False) -> None:
    """Turn the hold off after a claim transaction failed; a signal held meanwhile is raised now.

    A sticky hold (``browse``) ignores this call, so a failing claim run by a TUI action neither
    drops the TUI's hold and wake-up nor raises in its worker thread; ``final`` ends it.

    Without this a failed transaction would leave the hold on and a later signal (a contended
    retry's reads) could not interrupt the command.
    """
    if _held["sticky"] and not final:
        return
    _held.update(on=False, notify=None, sticky=False)
    pending = _held["pending"]
    if pending is not None:
        _held["pending"] = None
        _raise_signalled(pending[0], pending[1])


def _raise_signalled(code: int, name: str) -> None:
    """Ignore all three signals from now on (the exit path is not interruptible), then raise."""
    for other in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(other, signal.SIG_IGN)
        except ValueError:  # pragma: no cover - handlers only run on the main thread
            pass
    raise _Signalled(code, name)


def _deferred_exit(code: int) -> int:
    """The exit code of a command whose output is written: a signal held meanwhile wins."""
    pending = _held["pending"]
    if pending is None:
        return code
    _write(sys.stderr, f"{PROG}: terminated by {pending[1]}\n")
    return int(pending[0])


@contextmanager
def _signal_exits() -> Iterator[None]:
    """Turn SIGINT, SIGTERM and SIGHUP into ``_Signalled`` (exit 130, 143, 129) in the main thread.

    After the first signal all are ignored, so a second one cannot interrupt the exit path. A
    SIGINT or SIGHUP that was ignored on entry (a background job, ``nohup``) stays ignored.
    """

    def raiser(code: int, name: str) -> Callable[[int, Any], None]:
        def handle(signum: int, frame: Any) -> None:
            if _held["on"]:
                if _held["pending"] is None:
                    _held["pending"] = (code, name)
                    notify = _held["notify"]
                    if notify is not None:
                        notify()
                return
            _raise_signalled(code, name)

        return handle

    previous: dict[int, Any] = {}
    _held.update(on=False, pending=None, notify=None, sticky=False)
    try:
        for signum, code, name in (
            (signal.SIGINT, EXIT_SIGINT, "SIGINT"),
            (signal.SIGTERM, EXIT_SIGTERM, "SIGTERM"),
            (signal.SIGHUP, EXIT_SIGHUP, "SIGHUP"),
        ):
            if signum != signal.SIGTERM and signal.getsignal(signum) == signal.SIG_IGN:
                continue
            previous[signum] = signal.signal(signum, raiser(code, name))
    except ValueError:  # not the main thread: keep the default behavior
        pass
    try:
        yield
    finally:
        for signum, old in previous.items():
            signal.signal(signum, old)
        _held.update(on=False, pending=None, notify=None, sticky=False)


def _before_double_dash(argv: Sequence[str]) -> Iterator[str]:
    for arg in argv:
        if arg == "--":
            return
        yield arg


def _wants_json(argv: Sequence[str]) -> bool:
    """``--json`` anywhere before a bare ``--``: parse errors must still use the envelope."""
    return any(a == "--json" or a.startswith("--json=") for a in _before_double_dash(argv))


def _wants_verbose(argv: Sequence[str]) -> bool:
    """``--verbose`` before a bare ``--``: used when a failure happens before the context exists."""
    return any(a == "--verbose" for a in _before_double_dash(argv))


def _silence(stream: Any) -> None:
    """Point the stream's descriptor at /dev/null so the exit-time flush cannot fail again."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, stream.fileno())
        finally:
            os.close(devnull)
    except (OSError, ValueError):
        pass


def _write(stream: Any, text: str, *, retry: bool = True) -> None:
    """Write and flush; a closed, broken or unencodable stream never changes the exit code."""
    if stream is None:  # the descriptor was closed before the process started
        return
    try:
        stream.write(text)
        stream.flush()
    except UnicodeEncodeError:
        if retry:
            enc = getattr(stream, "encoding", None) or "ascii"
            _write(stream, text.encode(enc, "backslashreplace").decode(enc), retry=False)
    except OSError:  # BrokenPipeError and friends
        _silence(stream)
    except ValueError:  # I/O on a closed file
        pass


_Writes = list[tuple[str, str]]  # (stream name, text): "out" is stdout, "err" is stderr


def _dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=True, allow_nan=False) + "\n"


def _marked_lines(text: str) -> str:
    """The shared sanitizer for multi-line text: the newlines survive, the rest is marked."""
    return render.sanitize_text(text)


def _error_writes(err: TqError, *, as_json: bool, quiet: bool = False) -> _Writes:
    writes: _Writes = []
    if not quiet:
        writes.extend(("err", f"{render.sanitize_line(note)}\n") for note in err.notes)
    writes.append(("err", f"{PROG}: error: {safe_message(err.message)}\n"))
    if as_json:
        writes.append(("out", _dumps(envelope(err))))
    return writes


def _outcome_writes(ctx: Context, outcome: Outcome) -> _Writes:
    """``--quiet`` hides the output of a success (exit 0) and every note; 12 and 22 still print."""
    writes: _Writes = []
    if not (ctx.quiet and outcome.exit_code == EXIT_OK):
        if ctx.json and outcome.data is not None:
            writes.append(("out", _dumps(outcome.data)))
        elif outcome.text and not ctx.json:
            writes.append(("out", outcome.text))  # a handler sanitizes ticket text (render.py)
    if not ctx.quiet:
        writes.extend(("err", f"{render.sanitize_line(note)}\n") for note in outcome.notes)
    else:
        writes.extend(("err", f"{render.sanitize_line(note)}\n") for note in outcome.alerts)
    return writes


_FLUSH_BYTES = 64 * 1024


def _close_stream(stream: Iterator[str] | None) -> None:
    close = getattr(stream, "close", None)
    if close is not None:
        close()


def _write_stream(stream: Iterator[str]) -> int:
    """Write the lines of a streaming outcome to stdout as they come, flushing every 64 KiB.

    A closed or broken stdout stops quietly (exit code unchanged); the iterator is always closed so
    its files are released. An error while reading exits 1 as an internal error.
    """
    out = sys.stdout
    pending: list[str] = []
    size = 0
    try:
        for line in stream:
            pending.append(line)
            size += len(line)
            if size >= _FLUSH_BYTES:
                if not _write_ok(out, "".join(pending)):
                    return EXIT_OK
                pending, size = [], 0
        _write_ok(out, "".join(pending))
        return EXIT_OK
    except Exception as exc:  # the files went bad after the first byte: say so, exit 1
        _write_ok(out, "".join(pending))
        _write(
            sys.stderr, f"{PROG}: error: {safe_message(f'internal error ({type(exc).__name__})')}\n"
        )
        return 1
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            close()


def _write_ok(stream: Any, text: str) -> bool:
    """Like ``_write`` but says whether the stream is still usable."""
    if stream is None or not text:
        return stream is not None
    try:
        stream.write(text)
        stream.flush()
        return True
    except UnicodeEncodeError:
        _write(stream, text)
        return True
    except OSError:
        _silence(stream)
    except ValueError:
        pass
    return False


def _internal(exc: BaseException, *, as_json: bool, verbose: bool) -> tuple[int, _Writes]:
    """Exit 1; the traceback (marked, line by line) only with ``--verbose``."""
    err = TqError("internal", f"internal error ({type(exc).__name__})")
    writes = _error_writes(err, as_json=as_json)
    if verbose:
        writes.append(("err", _marked_lines("".join(traceback.format_exception(exc)))))
    return err.exit_code, writes


def _call_handler(ctx: Context) -> Outcome:
    try:
        outcome = HANDLERS[ctx.command](ctx)
    except SystemExit as exc:
        raise RuntimeError("a command handler called sys.exit") from exc
    if not isinstance(outcome, Outcome):
        raise TypeError(f"a command handler returned {type(outcome).__name__}, not an Outcome")
    return outcome


# Commands whose delivery phase runs after their output (docs/interface.md, Hook delivery): the ones
# that change local state. ``next`` only with --claim or --refresh; read commands never deliver.
_DELIVERING = frozenset(
    {"refresh", "claim", "release", "pin", "unpin", "move", "skip", "unskip", "rerank", "prune"}
)
REFRESH_BUDGET_COMMANDS = frozenset({"refresh"})
_delivery: dict[str, Context | None] = {"ctx": None}


def _wants_delivery(ctx: Context) -> bool:
    if ctx.dry_run:
        return False
    if ctx.command == "next":
        return bool(ctx.args.claim or ctx.args.refresh)
    return ctx.command in _DELIVERING


def _close_output() -> None:
    """Flush stdout and stderr and point both at /dev/null: a caller reading them sees the end
    of the output before the hooks run (only for a real invocation, see ``main``)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    for stream in (sys.stdout, sys.stderr):
        _silence(stream)


def _deliver_after_output(close_output: bool) -> None:
    """The delivery phase of a writing command; a failure here never changes the exit code."""
    ctx, _delivery["ctx"] = _delivery["ctx"], None
    if ctx is None or not _wants_delivery(ctx) or _held["pending"] is not None:
        return
    _held["on"] = False  # the result is printed: a signal now stops the hook and frees its lease
    from . import outbox  # not needed by a read command

    try:
        if not outbox.has_pending():
            return
        if close_output:
            _close_output()
        budget = (
            outbox.REFRESH_BUDGET_S if ctx.command in REFRESH_BUDGET_COMMANDS else outbox.BUDGET_S
        )
        outbox.deliver(ctx.cfg, budget_s=budget)
    except Exception:  # noqa: BLE001 - delivery never fails a command
        pass


def _produce(argv: Sequence[str]) -> tuple[int, _Writes, Iterator[str] | None]:
    """Run the command and build everything to print; nothing is written here.

    The third item is a streaming outcome's lines (export), already opened, written by ``_run``."""
    as_json, verbose = _wants_json(argv), _wants_verbose(argv)
    _delivery["ctx"] = None
    try:
        ctx = _context(argv)
        _delivery["ctx"] = ctx
        as_json, verbose = ctx.json, ctx.verbose
        if ctx.command == "release" and ctx.args.force:
            identity.require_human(ctx.actor)
        outcome = _call_handler(ctx)
        return outcome.exit_code, _outcome_writes(ctx, outcome), outcome.stream
    except TqError as err:
        try:
            seen = _delivery["ctx"]
            quiet = seen is not None and seen.quiet
            return err.exit_code, _error_writes(err, as_json=as_json, quiet=quiet), None
        except Exception as exc:  # e.g. details that are not JSON
            return (*_internal(exc, as_json=as_json, verbose=verbose), None)
    except Exception as exc:  # the last resort: exit 1, no traceback unless --verbose
        return (*_internal(exc, as_json=as_json, verbose=verbose), None)


def _run(argv: Sequence[str], *, close_output: bool = False) -> int:
    try:
        code, writes, stream = _produce(argv)
        try:
            for name, text in writes:
                _write(sys.stdout if name == "out" else sys.stderr, text)
        except BaseException:
            _close_stream(stream)
            raise
        if stream is not None:
            code = _write_stream(stream) or code
        _deliver_after_output(close_output)
        return _deferred_exit(code)
    except KeyboardInterrupt:  # only when the SIGINT handler could not be installed (a thread)
        _write(sys.stderr, f"{PROG}: interrupted\n")
        return EXIT_SIGINT
    except _Signalled as sig:
        _write(sys.stderr, f"{PROG}: terminated by {sig.name}\n")
        return sig.exit_code


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    with _signal_exits():
        return _run(args, close_output=argv is None)
