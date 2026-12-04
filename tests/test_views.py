"""Saved views: lenient parsing, layering and ``load_config`` (issue #45, no Textual)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.cmdhelpers import write_config
from ticket_queue import views
from ticket_queue.config import load_config, reload_views, validate_config
from ticket_queue.exitcodes import TqError


def one(entry: Any) -> views.ViewSet:
    return views.build([("config.yaml", [entry])])


def test_a_valid_view_is_kept() -> None:
    found = one({"name": "My open", "query": "mine AND NOT blocked ORDER BY score DESC"})
    assert [(v.name, v.query, v.source) for v in found.views] == [
        ("My open", "mine AND NOT blocked ORDER BY score DESC", "config.yaml")
    ]
    assert found.notes == ()
    assert found.summary() == ""


@pytest.mark.parametrize(
    "name",
    ["a", "x" * 40, "Épique 1", "中文视图", "sprint-1_a.b c", "٣ arabic digit"],
)
def test_names_of_any_script_are_accepted(name: str) -> None:
    assert views.name_problem(name) is None


@pytest.mark.parametrize(
    "name",
    [
        "",
        "x" * 41,
        " lead",
        "trail ",
        "-dash",
        "a/b",
        "a'b",
        "a;b",
        "a\nb",
        "a\x1b[31mb",
        "a‮b",  # bidi override
        "a​b",  # zero width space
        "a\x00b",
        "a=b",
        5,
        None,
        ["a"],
    ],
)
def test_bad_names_are_refused(name: Any) -> None:
    assert views.name_problem(name) is not None
    assert one({"name": name, "query": "mine"}).views == ()


@pytest.mark.parametrize(
    "query",
    [
        "",
        "   ",
        "status =",
        "x" * 1001,
        "mine\nAND blocked",
        "mine\tAND blocked",
        "status = '\x1b'",
        "'; DROP TABLE tickets; --",
        "$(touch /tmp/x)",
        7,
        None,
        {"a": 1},
    ],
)
def test_bad_queries_are_skipped_with_a_note(query: Any) -> None:
    found = one({"name": "v", "query": query})
    assert found.views == ()
    assert len(found.notes) == 1 and found.notes[0].startswith("config.yaml views[1]:")


def test_a_query_of_exactly_the_cap_is_kept() -> None:
    query = " OR ".join(["text LIKE '" + "a" * 50 + "'"] * 14)
    query += " " * (views.QUERY_MAX - len(query))
    assert len(query) == views.QUERY_MAX
    found = one({"name": "v", "query": query})
    assert found.notes == ()
    assert len(found.views) == 1


@pytest.mark.parametrize(
    "entry",
    [
        "just a string",
        ["name", "query"],
        5,
        None,
        {"name": "v"},
        {"query": "mine"},
        {"name": "v", "query": "mine", "board": "main"},
        {"name": "v", "query": "mine", "extra": 1},
        {},
    ],
)
def test_wrong_shapes_are_skipped(entry: Any) -> None:
    found = one(entry)
    assert found.views == () and len(found.notes) == 1


def test_a_views_value_that_is_not_a_list_is_one_note() -> None:
    for raw in ("mine", 5, {"name": "v", "query": "mine"}, True):
        found = views.build([("config.yaml", raw)])
        assert found.views == () and found.notes == ("config.yaml: views must be a list",)


def test_null_views_means_none() -> None:
    assert views.build([("config.yaml", None)]) == views.ViewSet()


def test_the_note_never_echoes_the_content() -> None:
    secret = "SECRET-TOKEN-123"
    found = views.build(
        [
            (
                "config.yaml",
                [{"name": secret + "/", "query": "mine"}, {"name": "v", "query": secret + " ="}],
            )
        ]
    )
    # a parser message may name a position, never the hostile name; the name never appears
    assert found.notes[0] == "config.yaml views[1]: name must end with a letter or digit"
    assert "views[2]" in found.notes[1]


def test_duplicate_names_ignore_case_and_unicode_form_and_the_first_wins() -> None:
    layers = [
        ("config.yaml", [{"name": "Mine", "query": "mine"}]),
        ("config.d/50-views.yaml", [{"name": "MINE", "query": "blocked"}]),
        (
            "config.d/60.yaml",
            [{"name": "Café", "query": "mine"}, {"name": "Café", "query": "blocked"}],
        ),
    ]
    found = views.build(layers)
    assert [(v.name, v.query, v.source) for v in found.views] == [
        ("Mine", "mine", "config.yaml"),
        ("Café", "mine", "config.d/60.yaml"),
    ]
    assert len(found.notes) == 2 and all("duplicate" in n for n in found.notes)


def test_the_number_of_views_is_capped() -> None:
    entries = [{"name": f"v{i}", "query": "mine"} for i in range(views.VIEWS_MAX + 5)]
    found = views.build([("config.yaml", entries)])
    assert len(found.views) == views.VIEWS_MAX
    assert len(found.notes) == 5 and "more than 50" in found.notes[0]


def test_a_huge_list_is_only_looked_at_up_to_the_cap() -> None:
    entries = [5] * (views.ENTRIES_MAX + 1000)
    found = views.build([("config.yaml", entries)])
    assert found.views == ()
    assert len(found.notes) <= views.NOTES_MAX
    assert len(views.build([("config.yaml", [{"name": "v", "query": "mine"}] * 3)]).notes) == 2


def test_the_summary_is_one_line() -> None:
    found = views.build([("config.yaml", [5, 6, {"name": "v", "query": "mine"}])])
    assert found.summary() == (
        "views: skipped 2: config.yaml views[1]: not a mapping with name and query (+1 more)"
    )
    assert "\n" not in found.summary()


# -- load_config -----------------------------------------------------------------------------


def make(tmp_path: Path, text: str = "ticketctl:\n  default_site: main\n") -> Path:
    base = tmp_path / "cfg"
    base.mkdir(mode=0o700, exist_ok=True)
    return write_config(base, text)


def drop(config: Path, name: str, text: str) -> None:
    d = config.parent / "config.d"
    d.mkdir(mode=0o700, exist_ok=True)
    write_config(d, text, name)


def test_views_of_the_main_file_and_of_every_drop_in_add_up(tmp_path: Path) -> None:
    config = make(
        tmp_path, "ticketctl:\n  default_site: main\nviews:\n  - {name: A, query: mine}\n"
    )
    drop(config, "10-x.yaml", "views:\n  - {name: B, query: blocked}\n")
    drop(config, "50-views.yaml", "views:\n  - {name: C, query: claimed}\n")
    found = load_config(config).saved_views
    assert [(v.name, v.source) for v in found.views] == [
        ("A", "config.yaml"),
        ("B", "config.d/10-x.yaml"),
        ("C", "config.d/50-views.yaml"),
    ]


def test_a_bad_view_never_fails_the_load(tmp_path: Path) -> None:
    config = make(
        tmp_path,
        "ticketctl:\n  default_site: main\nviews:\n  - {name: ok, query: mine}\n  - 5\n"
        "  - {name: bad, query: 'status ='}\n",
    )
    cfg = load_config(config)
    assert [v.name for v in cfg.saved_views.views] == ["ok"]
    assert len(cfg.saved_views.notes) == 2


def test_views_that_are_not_a_list_never_fail_the_load(tmp_path: Path) -> None:
    config = make(tmp_path, "ticketctl:\n  default_site: main\nviews: nonsense\n")
    cfg = load_config(config)
    assert cfg.saved_views.views == () and len(cfg.saved_views.notes) == 1


def test_no_views_key_means_an_empty_set(tmp_path: Path) -> None:
    cfg = load_config(make(tmp_path))
    assert cfg.saved_views == views.ViewSet()


def test_views_do_not_merge_into_the_config_and_the_environment_cannot_set_them(
    tmp_path: Path,
) -> None:
    config = make(tmp_path)
    with pytest.raises(TqError) as info:
        load_config(config, env={"TICKET_QUEUE_VIEWS": "x"})
    assert info.value.reason == "invalid_config"


def test_the_model_lets_the_key_through() -> None:
    assert validate_config({"views": [{"name": "a", "query": "mine"}]}).views is not None


def test_reload_picks_up_a_changed_file_and_keeps_the_old_set_when_the_load_fails(
    tmp_path: Path,
) -> None:
    config = make(tmp_path)
    cfg = load_config(config)
    drop(config, "50-views.yaml", "views:\n  - {name: A, query: mine}\n")
    assert [v.name for v in reload_views(cfg).views] == ["A"]
    assert [v.name for v in cfg.saved_views.views] == ["A"]
    drop(config, "51-broken.yaml", "views: [unclosed\n")
    assert [v.name for v in reload_views(cfg).views] == ["A"]  # the old set stays


def test_the_views_example_in_the_schema_validates() -> None:
    import json

    from jsonschema import Draft202012Validator

    from tests.helpers import SCHEMAS

    schema = json.loads((SCHEMAS / "config.json").read_text(encoding="utf-8"))
    ok = {"views": [{"name": "Mine", "query": "mine"}]}
    assert Draft202012Validator(schema).is_valid(ok)
    for bad in (
        {"views": [{"name": "Mine"}]},
        {"views": [{"name": "", "query": "mine"}]},
        {"views": [{"name": "m", "query": "x" * 1001}]},
        {"views": [{"name": "m", "query": "mine", "board": "b"}]},
        {"views": "mine"},
    ):
        assert not Draft202012Validator(schema).is_valid(bad)


@pytest.mark.parametrize(
    "name",
    ["हिन्दी", "สวัสดี", "كِتَاب", "q̃", "ãb"],
)
def test_names_with_combining_marks_after_the_first_character_are_accepted(name: str) -> None:
    assert views.name_problem(name) is None


@pytest.mark.parametrize("name", ["̃a", "a‍b", "a‌b", "a‍", "a "])
def test_a_leading_mark_and_joiners_are_still_refused(name: str) -> None:
    assert views.name_problem(name) is not None


def test_the_message_for_a_name_starting_with_a_letter_does_not_blame_its_start() -> None:
    assert "start" not in (views.name_problem("a-") or "")
    assert "start" in (views.name_problem("-a") or "")


def test_the_summary_counts_skipped_entries_not_the_capped_notes() -> None:
    found = views.build([("config.yaml", [5] * 60)])
    assert len(found.notes) == views.NOTES_MAX
    assert found.summary() == (
        "views: skipped 60: config.yaml views[1]: not a mapping with name and query (+59 more)"
    )


def test_the_summary_counts_entries_past_the_read_cap() -> None:
    entries = [{"name": f"v{i}", "query": "mine"} for i in range(views.ENTRIES_MAX + 30)]
    found = views.build([("config.yaml", entries)])
    kept = len(found.views)
    assert kept == views.VIEWS_MAX
    assert found.skipped == len(entries) - kept
    assert found.summary().startswith(f"views: skipped {len(entries) - kept}: ")


def test_a_views_value_that_is_not_a_list_counts_one() -> None:
    assert views.build([("config.yaml", "mine")]).summary().startswith("views: skipped 1: ")


def test_the_example_config_loads_with_its_views_block_uncommented(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parent.parent
    lines = (root / "config.example.yaml").read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    live = False
    for line in lines:
        if line.startswith("# views:"):
            live = True
            out.append(line[2:])
        elif live and line.startswith("#   - "):
            out.append(line[2:])
        else:
            live = False
            out.append(line)
    text = "\n".join(out) + "\n"
    assert "\nviews:\n  - {name:" in text and text.count("\nviews:") == 1
    config = tmp_path / "config.yaml"
    config.write_text(text, encoding="utf-8")
    config.chmod(0o600)
    cfg = load_config(config)
    assert [v.name for v in cfg.saved_views.views] == ["My open work"]
    assert cfg.saved_views.notes == ()


@pytest.mark.parametrize("mark", ["͏", "︀", "️", "\U000e0100", "\U000e01ef"])
@pytest.mark.parametrize("shape", ["{m}a", "a{m}b", "a{m}"])
def test_invisible_combining_marks_are_refused_anywhere(mark: str, shape: str) -> None:
    problem = views.name_problem(shape.format(m=mark))
    assert problem is not None
    assert mark not in problem
