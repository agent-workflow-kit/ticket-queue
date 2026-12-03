"""``browse``: the terminal UI (issue #39; docs/interface.md, TUI).

Registered in ``cli.HANDLERS`` by name. This module imports no Textual: it checks the options that
need no terminal, then imports ``tui.app`` (which needs the ``tui`` extra) and runs it. Without the
extra the command exits 12 ``tui_missing`` and names the install command. The interface reads the
store itself; its actions run the commands' own code (``tui/actions``, issue #41) and write
``--result-file`` when the app ends normally (``tui.app.run``).

The terminal is restored on every way out: a normal quit, an exception (Textual restores it before
the error reaches ``cli``) and SIGINT, SIGTERM or SIGHUP. While the app runs ``cli`` holds all three
signals (it does not raise from the handler: asyncio would store the exception on a task or drop
it, and the app would hang); the handler wakes the event loop, which exits the app through
Textual's normal shutdown, and once ``app.run`` returns the held signal is raised: exit 130, 143
or 129.
"""

from __future__ import annotations

import importlib
import sys

from . import readview
from .cli import Context, Outcome
from .exitcodes import TqError
from .tui import options, resultfile

INSTALL = (
    'uv tool install "ticket-queue[tui] @ git+https://github.com/agent-workflow-kit/ticket-queue"'
)


def _tui_missing(cause: ImportError) -> TqError:
    return TqError(
        "tui_missing",
        f"the terminal UI needs the tui extra; install it with: {INSTALL}",
        details={"install": INSTALL, "missing": cause.name or "textual"},
    )


def _is_tui_module(name: str | None) -> bool:
    """True when a failed import names the extra's own packages (Textual and Rich)."""
    if not name:
        return False
    top = name.split(".")[0]
    return top in ("textual", "rich")


def _require_terminal() -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise TqError("invalid_argument", "browse needs a terminal on stdin and stdout")


def browse(ctx: Context) -> Outcome:
    args = ctx.args
    try:
        app = importlib.import_module(f"{__package__}.tui.app")
    except ImportError as exc:
        if not _is_tui_module(exc.name):
            raise  # an import that is broken inside this package is an internal error
        raise _tui_missing(exc) from None
    names = readview.select_boards(ctx)  # an unknown or excluded --board exits 10
    interval = options.refresh_interval(args.interval, ctx.cfg.browse.refresh_interval)
    _require_terminal()
    if args.result_file is not None:
        resultfile.prepare(args.result_file)
    app.run(
        ctx,
        board=args.board if args.board in names else None,
        focus=args.focus,
        interval=interval,
        result_file=args.result_file,
    )
    return Outcome()
