"""Config validation: the bounds of the Config table, unknown keys, defaults, key normalization."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from tests.helpers import ROOT, validate_against
from ticket_queue.config import validate_config
from ticket_queue.exitcodes import TqError
from ticket_queue.yamlsafe import load_yaml

BOARD: dict[str, Any] = {"source": {"query": "q"}, "site": "s"}


def doc(**top: Any) -> dict[str, Any]:
    return {"boards": {"main": copy.deepcopy(BOARD)}, **top}


def board(**extra: Any) -> dict[str, Any]:
    return {"boards": {"main": {**BOARD, **extra}}}


def invalid(raw: dict[str, Any]) -> TqError:
    with pytest.raises(TqError) as info:
        validate_config(raw)
    err = info.value
    assert err.code == "invalid_argument"
    assert err.reason == "invalid_config"
    assert err.exit_code == 2
    return err


def schema_accepts(raw: dict[str, Any]) -> bool:
    full = json.loads((ROOT / "schemas" / "config.json").read_text(encoding="utf-8"))
    return Draft202012Validator(full).is_valid(raw)


# (key named in the error, a document that breaks it)
BAD: list[tuple[str, dict[str, Any]]] = [
    ("me.name", {"me": {"name": "a b"}}),
    ("me.name", {"me": {"name": ""}}),
    ("me.name", {"me": {"name": "x" * 65}}),
    ("me.name", {"me": {"name": 5}}),
    ("me.nme", {"me": {"nme": "x"}}),
    ("surprise", {"surprise": 1}),
    ("ticketctl.pass_env", {"ticketctl": {"pass_env": ["1BAD"]}}),
    ("ticketctl.pass_env", {"ticketctl": {"pass_env": ["A", "A"]}}),
    ("ticketctl.pass_env", {"ticketctl": {"pass_env": "A"}}),
    ("ticketctl.config", {"ticketctl": {"config": ""}}),
    ("ticketctl.default_site", {"ticketctl": {"default_site": "-x"}}),
    ("claude_session.pass_env", {"claude_session": {"pass_env": [1]}}),
    ("claim.max_failures", {"claim": {"max_failures": 2147483648}}),
    ("rerank.daily_limit", {"rerank": {"daily_limit": 2147483648}}),
    ("rerank.max_turns", {"rerank": {"max_turns": 2147483648}}),
    ("log.keep", {"log": {"keep": 2147483648}}),
    ("claim.ttl", {"claim": {"ttl": "72"}}),
    ("claim.ttl", {"claim": {"ttl": "1y"}}),
    ("claim.ttl", {"claim": {"ttl": "1234567h"}}),
    ("claim.ttl", {"claim": {"ttl": 72}}),
    ("claim.max_failures", {"claim": {"max_failures": 0}}),
    ("claim.max_failures", {"claim": {"max_failures": True}}),
    ("claim.max_failures", {"claim": {"max_failures": 2.5}}),
    ("claim.scan_limit", {"claim": {"scan_limit": 101}}),
    ("claim.scan_limit", {"claim": {"scan_limit": 0}}),
    ("refresh.max_pages", {"refresh": {"max_pages": 1001}}),
    ("refresh.max_pages", {"refresh": {"max_pages": 0}}),
    ("refresh.stale_after", {"refresh": {"stale_after": "soon"}}),
    ("rerank.enabled", {"rerank": {"enabled": "yes"}}),
    ("rerank.enabled", {"rerank": {"enabled": 1}}),
    ("rerank.command", {"rerank": {"command": []}}),
    ("rerank.command", {"rerank": {"command": [""]}}),
    ("rerank.command", {"rerank": {"command": "sh -c x"}}),
    ("rerank.skill", {"rerank": {"skill": ""}}),
    ("rerank.skill", {"rerank": {"skill": "x" * 257}}),
    ("rerank.marker", {"rerank": {"marker": "bad marker"}}),
    ("rerank.model", {"rerank": {"model": ""}}),
    ("rerank.top_n", {"rerank": {"top_n": 31}}),
    ("rerank.top_n", {"rerank": {"top_n": 0}}),
    ("rerank.description_chars", {"rerank": {"description_chars": 1001}}),
    ("rerank.description_chars", {"rerank": {"description_chars": -1}}),
    ("rerank.daily_limit", {"rerank": {"daily_limit": 0}}),
    ("rerank.max_cost", {"rerank": {"max_cost": 0}}),
    ("rerank.max_cost", {"rerank": {"max_cost": -1}}),
    ("rerank.max_cost", {"rerank": {"max_cost": 0.0000001}}),
    ("rerank.max_cost", {"rerank": {"max_cost": 10000.01}}),
    ("rerank.max_cost", {"rerank": {"max_cost": float("inf")}}),
    ("rerank.max_cost", {"rerank": {"max_cost": True}}),
    ("rerank.max_cost", {"rerank": {"max_cost": "5"}}),
    ("rerank.max_cost", {"rerank": {"max_cost": [5]}}),
    ("rerank.sandbox", {"rerank": {"sandbox": "never"}}),
    ("rerank.setting_sources", {"rerank": {"setting_sources": ["user", "user"]}}),
    ("rerank.setting_sources", {"rerank": {"setting_sources": ["global"]}}),
    ("rerank.env_allowlist", {"rerank": {"env_allowlist": ["a b"]}}),
    ("rerank.max_turns", {"rerank": {"max_turns": 0}}),
    ("rerank.timeout", {"rerank": {"timeout": "150"}}),
    ("rerank.plugin_dir", {"rerank": {"plugin_dir": ""}}),
    ("hidden.projects", {"hidden": {"projects": ["p"] * 101}}),
    ("hidden.labels", {"hidden": {"labels": [""]}}),
    ("browse.refresh_interval", {"browse": {"refresh_interval": 5}}),
    ("browse.refresh_interval", {"browse": {"refresh_interval": False}}),
    ("browse.detail_collapsed", {"browse": {"detail_collapsed": ["nope"]}}),
    ("browse.query", {"browse": {"query": "x" * 1001}}),
    ("cron.env_file", {"cron": {"env_file": "relative/path"}}),
    ("hooks.post-claim", {"hooks": {"post-claim": [{"cmd": ""}]}}),
    ("hooks.post-claim", {"hooks": {"post-claim": [{"cmd": "x", "timeout": 601}]}}),
    ("hooks.post-claim", {"hooks": {"post-claim": [{"cmd": "x", "timeout": 0}]}}),
    ("hooks.post-claim", {"hooks": {"post-claim": [{"cmd": "x", "async": "true"}]}}),
    ("hooks.post-claim", {"hooks": {"post-claim": [{"cmd": "x", "extra": 1}]}}),
    ("hooks.post-claim", {"hooks": {"post-claim": [{"timeout": 5}]}}),
    ("hooks.post-claim", {"hooks": {"post-claim": [{"cmd": "x" * 4097}]}}),
    ("hooks.pre-claim", {"hooks": {"pre-claim": [{"cmd": "x", "async": True}]}}),
    ("hooks.pre-claim", {"hooks": {"pre-claim": [{"cmd": "x", "timeout": 61}]}}),
    ("hooks.pre-claim", {"hooks": {"pre-claim": [{"cmd": "x", "timeout": 0}]}}),
    ("hooks.pre-claim", {"hooks": {"pre-claim": [{"cmd": "x", "on_error": "deny"}]}}),
    ("hooks.refresh_repeat", {"hooks": {"refresh_repeat": "6"}}),
    ("log.max_bytes", {"log": {"max_bytes": "10 MiB"}}),
    ("log.max_bytes", {"log": {"max_bytes": "1TiB"}}),
    ("log.max_bytes", {"log": {"max_bytes": 1000}}),
    ("log.keep", {"log": {"keep": -1}}),
    ("retention.tickets", {"retention": {"tickets": "30"}}),
    ("boards", {"boards": []}),
    ("boards.Bad", {"boards": {"Bad": BOARD}}),
    ("boards.main", {"boards": {"main": None}}),
    ("boards.main.source", {"boards": {"main": {"site": "s"}}}),
    ("boards.main.source", {"boards": {"main": {"site": "s", "source": {}}}}),
    ("boards.main.source", {"boards": {"main": {"site": "s", "source": {"query": ""}}}}),
    (
        "boards.main.source",
        {"boards": {"main": {"site": "s", "source": {"query": "q", "projects": ["P"]}}}},
    ),
    (
        "boards.main.source.projects",
        {"boards": {"main": {"site": "s", "source": {"projects": ["lower"]}}}},
    ),
    (
        "boards.main.source.projects",
        {"boards": {"main": {"site": "s", "source": {"projects": []}}}},
    ),
    (
        "boards.main.source.assignee",
        {"boards": {"main": {"site": "s", "source": {"assignee": ["x"]}}}},
    ),
    (
        "boards.main.source.sprint",
        {"boards": {"main": {"site": "s", "source": {"sprint": ["closed"]}}}},
    ),
    ("boards.main.site", board(site="-bad")),
    ("boards.main.enabled", board(enabled="no")),
    ("boards.main.goals", board(goals="x" * 2001)),
    ("boards.main.goals_file", board(goals_file="")),
    ("boards.main", board(goals="g", goals_file="g.md")),
    ("boards.main.prioritized_epics", board(prioritized_epics=["NOKEY"])),
    ("boards.main.parent_allow", board(parent_allow=["P-" + "9" * 127])),
    ("boards.main.parent_deny", board(parent_deny=[1])),
    ("boards.main.rules.status_category", board(rules={"status_category": ["done"]})),
    ("boards.main.rules.status_category", board(rules={"status_category": []})),
    ("boards.main.rules.status_category", board(rules={"status_category": True})),
    ("boards.main.rules.pointed", board(rules={"pointed": "yes"})),
    ("boards.main.rules.sprint", board(rules={"sprint": "closed"})),
    ("boards.main.rules.sprint", board(rules={"sprint": True})),
    ("boards.main.rules.sprint", board(rules={"sprint": 0})),
    ("boards.main.rules.assignee", board(rules={"assignee": "anyone"})),
    ("boards.main.rules.assignee", board(rules={"assignee": True})),
    ("boards.main.rules.bogus", board(rules={"bogus": 1})),
    ("boards.main.weights.priority", board(weights={"priority": 1001})),
    ("boards.main.weights.priority", board(weights={"priority": -1})),
    ("boards.main.weights.priority", board(weights={"priority": True})),
    ("boards.main.weights.priority", board(weights={"priority": "5"})),
    ("boards.main.weights.speed", board(weights={"speed": 1})),
    ("boards.main.signals.priority_map.High", board(signals={"priority_map": {"High": 1.5}})),
    ("boards.main.signals.priority_levels", board(signals={"priority_levels": 1})),
    ("boards.main.signals.priority_levels", board(signals={"priority_levels": 101})),
    ("boards.main.signals.sprint.active", board(signals={"sprint": {"active": 2}})),
    ("boards.main.signals.sprint.past", board(signals={"sprint": {"past": 1}})),
    ("boards.main.signals.label_bonus.x", board(signals={"label_bonus": {"x": 2}})),
    (
        "boards.main.signals.priority_map",
        board(signals={"priority_map": {f"p{i}": 0 for i in range(65)}}),
    ),
    (
        "boards.main.signals.label_bonus",
        board(signals={"label_bonus": {f"l{i}": 0 for i in range(257)}}),
    ),
    ("boards.main.rerank.top_n", board(rerank={"top_n": 31})),
    ("boards.main.rerank.enabled", board(rerank={"enabled": "maybe"})),
    ("boards.main.rerank.model", board(rerank={"model": "x"})),
]

# Refused by the model only: the JSON schema cannot say "unique ignoring case".
BAD_MODEL_ONLY: list[tuple[str, dict[str, Any]]] = [
    ("boards.main.prioritized_epics", board(prioritized_epics=["P-1", "p-1"])),
    ("boards.main.signals.priority_map", board(signals={"priority_map": {"High": 1, "high": 0.5}})),
]

GOOD: list[dict[str, Any]] = [
    {},
    {"rerank": {"max_cost": 0.5}},
    {"rerank": {"max_cost": 5}},
    {"rerank": {"max_cost": 0.000001}},
    {"rerank": {"max_cost": 10000}},
    {"rerank": {"max_cost": None}},
    doc(),
    {
        "claim": {"max_failures": 2147483647},
        "rerank": {"daily_limit": 2147483647, "max_turns": 2147483647},
        "log": {"keep": 2147483647},
    },
    {"me": {"name": "x" * 64}},
    {"me": {"name": "a.b_c@d-e"}},
    {"ticketctl": {"config": None, "pass_env": [], "default_site": None}},
    {"claim": {"ttl": "72h", "max_ttl": "30d", "scan_limit": 100}},
    {"claim": {"ttl": "36500d"}},
    {"rerank": {"top_n": 30, "description_chars": 0, "marker": None, "command": ["x", "y"]}},
    {"rerank": {"description_chars": 1000, "setting_sources": ["user", "project", "local"]}},
    {"browse": {"refresh_interval": 0}},
    {"browse": {"refresh_interval": "120s", "query": None}},
    {"cron": {"env_file": "/etc/x"}},
    {"hooks": {"post-claim": [{"cmd": "x", "timeout": 600, "async": True}]}},
    {"hooks": {"post-claim": [{"cmd": "x", "timeout": "10s"}], "refresh_repeat": "6h"}},
    {"hooks": {"pre-claim": [{"cmd": "x"}, {"cmd": "y", "timeout": "500ms"}]}},
    {"log": {"max_bytes": "10MiB", "keep": 0}},
    {"hidden": {"projects": ["*"] * 100, "labels": ["a?"]}},
    board(),
    board(enabled=False, goals="g"),
    board(goals_file="g.md"),
    board(prioritized_epics=["P-" + "9" * 126, "q" * 126 + "-1"]),
    board(prioritized_epics=["proj-1", "OTHER-22"], parent_allow=["a-1"], parent_deny=["b-2"]),
    board(rules={"status_category": False, "sprint": False, "assignee": False, "pointed": False}),
    board(rules={"status_category": ["new", "indeterminate"], "sprint": "any", "assignee": "none"}),
    board(weights={"priority": 0, "age": 1000, "labels": 0.5}),
    board(signals={"priority_map": {"High": 0.9}, "priority_levels": 2, "sprint": {"active": 0}}),
    board(signals={"label_bonus": {"urgent": 1}}),
    board(rerank={"enabled": None, "top_n": None}),
    board(rerank={"enabled": False, "top_n": 30}),
    {
        "boards": {
            "a": {
                "site": "s",
                "source": {"projects": ["PROJ"], "assignee": ["none", "me"], "sprint": ["open"]},
            }
        }
    },
    {"boards": {"a": {"site": "s", "source": {"types": ["Bug"], "labels": ["l"]}}}},
]


ALL_BAD = BAD + BAD_MODEL_ONLY


@pytest.mark.parametrize(
    ("key", "raw"), ALL_BAD, ids=[f"{k}-{i}" for i, (k, _) in enumerate(ALL_BAD)]
)
def test_bad_value_names_its_key(key: str, raw: dict[str, Any]) -> None:
    err = invalid(raw)
    assert key in err.message
    assert err.details["errors"][0]["key"].startswith(key.split(".")[0])


@pytest.mark.parametrize("raw", BAD, ids=[f"{k}-{i}" for i, (k, _) in enumerate(BAD)])
def test_schema_and_model_agree_on_bad_documents(raw: tuple[str, dict[str, Any]]) -> None:
    _, document = raw
    # a board without a site is checked against the default site, not by the schema
    assert not schema_accepts(document)


@pytest.mark.parametrize("raw", GOOD, ids=[str(i) for i in range(len(GOOD))])
def test_good_documents(raw: dict[str, Any]) -> None:
    config = validate_config(copy.deepcopy(raw))
    assert config is not None
    assert schema_accepts(raw)


def test_max_cost_nan_is_refused_by_the_model() -> None:
    err = invalid({"rerank": {"max_cost": float("nan")}})
    assert "rerank.max_cost" in err.message


def test_defaults() -> None:
    c = validate_config({})
    assert c.rerank.max_cost is None
    assert c.claim.ttl == "72h"
    assert c.claim.max_ttl == "30d"
    assert (c.claim.max_failures, c.claim.dead_grace, c.claim.scan_limit) == (3, "7d", 20)
    assert (c.refresh.stale_after, c.refresh.full_every, c.refresh.overlap) == ("30m", "24h", "5m")
    assert c.refresh.max_pages == 20
    r = c.rerank
    assert (r.enabled, r.command, r.skill, r.model) == (
        False,
        None,
        "ticket-queue:rank-tickets",
        "haiku",
    )
    assert (r.top_n, r.description_chars, r.ttl, r.min_interval, r.daily_limit) == (
        20,
        1000,
        "24h",
        "1h",
        8,
    )
    assert (r.auto, r.sandbox, r.setting_sources, r.env_allowlist) == (
        False,
        "preferred",
        [],
        ["PATH"],
    )
    assert (r.max_turns, r.timeout, r.permission_profile, r.plugin_dir) == (12, "150s", None, None)
    assert c.hidden.projects == [] and c.hidden.labels == []
    assert c.browse.refresh_interval == "120s"
    assert c.browse.detail_collapsed == [] and c.browse.query is None
    assert c.cron.env_file is None
    assert c.hooks.refresh_repeat == "6h"
    assert c.hooks.post_claim == []
    assert (c.log.max_bytes, c.log.keep) == ("10MiB", 3)
    assert (c.retention.tickets, c.retention.events) == ("30d", "14d")
    assert (
        c.ticketctl.config is None
        and c.ticketctl.pass_env == []
        and c.ticketctl.default_site is None
    )
    assert c.claude_session.pass_env == []
    assert c.boards == {}


def test_board_defaults() -> None:
    b = validate_config(doc()).boards["main"]
    assert b.enabled is True
    assert b.goals == "" and b.goals_file is None
    assert b.prioritized_epics == [] and b.parent_allow == [] and b.parent_deny == []
    assert b.rules.status_category == ["new"]
    assert (b.rules.pointed, b.rules.sprint, b.rules.unblocked, b.rules.assignee) == (
        True,
        "open",
        True,
        "me_or_none",
    )
    w = b.weights
    assert [w.priority, w.sprint, w.epic, w.due, w.assignee, w.age, w.labels, w.size] == [
        40,
        25,
        20,
        20,
        10,
        5,
        0,
        0,
    ]
    assert b.signals.priority_map == {
        "Highest": 1,
        "High": 0.75,
        "Medium": 0.5,
        "Low": 0.25,
        "Lowest": 0,
    }
    assert b.signals.priority_levels == 5
    assert (b.signals.sprint.active, b.signals.sprint.future) == (1, 0.3)
    assert b.signals.label_bonus == {}
    assert b.rerank.enabled is None and b.rerank.top_n is None


def test_two_boards_do_not_share_default_objects() -> None:
    c = validate_config({"boards": {"a": BOARD, "b": BOARD}})
    c.boards["a"].parent_deny.append("X-1")
    assert c.boards["b"].parent_deny == []


def test_board_order_is_kept() -> None:
    c = validate_config({"boards": {"zeta": BOARD, "alpha": BOARD, "mid": BOARD}})
    assert list(c.boards) == ["zeta", "alpha", "mid"]


def test_epic_and_parent_keys_are_stored_upper_case() -> None:
    b = validate_config(
        board(prioritized_epics=["proj-1", "Other_2-7"], parent_allow=["a-1"], parent_deny=["b-2"])
    ).boards["main"]
    assert b.prioritized_epics == ["PROJ-1", "OTHER_2-7"]
    assert b.parent_allow == ["A-1"] and b.parent_deny == ["B-2"]


def test_priority_map_overlays_defaults_case_insensitively() -> None:
    b = validate_config(board(signals={"priority_map": {"high": 0.9, "Blocker": 1}})).boards["main"]
    assert b.signals.priority_map == {
        "Highest": 1,
        "High": 0.9,
        "Medium": 0.5,
        "Low": 0.25,
        "Lowest": 0,
        "Blocker": 1,
    }


def test_board_without_site_and_without_default_site_names_the_board() -> None:
    err = invalid({"boards": {"main": {"source": {"query": "q"}}}})
    assert "boards.main" in err.message and "site" in err.message


def test_board_site_falls_back_to_default_site() -> None:
    c = validate_config(
        {"ticketctl": {"default_site": "d"}, "boards": {"main": {"source": {"query": "q"}}}}
    )
    assert c.boards["main"].site == "d"


def test_board_site_beats_default_site() -> None:
    c = validate_config({"ticketctl": {"default_site": "d"}, "boards": {"main": BOARD}})
    assert c.boards["main"].site == "s"


def test_disabled_board_still_needs_a_site() -> None:
    invalid({"boards": {"main": {"source": {"query": "q"}, "enabled": False}}})


def test_error_does_not_echo_the_value() -> None:
    err = invalid({"claim": {"ttl": "super-secret-value"}})
    assert "super-secret-value" not in err.message
    assert "super-secret-value" not in str(err.details)


def test_unknown_key_error_names_the_full_path() -> None:
    err = invalid(board(weights={"speed": 1}))
    assert "boards.main.weights.speed" in err.message


def test_non_mapping_top_level() -> None:
    with pytest.raises(TqError) as info:
        validate_config(["a"])  # type: ignore[arg-type]
    assert info.value.reason == "invalid_config"


def test_errors_are_capped_in_details() -> None:
    raw = {f"k{i}": 1 for i in range(100)}
    err = invalid(raw)
    assert len(err.details["errors"]) <= 20


def test_example_config_validates_against_the_schema() -> None:
    raw = load_yaml((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    validate_against("config.json", raw)


def test_example_config_validates_against_the_model(tmp_path: Path) -> None:
    from ticket_queue.config import load_config

    path = tmp_path / "config.yaml"
    path.write_bytes((ROOT / "config.example.yaml").read_bytes())
    path.chmod(0o600)
    c = load_config(path, env={})
    assert c.me_name == "sam"
    assert "main" in c.boards


@pytest.mark.parametrize(
    "raw",
    [
        {"claim": {"ttl": "999999w"}},
        {"claim": {"max_ttl": "36501d"}},
        {"retention": {"tickets": "999999h"}},
        {"browse": {"refresh_interval": "36501d"}},
    ],
)
def test_duration_over_100_years_refused(raw: dict[str, Any]) -> None:
    assert "at most 100 years" in invalid(copy.deepcopy(raw)).message


def test_duration_of_exactly_100_years_accepted() -> None:
    config = validate_config({"claim": {"ttl": "36500d"}})
    assert config.claim.ttl == "36500d"
