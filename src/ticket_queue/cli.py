"""Command-line entry point for ticket-queue.

The frame of the whole command surface: one parser per command of docs/interface.md (Commands),
the global flags, flag-combination rules, the exit-code table and the error envelope. Commands are
implemented by later issues; each is a handler in ``HANDLERS`` that takes a ``Context`` and returns
an ``Outcome`` or raises ``TqError``. Until its owner lands, a command's handler exits 12
``not_implemented``.

Structural checks only live here (required groups, integer bounds, flag combinations). Identifier
grammars (keys, sites, boards, labels, holders, actors, durations) are TODO(#7).
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import traceback
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, NoReturn

from . import __version__, identity
from .exitcodes import (
    EXIT_NO_CANDIDATE,
    EXIT_OK,
    EXIT_SIGINT,
    EXIT_SIGTERM,
    TqError,
    envelope,
    mark_unsafe,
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
    decision_ids: list[str] = field(default_factory=list)


@dataclass
class Outcome:
    """A handler's result: exit 0, 12 (partial) or 22 (``next`` found nothing) with its output."""

    exit_code: int = EXIT_OK
    data: dict[str, Any] | None = None  # printed with --json
    text: str = ""  # printed without --json
    notes: list[str] = field(default_factory=list)  # non-error stderr lines (not with --quiet)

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


def _nonempty(what: str) -> Callable[[str], str]:
    def parse(raw: str) -> str:
        if raw == "":
            raise argparse.ArgumentTypeError(f"{what} must not be empty")
        return raw

    return parse


def _add_globals(p: argparse.ArgumentParser, suffix: str) -> None:
    """The global flags. ``suffix`` keeps a flag given before and after the command apart.

    Sub-parser values land under ``<dest>_sub`` and are merged by ``_merge_globals``.
    """
    s = suffix
    p.add_argument("--json", dest=f"json{s}", action="store_true", help="machine-readable JSON")
    p.add_argument("--config", dest=f"config{s}", metavar="PATH", help="config file")
    p.add_argument("--site", dest=f"site{s}", metavar="NAME", help="select a ticketctl site")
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
        help="decision id, repeatable",
    )
    p.add_argument(
        "--dry-run", dest=f"dry_run{s}", action="store_true", help="report, change nothing"
    )


def _add_board(p: argparse.ArgumentParser) -> None:
    p.add_argument("--board", metavar="B", help="one board")


def _add_query(p: argparse.ArgumentParser) -> None:
    g = p.add_mutually_exclusive_group()
    g.add_argument("--query", metavar="Q", help="query text")
    g.add_argument("--query-file", metavar="F", help="query from a file, or - for stdin")
    p.add_argument("--default-query", action="store_true", help="apply browse.query")


def _add_claim_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--holder", metavar="H", type=_nonempty("--holder"), help="claim holder")
    p.add_argument("--ttl", metavar="D", help="claim time to live")
    p.add_argument("--label", action="append", default=[], metavar="k=v", help="claim label")


def _key(p: argparse.ArgumentParser) -> None:
    p.add_argument("key", metavar="KEY", help="KEY or <site>:KEY")  # TODO(#7): key grammar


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
    p.add_argument("--claim", action="store_true", help="claim the ticket")
    _add_claim_options(p)
    _add_query(p)
    p.add_argument("--refresh", action="store_true", help="refresh stale boards first")


def _args_claim(p: argparse.ArgumentParser) -> None:
    _key(p)
    _add_claim_options(p)
    p.add_argument("--renew", action="store_true", help="renew only")


def _args_release(p: argparse.ArgumentParser) -> None:
    _key(p)
    p.add_argument("--failed", action="store_true", help="count a failure")
    p.add_argument("--holder", metavar="H", type=_nonempty("--holder"), help="claim holder")
    p.add_argument("--force", action="store_true", help="human only: override the holder")


def _args_claims(p: argparse.ArgumentParser) -> None:
    p.add_argument("--holder", metavar="H", type=_nonempty("--holder"), help="claim holder")
    p.add_argument("--label", action="append", default=[], metavar="k=v", help="claim label")
    _add_board(p)


def _args_pin(p: argparse.ArgumentParser) -> None:
    _key(p)
    p.add_argument("--top", action="store_true", help="put it first")
    p.add_argument("--expires", metavar="D", help="expire after a duration")


def _args_move(p: argparse.ArgumentParser) -> None:
    _key(p)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--to", type=_int_range(1, None, "--to"), metavar="N", help="1-based position")
    g.add_argument("--top", action="store_true", help="first")
    g.add_argument("--before", metavar="KEY", help="before a pinned ticket")
    g.add_argument("--after", metavar="KEY", help="after a pinned ticket")


def _args_skip(p: argparse.ArgumentParser) -> None:
    _key(p)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--for", dest="for_", metavar="D", help="skip for a duration")
    g.add_argument("--until", metavar="T", help="skip until an RFC 3339 instant")
    p.add_argument("--reason-file", metavar="F", help="reason text from a file, or - for stdin")


def _args_rerank(p: argparse.ArgumentParser) -> None:
    _add_board(p)


def _args_validate(p: argparse.ArgumentParser) -> None:
    p.add_argument("--probe", action="store_true", help="also make one real re-rank call")


def _args_cron(p: argparse.ArgumentParser) -> None:
    p.add_argument("--interval", metavar="D", help="schedule interval")


def _args_export(p: argparse.ArgumentParser) -> None:
    p.add_argument("--since", metavar="T", help="records since an instant")
    p.add_argument(
        "--after-seq", type=_int_range(0, None, "--after-seq"), metavar="N", help="after a seq"
    )


def _args_browse(p: argparse.ArgumentParser) -> None:
    p.add_argument("--focus", metavar="KEY", help="focus a ticket")
    _add_board(p)
    p.add_argument("--interval", metavar="D", help="refresh interval")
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
    CommandSpec("claim", "reserve a ticket or renew a claim", _args_claim, 25),
    CommandSpec("release", "end a claim", _args_release, 26),
    CommandSpec("claims", "list live claims", _args_claims, 29),
    CommandSpec("pin", "append a ticket to the pin list", _args_pin, 28),
    CommandSpec("unpin", "remove a pin", _key, 28),
    CommandSpec("move", "reorder within the pin list", _args_move, 28),
    CommandSpec("skip", "remove a ticket from candidates", _args_skip, 28),
    CommandSpec("unskip", "end a skip", _key, 28),
    CommandSpec("rerank", "run the model re-rank", _args_rerank, 34),
    CommandSpec("boards", "list the configured boards", _args_none, 10),
    CommandSpec("validate", "check config, plugin and sibling tools", _args_validate, 10),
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
    }
)


def _not_implemented(spec: CommandSpec) -> Handler:
    def handler(ctx: Context) -> Outcome:
        # TODO(#<owner>): replace this handler in HANDLERS with the real command.
        raise TqError(
            "not_implemented",
            f"{PROG} {spec.key} is not implemented yet (tracked by issue #{spec.owner})",
            details={"command": spec.key, "issue": spec.owner},
        )

    return handler


HANDLERS: dict[str, Handler] = {spec.key: _not_implemented(spec) for spec in SPECS}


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
                _add_globals(cron_parser, "_sub")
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


def _split_ticket(arg: str) -> tuple[str | None, str]:
    site, sep, key = arg.partition(":")
    return (site, key.upper()) if sep else (None, arg.upper())


def _same_ticket(a: str, b: str) -> bool:
    (site_a, key_a), (site_b, key_b) = _split_ticket(a), _split_ticket(b)
    return key_a == key_b and (site_a is None or site_b is None or site_a == site_b)


def _merge_globals(args: argparse.Namespace) -> dict[str, Any]:
    g = vars(args)

    def last(name: str) -> Any:
        sub = g.get(f"{name}_sub")
        return sub if sub is not None else g.get(name)

    return {
        "json": bool(g["json"] or g["json_sub"]),
        "config": last("config"),
        "site": last("site"),
        "verbose": bool(g["verbose"] or g["verbose_sub"]),
        "quiet": bool(g["quiet"] or g["quiet_sub"]),
        "yes": bool(g["yes"] or g["yes_sub"]),
        "dry_run": bool(g["dry_run"] or g["dry_run_sub"]),
        "actor": last("actor"),
        "decision_ids": [*g["decision_id"], *g["decision_id_sub"]],
    }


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
    if key == "move":
        for anchor in (args.before, args.after):
            if anchor is not None and _same_ticket(args.key, anchor):
                raise _usage("the anchor of move must be a different ticket")


def _context(argv: Sequence[str]) -> Context:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        raise TqError("invalid_argument", f"a command is required\n{parser.format_usage()}")
    key = _command_key(args)
    flags = _merge_globals(args)
    _check_flags(key, flags, args)
    actor, source = identity.resolve_actor(
        flags["actor"], stdin_is_tty=identity.stdin_is_tty(), me_name=identity.os_me_name()
    )
    flags["actor"] = actor
    return Context(command=key, args=args, actor_source=source, **flags)


# --- running -------------------------------------------------------------------------------------


class _Signalled(BaseException):
    """Raised by the SIGINT and SIGTERM handlers; a BaseException so no handler swallows it."""

    def __init__(self, exit_code: int, name: str) -> None:
        super().__init__(name)
        self.exit_code = exit_code
        self.name = name


@contextmanager
def _signal_exits() -> Iterator[None]:
    """Turn SIGINT and SIGTERM into ``_Signalled`` (exit 130 and 143) for the main thread."""

    def raiser(code: int, name: str) -> Callable[[int, Any], None]:
        def handle(signum: int, frame: Any) -> None:
            raise _Signalled(code, name)

        return handle

    previous: dict[int, Any] = {}
    try:
        previous[signal.SIGINT] = signal.signal(signal.SIGINT, raiser(EXIT_SIGINT, "SIGINT"))
        previous[signal.SIGTERM] = signal.signal(signal.SIGTERM, raiser(EXIT_SIGTERM, "SIGTERM"))
    except ValueError:  # not the main thread: keep the default behavior
        pass
    try:
        yield
    finally:
        for signum, old in previous.items():
            signal.signal(signum, old)


def _wants_json(argv: Sequence[str]) -> bool:
    """``--json`` anywhere before a bare ``--``: parse errors must still use the envelope."""
    for arg in argv:
        if arg == "--":
            return False
        if arg == "--json":
            return True
    return False


def _write(stream: Any, text: str) -> None:
    try:
        stream.write(text)
        stream.flush()
    except (BrokenPipeError, ValueError):
        pass


def _print_error(err: TqError, *, as_json: bool) -> None:
    # TODO(#7): the stderr line goes through the shared sanitizer.
    _write(sys.stderr, f"{PROG}: error: {safe_message(err.message)}\n")
    if as_json:
        _write(sys.stdout, json.dumps(envelope(err), ensure_ascii=True) + "\n")


def _print_outcome(ctx: Context, outcome: Outcome) -> None:
    if ctx.quiet:
        return
    if ctx.json and outcome.data is not None:
        _write(sys.stdout, json.dumps(outcome.data, ensure_ascii=True) + "\n")
    elif not ctx.json and outcome.text:
        _write(sys.stdout, outcome.text)  # TODO(#7): text carrying ticket text is sanitized
    for note in outcome.notes:
        _write(sys.stderr, f"{mark_unsafe(note)}\n")


def _run(argv: Sequence[str]) -> int:
    as_json = _wants_json(argv)
    ctx: Context | None = None
    try:
        ctx = _context(argv)
        as_json = ctx.json
        if ctx.command == "release" and ctx.args.force:
            identity.require_human(ctx.actor)
        outcome = HANDLERS[ctx.command](ctx)
    except TqError as err:
        _print_error(err, as_json=as_json)
        return err.exit_code
    except KeyboardInterrupt:
        _write(sys.stderr, f"{PROG}: interrupted\n")
        return EXIT_SIGINT
    except _Signalled as sig:
        _write(sys.stderr, f"{PROG}: terminated by {sig.name}\n")
        return sig.exit_code
    except Exception as exc:  # the last resort: exit 1, no traceback unless --verbose
        internal = TqError("internal", f"internal error ({type(exc).__name__})")
        _print_error(internal, as_json=as_json)
        if ctx is not None and ctx.verbose:
            _write(sys.stderr, traceback.format_exc())
        return internal.exit_code
    _print_outcome(ctx, outcome)
    return outcome.exit_code


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    with _signal_exits():
        return _run(args)
