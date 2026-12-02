"""``browse``: the terminal UI (issue #39; docs/interface.md, TUI).

Registered in ``cli.HANDLERS`` by name. This module imports no Textual: it checks the options that
need no terminal, then imports ``tui.app`` (which needs the ``tui`` extra) and runs it. Without the
extra the command exits 12 ``tui_missing`` and names the install command. The interface reads the
store and never writes it (the actions are issue #41, the refresh keys issue #40) and never
calls ticketctl.

The terminal is restored on every way out: a normal quit, an exception (Textual restores it before
the error reaches ``cli``) and SIGINT or SIGTERM (``cli`` turns both into an exception raised in
the main thread, which unwinds through Textual's own cleanup).
"""

from __future__ import annotations

import importlib
import sys

from . import readview
from .cli import Context, Outcome
from .exitcodes import TqError
from .tui import options

INSTALL = (
    'uv tool install "ticket-queue[tui] @ git+https://github.com/agent-workflow-kit/ticket-queue"'
)


def _tui_missing(cause: ImportError) -> TqError:
    return TqError(
        "tui_missing",
        f"the terminal UI needs the tui extra; install it with: {INSTALL}",
        details={"install": INSTALL, "missing": cause.name or "textual"},
    )


def _require_terminal() -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise TqError("invalid_argument", "browse needs a terminal on stdin and stdout")


def browse(ctx: Context) -> Outcome:
    args = ctx.args
    try:
        app = importlib.import_module(f"{__package__}.tui.app")
    except ImportError as exc:
        raise _tui_missing(exc) from None
    names = readview.select_boards(ctx)  # an unknown or excluded --board exits 10
    interval = options.refresh_interval(args.interval, ctx.cfg.browse.refresh_interval)
    _require_terminal()
    # TODO(#41): --result-file validation (``result_file_exists``) and the result written on exit.
    app.run(
        ctx, board=args.board if args.board in names else None, focus=args.focus, interval=interval
    )
    return Outcome()
