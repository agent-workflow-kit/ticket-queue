"""The read commands on a large pool (#89): what they must not do, counted and not timed.

The costs are guarded by counting the expensive calls (a score computed, a row decoded, an accessor
built, a log line parsed), never by wall-clock time. The outputs are guarded by differential
tests: the same visible world with and without hidden tickets, at every page boundary.
"""

from __future__ import annotations

import json
import random
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.cmdhelpers import run
from tests.fakes import ticket
from tests.manualhelpers import CONFIG, config_file, seed
from tests.readhelpers import (
    ACTIVE,
    OLD,
    add_claim,
    add_pin,
    add_skip,
    mark_refreshed,
    seed_ok,
    set_account,
)
from tests.storedhelpers import stored
from ticket_queue import boardstate, model, ordering, render, scoring, ticketstore
from ticket_queue.hiddenrules import _FOLD, HiddenRules, _fold
from ticket_queue.store import Store

HIDDEN_CONFIG = CONFIG + "hidden:\n  projects: [SECRET]\n  labels: [private]\n"
TS = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class Counter:
    """Counts the calls of one module attribute (and keeps its behavior)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> None:
        self.calls = 0
        inner: Callable[..., Any] = getattr(module, name)

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            return inner(*args, **kwargs)

        monkeypatch.setattr(module, name, wrapper)


def pool(visible: int, *, eligible_every: int = 5) -> None:
    """``visible`` tickets over two boards; every ``eligible_every``-th has an active sprint."""
    set_account("acct-me")
    for i in range(1, visible + 1):
        board = "zeta" if i % 2 else "mid"
        if i % eligible_every == 0:
            seed_ok(f"AB-{i}", board=board)
        else:
            seed(f"AB-{i}", board=board)  # no sprint: the sprint rule excludes it
    mark_refreshed("zeta")
    mark_refreshed("mid")


# -- the scores nobody reads are not computed ----------------------------------------------------


def test_boards_computes_no_score_at_all(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pool(60)
    cfg = config_file(tmp_path)
    scores = Counter(monkeypatch, ordering, "score_ticket")
    code, _, _ = run(capsys, cfg, "boards", "--json")
    assert code == 0
    assert scores.calls == 0


def test_list_scores_only_the_candidates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pool(60)  # 12 eligible
    cfg = config_file(tmp_path)
    scores = Counter(monkeypatch, ordering, "score_ticket")
    code, out, _ = run(capsys, cfg, "list", "--limit", "1", "--json")
    assert code == 0
    assert json.loads(out)["total"] == 12
    assert scores.calls == 12


def test_show_of_an_excluded_ticket_scores_only_itself(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pool(60)
    cfg = config_file(tmp_path)
    scores = Counter(monkeypatch, ordering, "score_ticket")
    code, _, _ = run(capsys, cfg, "show", "AB-1", "--json")
    assert code == 0
    assert scores.calls == 1  # its own score: no set is ordered for an excluded ticket


def test_list_all_still_scores_every_ticket(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pool(30)
    cfg = config_file(tmp_path)
    scores = Counter(monkeypatch, ordering, "score_ticket")
    code, out, _ = run(capsys, cfg, "list", "--all", "--limit", "1000", "--json")
    assert code == 0
    assert json.loads(out)["total"] == 30  # the tail is ordered by score: all are read
    assert scores.calls >= 30


def test_list_without_a_query_builds_no_field_accessor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_queue import listquery

    pool(40)
    cfg = config_file(tmp_path)
    accessors = Counter(monkeypatch, listquery, "accessor")
    code, _, _ = run(capsys, cfg, "list", "--json")
    assert code == 0
    assert accessors.calls == 0
    code, _, _ = run(capsys, cfg, "list", "--query", "priority IS NOT NULL", "--json")
    assert code == 0
    assert accessors.calls >= 8  # a real query still reads every candidate


# -- every stored row is decoded once per command ------------------------------------------------


def test_boards_decodes_each_ticket_row_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pool count reuses the verdict the evaluation already got (a second pass over every
    member used to decode every row again)."""
    pool(80)
    cfg = config_file(tmp_path, HIDDEN_CONFIG)
    rows = Counter(monkeypatch, model, "from_row")
    code, out, _ = run(capsys, cfg, "boards", "--json")
    assert code == 0
    assert rows.calls <= 80 + 2  # one per ticket, plus at most the rows read to settle a warning
    assert [b["pool"] for b in json.loads(out)["boards"] if b["board"] in ("zeta", "mid")] == [
        40,
        40,
    ]


def test_list_runs_in_a_few_queries_not_one_per_ticket(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    pool(120)
    cfg = config_file(tmp_path)
    statements = [0]
    real = sqlite3.connect

    def counting(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real(*args, **kwargs)

        def trace(_sql: str) -> None:
            statements[0] += 1

        conn.set_trace_callback(trace)
        return conn

    monkeypatch.setattr(sqlite3, "connect", counting)
    code, _, _ = run(capsys, cfg, "list", "--json")
    assert code == 0
    assert statements[0] < 60  # was one SELECT per member row of every board (120 and more)


# -- the same answers ---------------------------------------------------------------------------


def test_lazy_score_is_the_score_ticket_value() -> None:
    t = stored("AB-7", priority={"name": "High", "rank": 2})
    settings = scoring.ScoreSettings.default()
    eager = scoring.score_ticket(t, settings, account_id=None, now=NOW)
    calls = [0]

    def compute() -> scoring.Score:
        calls[0] += 1
        return eager

    lazy = scoring.LazyScore(compute)
    assert calls[0] == 0
    assert (lazy.terms, lazy.exact, lazy.total) == (eager.terms, eager.exact, eager.total)
    assert calls[0] == 1  # computed once, however many fields are read


def test_lazy_score_equals_the_eager_score_both_ways() -> None:
    t = stored("AB-7", priority={"name": "High", "rank": 2})
    eager = scoring.score_ticket(t, scoring.ScoreSettings.default(), account_id=None, now=NOW)
    lazy = scoring.LazyScore(lambda: eager)
    other = scoring.score_ticket(
        stored("AB-8", priority={"name": "Low", "rank": 5}),
        scoring.ScoreSettings.default(),
        account_id=None,
        now=NOW,
    )
    assert eager == lazy
    assert lazy == eager
    assert hash(lazy) == hash(eager)
    assert lazy != other
    assert other != lazy


def test_rank_is_the_head_then_the_sorted_tail() -> None:
    cands = [
        ordering.make_candidate(
            stored(
                f"AB-{i}",
                priority={"name": "P", "rank": 1 + i % 5},
                sprints=[ACTIVE] if i % 2 else [],
                created=OLD,
            ),
            board="b",
            inputs=_inputs(),
            facts=_facts(),
            settings=scoring.ScoreSettings.default(),
            account_id=None,
            now=NOW,
            defer_score=bool(i % 3),
        )
        for i in range(1, 40)
    ]
    full = ordering.rank(cands)
    # an independent oracle: one full sort by the sort key, positions given in order to the
    # positioned candidates (rank is defined as rank_head + rank_tail, so it cannot check itself)
    ordered = sorted(cands, key=ordering._sort_key)
    expected: list[tuple[str, int, int | None]] = []
    place = 0
    for i, c in enumerate(ordered):
        if c.positioned:
            place += 1
        expected.append((c.ticket.key, i, place if c.positioned else None))
    assert 0 < place < len(cands)  # both a head and a tail are exercised
    assert [(r.candidate.ticket.key, r.order, r.position) for r in full] == expected
    head, rest = ordering.rank_head(cands)
    assert [
        (r.candidate.ticket.key, r.order, r.position)
        for r in head + ordering.rank_tail(len(head), rest)
    ] == expected
    eager = ordering.rank(
        [
            ordering.make_candidate(
                c.ticket,
                board="b",
                inputs=_inputs(),
                facts=_facts(),
                settings=scoring.ScoreSettings.default(),
                account_id=None,
                now=NOW,
            )
            for c in cands
        ]
    )
    assert [r.candidate.ticket.key for r in eager] == [r.candidate.ticket.key for r in full]


def _inputs() -> Any:
    from ticket_queue.rules import RuleInputs

    return RuleInputs.default(HiddenRules(), None)


def _facts() -> Any:
    from ticket_queue.rules import StoreFacts

    return StoreFacts()


def test_parse_ts_agrees_with_strptime() -> None:
    cases = [
        "2026-12-01T12:00:00Z",
        "2026-02-29T00:00:00Z",  # not a leap year
        "2028-02-29T23:59:59Z",
        "2026-13-01T00:00:00Z",
        "2026-00-10T00:00:00Z",
        "2026-12-32T00:00:00Z",
        "2026-12-01T24:00:00Z",
        "2026-12-01T12:60:00Z",
        "2026-12-01T12:00:60Z",
        "0000-01-01T00:00:00Z",
        "0001-01-01T00:00:00Z",
        "9999-12-31T23:59:59Z",
        "2026-12-01T12:00:00z",
        "2026-12-01 12:00:00Z",
        "２０２６-12-01T12:00:00Z",  # full-width digits are not the pattern's [0-9]
        "2026-12-01T12:00:00Z\n",
        "",
        None,
        20261201,
    ]
    for raw in cases:
        want: datetime | None
        try:
            if not isinstance(raw, str) or not re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", raw
            ):
                want = None
            else:
                want = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        except ValueError:
            want = None
        assert scoring.parse_ts(raw) == want, raw


def test_sanitize_line_fast_path_agrees_with_the_full_renderer() -> None:
    rng = random.Random(89)
    alphabet = (
        [chr(c) for c in range(0, 0x90)]
        + ["é", "中", "\u202e", "\u200d", "\u0301", " ", "\xa0", "\ud7ff", "\U0001f600"]
        + ["<", ">", "[", "]", "{", "}", "&", "'", '"']
    )
    for _ in range(3000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 40)))
        for limit in (None, 0, 1, 5, 20, 1000):
            assert render.sanitize_line(text, max_chars=limit) == render._render(
                text, multiline=False, max_chars=limit, max_line_width=None
            ), (text, limit)
    plain = "plain ascii text ~!@#$%^&*()_+-=`"
    assert render.sanitize_line(plain) == plain
    assert render.sanitize_line(plain, max_chars=len(plain)) == plain
    assert render.sanitize_line(plain, max_chars=len(plain) - 1).endswith("…")


def test_ascii_fold_agrees_with_the_character_loop() -> None:
    def reference(text: str) -> str:
        return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in text)

    rng = random.Random(7)
    alphabet = [chr(c) for c in range(0, 0x180)] + ["İ", "ẞ", "Σ", "K", "中", "\U0001f600"]
    for _ in range(3000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 30)))
        assert _fold(text) == reference(text), text
    assert "İ".lower() != "İ"  # str.lower would change it: the fold must not
    assert _fold("İ") == "İ" and _FOLD[ord("A")] == ord("a")


# -- --skipped and --claimed sort only what they keep ------------------------------------------

CLAIMED = ("AB-3", "AB-10", "AB-17", "AB-44")
SKIPPED = ("AB-4", "AB-10", "AB-25", "AB-33", "AB-58")


def skip_claim_pool() -> None:
    """60 tickets (12 eligible) with ties in score, claims and skips on the head and the tail."""
    set_account("acct-me")
    for i in range(1, 61):
        board = "zeta" if i % 2 else "mid"
        over: dict[str, Any] = {"priority": {"name": "P", "rank": 1 + i % 3}}
        (seed_ok if i % 5 == 0 else seed)(f"AB-{i}", board=board, **over)
    for key in CLAIMED:
        add_claim(key)
    for key in SKIPPED:
        add_skip(key)
    add_pin("AB-15", 1)
    add_pin("AB-33", 2)  # a pin on an ineligible ticket
    mark_refreshed("zeta")
    mark_refreshed("mid")


def test_skipped_and_claimed_score_only_the_candidates_and_what_they_keep(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_claim_pool()
    cfg = config_file(tmp_path)
    scores = Counter(monkeypatch, ordering, "score_ticket")
    code, out, _ = run(capsys, cfg, "list", "--skipped", "--limit", "1", "--json")
    assert code == 0
    assert json.loads(out)["total"] == len(SKIPPED)
    # only the skipped tickets are ordered (they have no position, so no candidate is scored):
    # never the 48 other tickets of the tail
    assert scores.calls == len(SKIPPED)
    scores.calls = 0
    code, out, _ = run(capsys, cfg, "list", "--claimed", "--limit", "1", "--json")
    assert code == 0
    assert json.loads(out)["total"] == len(CLAIMED)
    assert scores.calls == len(CLAIMED)
    scores.calls = 0
    code, out, _ = run(capsys, cfg, "list", "--skipped", "--claimed", "--json")
    assert code == 0
    assert json.loads(out)["total"] == len(set(SKIPPED) | set(CLAIMED))
    assert scores.calls == len(set(SKIPPED) | set(CLAIMED))


def test_ranked_where_equals_the_full_order_filtered_even_for_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``keep`` accepting a candidate (no command does) takes the head: still the filtered full
    order, with ``order`` rising along the list."""
    from ticket_queue import readview
    from ticket_queue.cli import _context

    skip_claim_pool()
    cfg = config_file(tmp_path)
    ctx = _context(["--config", str(cfg), "list"])
    with Store.open() as store, store.read() as conn:
        view = readview.load(conn, ctx, datetime.now(UTC), readview.select_boards(ctx))
        for keep in (
            lambda j: True,
            lambda j: j.claim is not None or j.pin is not None,
            lambda j: False,
        ):
            got = view.ranked_where(keep)
            want = [r for r in view.ranked if keep(view.of(r))]
            assert [(r.candidate.ticket.key, r.position) for r in got] == [
                (r.candidate.ticket.key, r.position) for r in want
            ]
            assert [r.order for r in got] == sorted(r.order for r in got)


@pytest.mark.parametrize("flags", [("--skipped",), ("--claimed",), ("--skipped", "--claimed")])
@pytest.mark.parametrize("query", [None, "priority IS NOT NULL", "ORDER BY key DESC"])
def test_skipped_and_claimed_are_the_full_order_filtered(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: tuple[str, ...],
    query: str | None,
) -> None:
    """The full-sort oracle: ``list --all`` in the same order, kept by the skip / claim sets."""
    skip_claim_pool()
    cfg = config_file(tmp_path)
    keep: set[str] = set()
    if "--skipped" in flags:
        keep |= set(SKIPPED)
    if "--claimed" in flags:
        keep |= set(CLAIMED)
    extra = () if query is None else ("--query", query)
    code, out, _ = run(capsys, cfg, "list", "--all", *extra, "--limit", "1000", "--json")
    assert code == 0
    oracle = [t for t in json.loads(out)["tickets"] if t["key"] in keep]
    assert len(oracle) == len(keep)
    n = len(oracle)
    for limit in (1, 2, n - 1, n, n + 1, 1000):
        code, out, _ = run(capsys, cfg, "list", *flags, *extra, "--limit", str(limit), "--json")
        assert code == 0
        data = json.loads(out)
        assert [t["key"] for t in data["tickets"]] == [t["key"] for t in oracle[:limit]], limit
        assert sanitize(data["tickets"]) == sanitize(oracle[:limit]), limit  # two clock reads
        assert (data["total"], data["count"]) == (n, min(limit, n)), limit
    assert all(t["position"] is None for t in oracle)  # a live claim or skip is a hard rule


# -- hidden tickets, at every page boundary -----------------------------------------------------


def build_world(world: Path, monkeypatch: pytest.MonkeyPatch, *, with_hidden: bool) -> Path:
    """30 visible tickets (a third eligible); with ``with_hidden`` 14 hidden ones that sort first,
    last and in the middle of the order (tombstones, a hidden project, a hidden label)."""
    monkeypatch.setenv("XDG_STATE_HOME", str(world / "state"))
    set_account("acct-me")
    for i in range(1, 31):
        board = "zeta" if i % 2 else "mid"
        over: dict[str, Any] = {"priority": {"name": "P", "rank": 1 + i % 4}}
        if i % 3 == 0:
            seed_ok(f"AB-{i}", board=board, **over)
        else:
            seed(f"AB-{i}", board=board, **over)
    add_claim("AB-3")
    add_skip("AB-6")
    add_pin("AB-9", 1 if not with_hidden else 3)
    if with_hidden:
        top = {"priority": {"name": "Highest", "rank": 1}}
        low = {"priority": {"name": "Lowest", "rank": 5}}
        for i, over in enumerate([top, top, low, low, {}], start=1):
            seed_ok(f"SECRET-{i}", board="zeta" if i % 2 else "mid", **over)  # a hidden project
        for i in range(1, 5):
            seed_ok(f"AB-{100 + i}", board="zeta", labels=["private"], **top)  # a hidden label
            seed_ok(f"AB-{200 + i}", board="mid", labels=["x", "private"], **low)
        raw = ticket("SECRET-9")
        with Store.open() as store, store.write() as tx:
            ticketstore.write_ticket(
                tx,
                raw,
                read_at=datetime.now(UTC) - timedelta(hours=1),
                hidden=HiddenRules(projects=["SECRET"]),
                board="zeta",
            )  # a tombstone
        add_pin("SECRET-1", 1)
        add_pin("AB-101", 2)
        add_skip("AB-201")
    mark_refreshed("zeta")
    mark_refreshed("mid")
    return config_file(world, HIDDEN_CONFIG)


def sanitize(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: sanitize(v) for k, v in value.items() if not k.endswith(("_s", "_ms"))}
    if isinstance(value, list):
        return [sanitize(v) for v in value]
    if isinstance(value, str):
        return TS.sub("<ts>", value)
    return value


def read_all(
    cfg: Path, capsys: pytest.CaptureFixture[str], argvs: list[tuple[str, ...]]
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for argv in argvs:
        code, text, err = run(capsys, cfg, *argv, "--json")
        out[" ".join(argv)] = (code, sanitize(json.loads(text)) if text.strip() else None, err)
    return out


def test_hidden_tickets_change_no_page_of_any_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    argvs: list[tuple[str, ...]] = []
    for limit in (1, 2, 9, 10, 11, 29, 30, 31):  # the candidates are 10; all are 30 or 29
        argvs += [
            ("list", "--limit", str(limit)),
            ("list", "--all", "--limit", str(limit)),
            ("list", "--query", "priority IS NOT NULL", "--limit", str(limit)),
            ("list", "--query", "ORDER BY key DESC", "--all", "--limit", str(limit)),
            ("list", "--board", "zeta", "--limit", str(limit)),
            ("list", "--board", "mid", "--all", "--limit", str(limit)),
            ("list", "--skipped", "--limit", str(limit)),
            ("list", "--claimed", "--limit", str(limit)),
            ("list", "--skipped", "--claimed", "--limit", str(limit)),
        ]
    argvs += [
        ("list", "--claimed"),
        ("list", "--skipped"),
        ("boards",),
        ("next",),
        ("claims",),
        ("show", "AB-3"),
        ("show", "AB-9"),
        ("why", "AB-9"),
        ("why", "AB-12"),
    ]
    plain = read_all(build_world(tmp_path / "a", monkeypatch, with_hidden=False), capsys, argvs)
    hidden = read_all(build_world(tmp_path / "b", monkeypatch, with_hidden=True), capsys, argvs)
    assert hidden.keys() == plain.keys()
    different = [k for k in plain if plain[k] != hidden[k]]
    assert not different, [(k, plain[k], hidden[k]) for k in different]
    assert plain["list --limit 1"][1]["tickets"], "the world must have candidates"


@pytest.mark.parametrize("name", ["SECRET-1", "SECRET-9", "AB-101", "AB-201"])
def test_a_hidden_ticket_is_never_shown_after_the_shortcuts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    cfg = build_world(tmp_path / "w", monkeypatch, with_hidden=True)
    for argv in (("show", name), ("why", name)):
        code, out, err = run(capsys, cfg, *argv, "--json")
        assert code == 20
        assert "is hidden" in err + out
    code, out, _ = run(capsys, cfg, "list", "--all", "--limit", "1000", "--json")
    listed = {t["key"] for t in json.loads(out)["tickets"]}
    assert name not in listed
    assert not any(k.startswith("SECRET-") for k in listed)


def test_the_pool_count_with_known_verdicts_equals_the_full_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pool_summary`` with the verdicts of the evaluation gives what its own pass gives, for
    every board, including a member row it cannot decode and a member with no ticket row."""
    build_world(tmp_path / "w", monkeypatch, with_hidden=True)
    cfg_hidden = HiddenRules(projects=["SECRET"], labels=["private"])
    with Store.open() as store, store.read() as conn:
        known = {
            (r[0], r[1]): boardstate.is_hidden(model.load_ticket(conn, r[0], r[1]), cfg_hidden)  # type: ignore[arg-type]
            for r in conn.execute("SELECT site, key FROM tickets")
        }
        for board in ("zeta", "mid", "nope"):
            assert boardstate.pool_summary(conn, board, cfg_hidden, known) == (
                boardstate.pool_summary(conn, board, cfg_hidden)
            )
    assert any(known.values()) and not all(known.values())


def test_a_hidden_member_of_a_board_that_was_not_evaluated_is_not_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The ticket is owned by ``zeta`` (first enabled board), a member of ``mid`` too and of the
    disabled ``alpha``; ``list --board mid`` never evaluates it, so ``mid``'s pool count must take
    the full hidden check: the answers equal those of a world without the ticket."""

    def world(root: Path, *, with_hidden: bool) -> Path:
        monkeypatch.setenv("XDG_STATE_HOME", str(root / "state"))
        for i in range(1, 4):
            seed_ok(f"AB-{i}", board="mid")
        if with_hidden:
            for board in ("zeta", "mid", "alpha"):
                seed("SECRET-1", board=board)
        mark_refreshed("zeta")
        mark_refreshed("mid")
        return config_file(root, HIDDEN_CONFIG)

    argvs: list[tuple[str, ...]] = [
        ("boards",),
        ("list", "--board", "mid"),
        ("list", "--board", "mid", "--all"),
    ]
    plain = read_all(world(tmp_path / "a", with_hidden=False), capsys, argvs)
    hidden = read_all(world(tmp_path / "b", with_hidden=True), capsys, argvs)
    assert hidden == plain
    assert plain["boards"][1]["boards"], "the world must have boards"


def test_list_scores_with_the_owner_boards_weights_and_the_sites_account(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The lazy score of ``list`` uses the board's own settings and the account of the site: its
    order and totals equal the eager ``rank`` over candidates built with the real ones."""
    from ticket_queue.config import load_config
    from ticket_queue.rules import RuleInputs

    set_account("acct-me")
    mine = {"account_id": "acct-me", "display_name": "Me"}
    theirs = {"account_id": "acct-other", "display_name": "Other"}
    for i in range(1, 9):
        over: dict[str, Any] = {
            "priority": {"name": "P", "rank": 1 + i % 5},
            "assignee": mine if i % 3 == 0 else theirs if i % 3 == 1 else None,
        }
        (seed_ok if i % 4 else seed)(f"AB-{i}", board="zeta", **over)
    mark_refreshed("zeta")
    text = CONFIG.replace(
        "  zeta:\n", "  zeta:\n    weights: {assignee: 60, priority: 3, age: 0}\n"
    )
    cfg_path = config_file(tmp_path, text)
    code, out, _ = run(capsys, cfg_path, "list", "--all", "--limit", "100", "--json")
    assert code == 0
    got = [(t["key"], t["score"]) for t in json.loads(out)["tickets"]]
    cfg = load_config(cfg_path, env={})
    settings = scoring.ScoreSettings.from_board(cfg.boards["zeta"])
    assert settings != scoring.ScoreSettings.default()
    with Store.open() as store, store.read() as conn:
        tickets = list(model.load_all(conn))
    expected = ordering.rank(
        ordering.make_candidate(
            t,
            board="zeta",
            inputs=RuleInputs.for_board(cfg.boards["zeta"], HiddenRules(), "acct-me"),
            facts=_facts(),
            settings=settings,
            account_id="acct-me",
            now=datetime.now(UTC),
        )
        for t in tickets
    )
    want = [(r.candidate.ticket.key, float(r.candidate.score.total)) for r in expected]
    assert got == want
    assert len({score for _, score in got}) > 3  # the weights moved the totals apart


def test_estimate_ambiguous_agrees_with_and_without_known_verdicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for i in range(1, 6):
        seed_ok(f"AB-{i}", board="zeta", incomplete=["estimate"])
    hidden = HiddenRules()
    with Store.open() as store, store.read() as conn:
        known = {(r[0], r[1]): False for r in conn.execute("SELECT site, key FROM tickets")}
        assert boardstate.pool_summary(conn, "zeta", hidden) == (5, True)
        assert boardstate.pool_summary(conn, "zeta", hidden, known) == (5, True)
    seed_ok("AB-6", board="zeta")  # one member reads its estimate: no longer ambiguous
    with Store.open() as store, store.read() as conn:
        known = {(r[0], r[1]): False for r in conn.execute("SELECT site, key FROM tickets")}
        assert boardstate.pool_summary(conn, "zeta", hidden) == (6, False)
        assert boardstate.pool_summary(conn, "zeta", hidden, known) == (6, False)
