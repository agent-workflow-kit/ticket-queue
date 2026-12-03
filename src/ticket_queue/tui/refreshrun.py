"""``R`` and the automatic refresh: the real ``refresh`` path in a worker thread (no Textual).

``run`` calls ``cmd_refresh.run_boards``, the function ``refresh`` and ``next --refresh`` call, so
the lease (a second holder makes a board ``already_running``, never an error), the failure table,
the commit and the exit-code rules are the command's own. The re-rank step is off (the same
``no_rerank`` argument ``next --refresh`` passes: a re-rank takes minutes and belongs to its own
key). The call installs no signal handler: the UI turns SIGINT, SIGTERM and SIGHUP into a normal
exit, and ``cancel`` (an event the UI sets on quit) stops the call between two ticketctl calls by
raising ``gateway.Cancelled``, a ``BaseException`` that the lease's ``finally`` releases on.

The result is a one-line message built from codes and board names only, passed through
``render.sanitize_line``; nothing a ticket says is in it.
"""

from __future__ import annotations

import argparse
import dataclasses
import threading
from dataclasses import dataclass
from typing import Any

from .. import cmd_refresh, failures, gateway, render
from ..cli import Context
from ..exitcodes import TqError

MAX_LISTED = 3


@dataclass(frozen=True)
class RefreshResult:
    message: str
    failed: bool = False  # a board did not refresh completely, or the refresh could not run
    cancelled: bool = False


def _boards(names: list[str]) -> str:
    return f"{len(names)} board" + ("" if len(names) == 1 else "s")


def _listed(names: list[str]) -> str:
    shown = names[:MAX_LISTED] + (["..."] if len(names) > MAX_LISTED else [])
    return ", ".join(shown)


def summarize(entries: list[dict[str, Any]]) -> RefreshResult:
    """The message of a finished refresh from the ``boards`` entries of its output."""
    held = [str(e["board"]) for e in entries if e.get("already_running")]
    ran = [e for e in entries if not e.get("already_running")]
    done = _boards([str(e["board"]) for e in ran])
    bad = [e for e in ran if failures.affects_exit(e.get("status"))]
    if bad:
        parts = []
        for e in bad[:MAX_LISTED]:
            error = e.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            parts.append(f"{e['board']} {e['status']}" + (f" ({code})" if code else ""))
        more = "; ..." if len(bad) > MAX_LISTED else ""
        text = f"refresh partial: {'; '.join(parts)}{more}"
        return RefreshResult(render.sanitize_line(text, max_chars=300), failed=True)
    if held and not ran:
        text = f"refresh already running elsewhere ({_listed(held)})"
    elif held:
        text = f"refreshed {done}; {len(held)} already running elsewhere ({_listed(held)})"
    else:
        text = f"refreshed {done}"
    return RefreshResult(render.sanitize_line(text, max_chars=300))


def refresh_context(ctx: Context) -> Context:
    """``ctx`` with the arguments of an incremental refresh of every selected board."""
    args = argparse.Namespace(board=None, full=False, rerank=False, no_rerank=True)
    return dataclasses.replace(ctx, args=args, dry_run=False, quiet=True, command="refresh")


def run(ctx: Context, boards: list[str], cancel: threading.Event) -> RefreshResult:
    """Refresh ``boards`` (enabled, in config order). Never raises except ``Cancelled``'s peers."""
    previous = gateway.bind_cancel(cancel)
    try:
        outcome = cmd_refresh.run_boards(refresh_context(ctx), boards)
    except gateway.Cancelled:
        return RefreshResult("refresh cancelled", cancelled=True)
    except TqError as exc:
        return RefreshResult(
            render.sanitize_line(f"refresh failed: {exc.message}", max_chars=300), failed=True
        )
    except Exception as exc:  # noqa: BLE001 - a failed refresh never ends the UI
        return RefreshResult(f"refresh failed: internal error ({type(exc).__name__})", failed=True)
    finally:
        gateway.bind_cancel(previous)
    entries = (outcome.data or {}).get("boards", [])
    return summarize([e for e in entries if isinstance(e, dict)])
