"""The key bindings table: the one source of the keys and of the ``?`` help (no Textual).

``BINDINGS`` lists every binding the TUI has, with the context it works in and a help text; the
app builds its Textual bindings from it (``keys_for``) and the help screen prints it
(``help_lines``), so a key cannot exist without a help row (a test also compares the app's
bindings with this table).

The action keys (``p``, ``K``, ``J``, ``x``, ``c``, ``u``, ``U``, ``ctrl+r``, ``o``, ``S``) work in
the list and in the detail pane (on the pane's ticket); the dialog of ``U`` has its own rows.
"""

from __future__ import annotations

from dataclasses import dataclass

LIST = "list"
PANEL = "panel"
ANY = "any"
HELP = "help"
DETAIL = "detail"
CONFIRM = "confirm"
VIEWS = "views"
NAME = "name"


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
        ("enter",),
        "enter",
        LIST,
        "activate",
        "open the detail pane (on the header cursor: sort by the column; again reverses)",
    ),
    Bind(("space",), "space", LIST, "sort_header", "sort by the header column; again reverses"),
    Bind(("r",), "r", LIST, "reread", "re-read the highlighted ticket live (never opens the pane)"),
    Bind(("R",), "R", LIST, "refresh", "incremental refresh (takes the lease cron takes)"),
    Bind(("escape",), "escape", LIST, "leave_header", "leave the header cursor"),
    Bind(("p",), "p", LIST, "act('pin')", "pin or unpin the highlighted ticket"),
    Bind(("K",), "K", LIST, "act('up')", "move up in the pin list (an unpinned ticket is pinned)"),
    Bind(
        ("J",), "J", LIST, "act('down')", "move down in the pin list (an unpinned ticket is pinned)"
    ),
    Bind(("x",), "x", LIST, "act('skip')", "skip (until unskip), or unskip a skipped ticket"),
    Bind(("c",), "c", LIST, "act('claim')", "claim with holder browse:<me.name> (again: renew)"),
    Bind(("u",), "u", LIST, "act('release')", "release this interface's own claim"),
    Bind(("U",), "U", LIST, "act('force')", "force-release any claim (asks first)"),
    Bind(("ctrl+r",), "ctrl+r", LIST, "act('rerank')", "re-rank every enabled board (slow)"),
    Bind(("o",), "o", LIST, "act('open')", "open the ticket's browse URL (this interface stays)"),
    Bind(("S",), "S", LIST, "act('select')", "select the ticket to start and quit"),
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
    Bind(("v",), "v", PANEL, "views", "saved views: pick one to apply, rename or delete"),
    Bind(("s",), "s", PANEL, "save_view", "save the query line as a named view"),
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
    Bind(("escape", "enter"), "escape, enter", DETAIL, "close", "close the detail pane"),
    Bind(("1",), "1", DETAIL, "section(1)", "toggle facts"),
    Bind(("2",), "2", DETAIL, "section(2)", "toggle description"),
    Bind(("3",), "3", DETAIL, "section(3)", "toggle score and eligibility (as why)"),
    Bind(("4",), "4", DETAIL, "section(4)", "toggle links and blockers"),
    Bind(("5",), "5", DETAIL, "section(5)", "toggle comments (read when the section opens)"),
    Bind(("6",), "6", DETAIL, "section(6)", "toggle claim and manual-order history"),
    Bind(("up", "k"), "up, k", DETAIL, "scroll(-1)", "scroll up"),
    Bind(("down", "j"), "down, j", DETAIL, "scroll(1)", "scroll down"),
    Bind(("pageup",), "pageup", DETAIL, "page(-1)", "scroll one page up"),
    Bind(("pagedown",), "pagedown", DETAIL, "page(1)", "scroll one page down"),
    Bind(("home",), "home", DETAIL, "scroll(-100000000)", "top"),
    Bind(("end",), "end", DETAIL, "scroll(100000000)", "bottom"),
    Bind(("r",), "r", DETAIL, "reread", "re-read this ticket live"),
    Bind(("R",), "R", DETAIL, "refresh", "incremental refresh"),
    Bind(("p",), "p", DETAIL, "act('pin')", "pin or unpin this ticket"),
    Bind(
        ("K",), "K", DETAIL, "act('up')", "move up in the pin list (an unpinned ticket is pinned)"
    ),
    Bind(
        ("J",),
        "J",
        DETAIL,
        "act('down')",
        "move down in the pin list (an unpinned ticket is pinned)",
    ),
    Bind(("x",), "x", DETAIL, "act('skip')", "skip (until unskip), or unskip a skipped ticket"),
    Bind(("c",), "c", DETAIL, "act('claim')", "claim with holder browse:<me.name> (again: renew)"),
    Bind(("u",), "u", DETAIL, "act('release')", "release this interface's own claim"),
    Bind(("U",), "U", DETAIL, "act('force')", "force-release any claim (asks first)"),
    Bind(("ctrl+r",), "ctrl+r", DETAIL, "act('rerank')", "re-rank every enabled board (slow)"),
    Bind(("o",), "o", DETAIL, "act('open')", "open the ticket's browse URL (this interface stays)"),
    Bind(("S",), "S", DETAIL, "act('select')", "select the ticket to start and quit"),
    Bind(("y",), "y", CONFIRM, "confirm", "force-release the claim shown"),
    Bind(("n", "escape"), "n, escape", CONFIRM, "cancel", "keep the claim (the default)"),
    Bind(("up", "k"), "up, k", VIEWS, "move(-1)", "previous view"),
    Bind(("down", "j"), "down, j", VIEWS, "move(1)", "next view"),
    Bind(("enter",), "enter", VIEWS, "apply", "apply the view (the list shows its query)"),
    Bind(("r",), "r", VIEWS, "rename", "rename the view (only views of config.d/50-views.yaml)"),
    Bind(
        ("x",),
        "x",
        VIEWS,
        "delete",
        "delete the view (asks: y confirms; only config.d/50-views.yaml)",
    ),
    Bind(("y",), "y", VIEWS, "confirm_delete", "confirm the delete"),
    Bind(("escape", "q"), "escape, q", VIEWS, "close", "close the picker"),
    Bind(
        ("escape",),
        "escape",
        NAME,
        "cancel",
        "cancel the name prompt (enter in the field confirms)",
    ),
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
    titles = {
        LIST: "List",
        DETAIL: "Detail pane",
        PANEL: "Query panel",
        ANY: "Anywhere",
        HELP: "This help",
        CONFIRM: "Force-release dialog",
        VIEWS: "Saved views picker",
        NAME: "View name prompt",
    }
    width = max(len(b.shown) for b in BINDINGS)
    lines: list[str] = []
    for context in (LIST, DETAIL, PANEL, VIEWS, NAME, ANY, HELP, CONFIRM):
        lines.append(titles[context])
        lines.extend(
            f"  {b.shown.ljust(width)}  {b.help}" for b in BINDINGS if b.context == context
        )
        lines.append("")
    return lines[:-1]
