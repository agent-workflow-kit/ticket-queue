"""The detail pane's data (issue #40): the same view as ``show`` and ``why``, bounded and safe."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.detailhelpers import comment_calls, scenario, with_comments
from tests.fakes import FakeBins, ticket
from tests.manualhelpers import dump
from tests.readhelpers import add_claim, add_pin, seed_ok
from tests.test_hidden_side_channel import HIDDEN_CONFIG, tombstone
from tests.tuihelpers import HOSTILE_TITLES, make_ctx
from ticket_queue import cmd_why, ticketout
from ticket_queue.exitcodes import TqError
from ticket_queue.tui import detail

CTX_SITE = "main"


def test_sections_are_the_lines_show_and_why_print(tmp_path: Path) -> None:
    seed_ok("AB-1", description="first line\nsecond line")
    ctx = make_ctx(tmp_path)
    d = detail.load(ctx, "main:AB-1")
    assert d is not None and d.ref == "main:AB-1"
    assert list(d.sections) == ["facts", "description", "score", "links", "history"]
    assert d.sections["description"] == ["first line", "second line"]
    assert d.sections["facts"][0].startswith("main:AB-1 ")
    assert any(line.startswith("signals:") for line in d.sections["score"])
    assert d.sections["history"] == ["(nothing recorded)"]


def test_the_score_section_equals_the_why_text(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from ticket_queue.store import Store

    seed_ok("AB-1")
    ctx = make_ctx(tmp_path)
    when = datetime.now(UTC)
    with Store.open(now=when) as store, store.read() as conn:
        data, o = cmd_why.why_data(conn, ctx, when, "main:AB-1")
    d = detail.load(ctx, "main:AB-1", when)
    assert d is not None
    assert d.sections["score"] == cmd_why.why_text(data).splitlines()
    assert d.sections["facts"][: len(ticketout.show_lines(o, data["refreshed_at"]))] == (
        ticketout.show_lines(o, data["refreshed_at"])
    )


def test_a_missing_and_a_hidden_ticket_are_the_same_answer_and_nothing_is_written(
    tmp_path: Path,
) -> None:
    seed_ok("AB-1")
    tombstone("SECRET-1")
    seed_ok("SECRET-2")  # stored visible, but the current config hides its project
    ctx = make_ctx(tmp_path, config=HIDDEN_CONFIG)
    before = dump()
    assert detail.load(ctx, "main:SECRET-1") is None
    assert detail.load(ctx, "main:SECRET-2") is None
    assert detail.load(ctx, "main:NOPE-9") is None
    assert detail.load(ctx, "main:AB-1") is not None
    assert dump() == before


def test_no_store_is_no_detail(tmp_path: Path) -> None:
    assert detail.load(make_ctx(tmp_path), "main:AB-1") is None


def test_a_hostile_ticket_is_printable_in_every_section(tmp_path: Path) -> None:
    import unicodedata

    for i, text in enumerate(HOSTILE_TITLES, start=1):
        seed_ok(
            f"AB-{i}",
            title=text,
            description=text * 3,
            labels=[text],
            status={"name": text, "category": "new"},
            epic={"key": "EP-1", "title": text},
            parent={"key": "AB-99", "title": text, "type": {"name": "Epic", "subtask": False}},
        )
    add_claim("AB-1", holder="\x1b[31mred")
    add_pin("AB-2", 1)
    ctx = make_ctx(tmp_path)
    for i in range(1, len(HOSTILE_TITLES) + 1):
        d = detail.load(ctx, f"main:AB-{i}")
        assert d is not None
        for lines in d.sections.values():
            for line in lines:
                assert "\n" not in line
                assert all(unicodedata.category(c) not in {"Cc", "Cf", "Cs", "Co"} for c in line)


def test_a_huge_description_is_cut_with_a_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the store keeps 8 KiB; the pane's own guard (64 KiB) is lowered to see it work
    monkeypatch.setattr(detail, "DESCRIPTION_MAX", 100)
    seed_ok("AB-1", description="x" * 5000)
    d = detail.load(make_ctx(tmp_path), "main:AB-1")
    assert d is not None
    assert d.sections["description"][-1] == "(4900 more characters)"
    assert sum(len(x) for x in d.sections["description"]) < 200


def test_history_lists_the_tickets_records_only(tmp_path: Path) -> None:
    from ticket_queue import logs

    seed_ok("AB-1")
    seed_ok("AB-2")
    ctx = make_ctx(tmp_path)
    log = logs.LogFile.from_config(ctx.cfg)
    from ticket_queue.store import Store

    with Store.open() as store, store.write() as tx:
        for key, pos in (("AB-1", 1), ("AB-2", 2), ("AB-1", 3)):
            tx.append_log(
                log,
                {
                    "event": "pin",
                    "actor": "human:t",
                    "actor_source": "flag",
                    "decision_ids": [],
                    "key": key,
                    "site": "main",
                    "requested_keys": [],
                    "labels": [],
                    "tty": False,
                    "pin_position": pos,
                    "expires_at": None,
                },
            )
    d = detail.load(ctx, "main:AB-1")
    assert d is not None
    lines = d.sections["history"]
    assert len(lines) == 2 and all(" pin " in x for x in lines)
    assert "pin_position=3" in lines[-1]


# -- comments ------------------------------------------------------------------------------


def test_comments_are_read_with_get_comments_10(tmp_path: Path, fakebin: FakeBins) -> None:
    scenario(fakebin, with_comments("AB-1", ["hello", "world\nline2"]))
    got = detail.load_comments(make_ctx(tmp_path).cfg, "main", "AB-1")
    assert got.lines[0].startswith("Ann  2026-11-03")
    assert "  hello" in got.lines and "  line2" in got.lines
    [call] = comment_calls(fakebin)
    assert call[call.index("--comments") + 1] == "10"


def test_hostile_comment_text_is_sanitized(tmp_path: Path, fakebin: FakeBins) -> None:
    bodies = [t for t in HOSTILE_TITLES]
    scenario(fakebin, with_comments("AB-1", bodies[:5]))
    got = detail.load_comments(make_ctx(tmp_path).cfg, "main", "AB-1")
    for line in got.lines:
        assert "\x1b" not in line and "‮" not in line and "\x00" not in line


def test_a_comment_over_8_kib_is_cut_with_a_count(tmp_path: Path, fakebin: FakeBins) -> None:
    scenario(fakebin, with_comments("AB-1", ["a" * (detail.COMMENT_MAX + 77)]))
    got = detail.load_comments(make_ctx(tmp_path).cfg, "main", "AB-1")
    assert "  (77 more characters)" in got.lines


def test_the_pane_total_is_64_kib(tmp_path: Path, fakebin: FakeBins) -> None:
    scenario(fakebin, with_comments("AB-1", ["b" * detail.COMMENT_MAX] * 10, total=14))
    got = detail.load_comments(make_ctx(tmp_path).cfg, "main", "AB-1")
    assert sum(len(x) for x in got.lines) < detail.COMMENTS_MAX + 2000
    assert any(x.endswith("more characters)") and not x.startswith(" ") for x in got.lines)


def test_more_comments_than_shown_are_counted(tmp_path: Path, fakebin: FakeBins) -> None:
    scenario(fakebin, with_comments("AB-1", ["x"], total=12))
    assert detail.load_comments(make_ctx(tmp_path).cfg, "main", "AB-1").lines[-1] == (
        "(11 more comments)"
    )


def test_a_ticketctl_failure_is_an_error_not_a_crash(tmp_path: Path, fakebin: FakeBins) -> None:
    scenario(fakebin, ticket("AB-1"))
    with pytest.raises(TqError):
        detail.load_comments(make_ctx(tmp_path).cfg, "main", "ZZ-1")


@pytest.mark.parametrize(
    "shape",
    [
        {"items": "no", "total": "x"},
        {"items": [1, None, {"body": 5}], "total": -1},
        {"items": [{"body": "ok", "author": "bad"}]},
    ],
)
def test_malformed_comment_blocks_do_not_crash(shape: object) -> None:
    items = shape["items"] if isinstance(shape, dict) else []  # type: ignore[index]
    lines = detail._comment_lines(items if isinstance(items, list) else [], 0)
    assert isinstance(lines, list) and lines


def test_the_cache_keeps_50_entries_least_recently_used_first() -> None:
    cache = detail.CommentCache()
    for n in range(50):
        cache.put(("main", f"AB-{n}", "u"), detail.Comments((str(n),)))
    assert cache.get(("main", "AB-0", "u")) is not None  # touched: AB-1 is now the oldest
    cache.put(("main", "AB-50", "u"), detail.Comments(("50",)))
    assert len(cache) == 50
    assert cache.get(("main", "AB-1", "u")) is None
    assert cache.get(("main", "AB-0", "u")) is not None
    assert cache.get(("main", "AB-0", "other")) is None  # another ``updated`` is another entry
    cache.drop_ticket("main", "AB-0")
    assert cache.get(("main", "AB-0", "u")) is None
    cache.clear()
    assert len(cache) == 0


# -- the re-read ---------------------------------------------------------------------------


def test_reread_stores_the_live_ticket_through_the_writer(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_ok("AB-1", title="old title")
    scenario(fakebin, ticket("AB-1", title="live title", updated="2026-11-09T10:00:00Z"))
    ctx = make_ctx(tmp_path)
    assert detail.reread(ctx, "main", "AB-1") == ("main", "AB-1")
    d = detail.load(ctx, "main:AB-1")
    assert d is not None and "live title" in d.sections["facts"][0]
    assert d.updated == "2026-11-09T10:00:00Z"


def test_reread_of_a_ticket_the_config_hides_tombstones_it(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    seed_ok("SECRET-1")
    scenario(fakebin, ticket("SECRET-1"))
    ctx = make_ctx(tmp_path, config=HIDDEN_CONFIG)
    detail.reread(ctx, "main", "SECRET-1")
    assert detail.load(ctx, "main:SECRET-1") is None


def test_reread_failure_raises_and_changes_nothing(tmp_path: Path, fakebin: FakeBins) -> None:
    seed_ok("AB-1")
    scenario(fakebin, ticket("AB-2"))
    before = dump()
    with pytest.raises(TqError):
        detail.reread(make_ctx(tmp_path), "main", "AB-1")
    assert dump() == before


def test_history_stops_at_the_first_record_when_asked(tmp_path: Path) -> None:
    from ticket_queue import logs
    from ticket_queue.store import Store

    seed_ok("AB-1")
    ctx = make_ctx(tmp_path)
    log = logs.LogFile.from_config(ctx.cfg)
    with Store.open() as store, store.write() as tx:
        for pos in (1, 2, 3):
            tx.append_log(
                log,
                {
                    "event": "pin", "actor": "human:t", "actor_source": "flag",
                    "decision_ids": [], "key": "AB-1", "site": "main", "requested_keys": [],
                    "labels": [], "tty": False, "pin_position": pos, "expires_at": None,
                },
            )  # fmt: skip
    checks: list[int] = []

    def stop() -> bool:
        checks.append(1)
        return True

    assert detail.history(ctx.cfg, "main", "AB-1", should_stop=stop) == []
    assert len(checks) == 1
    assert len(detail.history(ctx.cfg, "main", "AB-1")) == 3


def test_fourteen_comments_show_the_newest_ten_and_count_the_rest(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    bodies = [f"body{i:02d}" for i in range(14)]
    scenario(fakebin, with_comments("AB-1", bodies))
    got = detail.load_comments(make_ctx(tmp_path).cfg, "main", "AB-1")
    text = "\n".join(got.lines)
    assert "body03" not in text and "body04" in text and "body13" in text
    assert got.lines[-1] == "(4 more comments)"


def test_a_ticket_without_a_comments_block_has_no_comments(
    tmp_path: Path, fakebin: FakeBins
) -> None:
    scenario(fakebin, ticket("AB-1"))
    got = detail.load_comments(make_ctx(tmp_path).cfg, "main", "AB-1")
    assert got.lines == ("(no comments)",) or list(got.lines) == ["(no comments)"]
