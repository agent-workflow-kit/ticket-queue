"""The list state: cursor, scroll, sort, markers and refresh survival (issue #39)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from ticket_queue.tui import columns
from ticket_queue.tui.rows import Row
from ticket_queue.tui.snapshot import Request, Snapshot
from ticket_queue.tui.state import ListState

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def mk(key: str, *, updated: str = "u1", score: str = "1") -> Row:
    values = {"key": key, "score": Decimal(score), "pos": 1, "title": key.lower()}
    return Row("main", key, "zeta", True, 1, values, "", updated=updated)


def snap(*rows: Row) -> Snapshot:
    return Snapshot(Request(), NOW, list(rows), len(rows), 0, [])


def test_the_cursor_is_clamped_and_the_view_follows_it() -> None:
    st = ListState()
    st.replace(snap(*[mk(f"AB-{i}") for i in range(1, 31)]))
    st.move(-5)
    assert st.cursor == 0
    st.move(100)
    assert st.cursor == 29
    st.fit_view(10)
    assert st.top == 20
    st.home()
    st.fit_view(10)
    assert (st.cursor, st.top) == (0, 0)
    st.end()
    assert st.cursor == 29


def test_an_empty_list_has_no_cursor_row_and_moves_are_harmless() -> None:
    st = ListState()
    st.replace(snap())
    st.move(3)
    st.home()
    st.end()
    st.fit_view(0)
    assert st.current is None and st.cursor == 0 and st.top == 0


def test_a_refresh_keeps_the_cursor_on_the_same_ticket() -> None:
    st = ListState()
    st.replace(snap(mk("AB-1"), mk("AB-2"), mk("AB-3")))
    st.move(1)
    st.replace(snap(mk("AB-9"), mk("AB-1"), mk("AB-2"), mk("AB-3")))
    assert st.current_ref == "main:AB-2"


def test_when_the_ticket_left_the_list_the_cursor_keeps_its_index() -> None:
    st = ListState()
    st.replace(snap(mk("AB-1"), mk("AB-2"), mk("AB-3")))
    st.move(2)
    st.replace(snap(mk("AB-1")))
    assert st.cursor == 0 and st.current_ref == "main:AB-1"


def test_the_offset_and_the_sort_survive_a_refresh() -> None:
    st = ListState()
    st.replace(snap(mk("AB-1", score="3"), mk("AB-2", score="1")))
    st.scroll_columns(2)
    st.sort_on("score")
    st.replace(snap(mk("AB-3", score="2"), mk("AB-1", score="3"), mk("AB-2", score="1")))
    assert st.offset == 2
    assert [r.key for r in st.rows] == ["AB-2", "AB-3", "AB-1"]


def test_the_column_offset_is_bounded() -> None:
    st = ListState()
    st.scroll_columns(-4)
    assert st.offset == 0
    st.scroll_columns(500)
    assert st.offset == len(columns.SCROLLING) - 1


def test_sort_on_a_second_press_reverses_and_a_new_column_starts_ascending() -> None:
    st = ListState()
    st.replace(snap(mk("AB-1", score="2"), mk("AB-2", score="1"), mk("AB-3", score="3")))
    st.sort_on("score")
    assert [r.key for r in st.rows] == ["AB-2", "AB-1", "AB-3"] and st.arrow("score") == "▲"
    st.sort_on("score")
    assert [r.key for r in st.rows] == ["AB-3", "AB-1", "AB-2"] and st.arrow("score") == "▼"
    st.sort_on("key")
    assert st.sort_desc is False and st.arrow("score") == ""


def test_sorting_keeps_the_cursor_on_its_ticket() -> None:
    st = ListState()
    st.replace(snap(mk("AB-1", score="2"), mk("AB-2", score="1")))
    st.move(1)  # AB-2
    st.sort_on("score")
    assert st.current_ref == "main:AB-2"


def test_clearing_the_sort_restores_the_query_order() -> None:
    st = ListState()
    s = snap(mk("AB-1", score="2"), mk("AB-2", score="1"))
    st.replace(s)
    st.sort_on("score")
    st.clear_sort(s)
    assert [r.key for r in st.rows] == ["AB-1", "AB-2"] and st.sort_column is None


def test_a_changed_updated_marks_the_row_until_the_cursor_reaches_it() -> None:
    st = ListState()
    st.replace(snap(mk("AB-1"), mk("AB-2")))
    assert st.changed == set()
    st.replace(snap(mk("AB-1"), mk("AB-2", updated="u2")))
    assert st.changed == {"main:AB-2"} and st.note(st.rows[1]) == "[changed]"
    st.move(1)
    assert st.changed == set() and st.note(st.rows[1]) == ""


def test_the_row_under_the_cursor_is_not_marked_by_a_refresh() -> None:
    st = ListState()
    st.replace(snap(mk("AB-1")))
    st.replace(snap(mk("AB-1", updated="u2")))
    assert st.changed == set()


def test_a_new_ticket_is_not_changed_and_a_returning_one_is() -> None:
    st = ListState()
    st.replace(snap(mk("AB-1"), mk("AB-2")))
    st.replace(snap(mk("AB-1")))
    st.replace(snap(mk("AB-1"), mk("AB-3"), mk("AB-2", updated="u9")))
    assert st.changed == {"main:AB-2"}


def test_the_header_cursor_moves_and_stays_inside_the_sortable_columns() -> None:
    st = ListState()
    st.toggle_header()
    st.move_header(-3)
    assert st.header_column == "key"
    st.move_header(100)
    assert st.header_column == columns.SORTABLE[-1]
    st.toggle_header()
    assert st.header_column is None


def test_focus_ticket_by_key_and_by_site() -> None:
    st = ListState()
    st.replace(snap(mk("AB-1"), mk("AB-2")))
    assert st.focus_ticket(None, "AB-2") and st.current_ref == "main:AB-2"
    assert not st.focus_ticket("other", "AB-1") and st.current_ref == "main:AB-2"
    assert not st.focus_ticket(None, "ZZ-9")


def test_every_row_carries_the_refreshing_note_while_a_refresh_runs() -> None:
    st = ListState()
    st.replace(snap(mk("AB-1"), mk("AB-2")))
    assert [st.note(r) for r in st.rows] == ["", ""] and st.widths["note"] == 0
    st.set_refreshing(True)
    assert [st.note(r) for r in st.rows] == ["[refreshing]"] * 2
    assert st.widths["note"] == len("[refreshing]")
    st.set_refreshing(False)
    assert [st.note(r) for r in st.rows] == ["", ""] and st.widths["note"] == 0


def test_the_refreshing_note_sits_before_the_stale_and_changed_notes() -> None:
    row = mk("AB-1")
    row.stale_code = "rate_limited"
    st = ListState()
    st.replace(snap(row))
    st.set_refreshing(True)
    assert st.note(row) == "[refreshing] [stale: rate_limited]"


def test_the_status_line_shows_the_marker_with_or_without_a_message() -> None:
    from ticket_queue.tui import view

    st = ListState()
    s = snap(mk("AB-1"))
    st.replace(s)
    assert "[refreshing]" in view.status_line(s, st, None, "", refreshing=True)
    assert view.status_line(s, st, None, "a note", refreshing=True) == "a note  [refreshing]"
    assert "[refreshing]" not in view.status_line(s, st, None, "a note")
