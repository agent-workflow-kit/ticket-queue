"""The key bindings table: the one source of the keys and of the ``?`` help (no Textual).

``BINDINGS`` lists every binding the TUI has, with the context it works in and a help text; the
app builds its Textual bindings from it (``keys_for``) and the help screen prints it
(``help_lines``), so a key cannot exist without a help row (a test also compares the app's
bindings with this table).

The bindings of docs/interface.md that other issues own are not here yet; each owner adds its rows
to this table with its action:
TODO(#40): ``enter`` opens the detail pane, ``1`` to ``6`` toggle its sections, ``r`` re-reads the
highlighted ticket, ``R`` runs the incremental refresh.
TODO(#41): ``p``, ``K``, ``J``, ``x``, ``c``, ``u``, ``U``, ``ctrl+r``, ``o`` and ``S``.
"""

from __future__ import annotations

from dataclasses import dataclass

LIST = "list"
PANEL = "panel"
ANY = "any"
HELP = "help"


@dataclass(frozen=True)
class Bind:
    keys: tuple[str, ...]  # Textual key names
    shown: str  # how the help prints the keys
    context: str
    action: str
    help: str


BINDINGS: tuple[Bind, ...] = (
    Bind(("up", "k"), "up, k", LIST, "cursor_up", "move up"),
    Bind(("down", "j"), "down, j", LIST, "cursor_down", "move down"),
    Bind(("pageup",), "pageup", LIST, "page_up", "move one page up"),
    Bind(("pagedown",), "pagedown", LIST, "page_down", "move one page down"),
    Bind(("home",), "home", LIST, "cursor_home", "first ticket"),
    Bind(("end",), "end", LIST, "cursor_end", "last ticket"),
    Bind(("tab",), "tab", LIST, "next_board", "switch to the next board tab"),
    Bind(("shift+tab",), "shift+tab", LIST, "previous_board", "switch to the previous board tab"),
    Bind(
        ("left", "h"), "left, h", LIST, "scroll_left", "scroll one column left (key and note stay)"
    ),
    Bind(("right", "l"), "right, l", LIST, "scroll_right", "scroll one column right"),
    Bind(("H",), "H", LIST, "header_cursor", "header cursor: left and right pick a column"),
    Bind(
        ("enter", "space"),
        "enter, space",
        LIST,
        "activate",
        "sort by the header column; again reverses",
    ),
    Bind(("escape",), "escape", LIST, "leave_header", "leave the header cursor"),
    Bind(
        ("a",), "a", LIST, "toggle_ineligible", "show or hide ineligible tickets with their reasons"
    ),
    Bind(("slash",), "/", LIST, "filter", "filter by title, key or label"),
    Bind(("F",), "F", LIST, "query_panel", "query panel"),
    Bind(("question_mark",), "?", ANY, "help", "this help"),
    Bind(("q", "ctrl+c"), "q, ctrl+c", ANY, "quit", "quit"),
    Bind(("m",), "m", PANEL, "preset('m')", "preset: mine"),
    Bind(("d",), "d", PANEL, "preset('d')", "preset: due soon"),
    Bind(("b",), "b", PANEL, "preset('b')", "preset: blocked"),
    Bind(("c",), "c", PANEL, "preset('c')", "preset: claimed"),
    Bind(("D",), "D", PANEL, "write_default", "write the query as the default (config.d)"),
    Bind(
        ("up",),
        "up",
        PANEL,
        "history(1)",
        "older query of the history (works in the query line too)",
    ),
    Bind(
        ("down",),
        "down",
        PANEL,
        "history(-1)",
        "newer query of the history; past the newest, the text you were typing",
    ),
    Bind(("escape",), "escape", PANEL, "cancel", "cancel (also the Cancel button)"),
    Bind(("escape", "q", "question_mark"), "escape, q, ?", HELP, "close", "close the help"),
    Bind(("up",), "up", HELP, "scroll(-1)", "scroll the help up"),
    Bind(("down",), "down", HELP, "scroll(1)", "scroll the help down"),
    Bind(("pageup",), "pageup", HELP, "scroll(-10)", "scroll the help one page up"),
    Bind(("pagedown",), "pagedown", HELP, "scroll(10)", "scroll the help one page down"),
)


def keys_for(context: str) -> list[tuple[str, str]]:
    """``(key, action)`` pairs of a context, for Textual's ``Binding``."""
    return [(k, b.action) for b in BINDINGS if b.context == context for k in b.keys]


def help_lines() -> list[str]:
    """The help text, generated from the table (one row per binding, grouped by context)."""
    titles = {LIST: "List", PANEL: "Query panel", ANY: "Anywhere", HELP: "This help"}
    width = max(len(b.shown) for b in BINDINGS)
    lines: list[str] = []
    for context in (LIST, PANEL, ANY, HELP):
        lines.append(titles[context])
        lines.extend(
            f"  {b.shown.ljust(width)}  {b.help}" for b in BINDINGS if b.context == context
        )
        lines.append("")
    return lines[:-1]
