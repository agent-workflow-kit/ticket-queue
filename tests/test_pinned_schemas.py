"""The pinned sibling schemas: where they came from, and that they are the real ones."""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from tests import pinned
from tests.fakes import ticket

RECORDED = json.loads(
    (Path(__file__).parent / "pinned" / "recorded" / "claude-session-0.45.4.json").read_text()
)["outputs"]


def test_manifest_names_a_release_tag_and_commit_per_tool() -> None:
    manifest = pinned.manifest()
    assert set(manifest) == set(pinned.TOOLS)
    assert manifest["ticketctl"]["tag"] == "v0.42.2"
    assert manifest["claude-session"]["tag"] == "v0.45.4"
    for entry in manifest.values():
        assert entry["tag"].startswith("v") and len(entry["commit"]) == 40


@pytest.mark.parametrize("tool", pinned.TOOLS)
def test_pinned_files_are_unchanged_from_the_manifest(tool: str) -> None:
    assert pinned.file_hashes(tool) == pinned.manifest()[tool]["files"]


def test_the_pinned_set_covers_what_ticket_queue_reads() -> None:
    names = set(pinned.manifest()["ticketctl"]["files"])
    assert {"defs.json", "cli/get.json", "cli/search.json", "cli/whoami.json"} <= names
    names = set(pinned.manifest()["claude-session"]["files"])
    assert {"cli/start.json", "cli/status.json", "cli/outcome.json", "cli/exec.json"} <= names


def test_a_pinned_schema_rejects_drift() -> None:
    with pytest.raises(jsonschema.ValidationError):
        pinned.validate(
            {"site": "main", "account_id": "a", "display_name": None}, "ticketctl/cli/whoami.json"
        )
    with pytest.raises(jsonschema.ValidationError):
        pinned.validate(
            {"tickets": [{"key": "lower-1", "site": "m"}], "errors": []}, "ticketctl/cli/get.json"
        )


@pytest.mark.parametrize(
    ("command", "schema"),
    [
        ("start", "claude-session/cli/start.json"),
        ("exec", "claude-session/cli/exec.json"),
        ("status", "claude-session/cli/status.json"),
        ("list", "claude-session/cli/list.json"),
        ("stop", "claude-session/cli/stop.json"),
        ("forget", "claude-session/cli/forget.json"),
    ],
)
def test_real_claude_session_output_validates_against_the_pinned_schema(
    command: str, schema: str
) -> None:
    pinned.validate(RECORDED[command], schema)


def test_date_time_and_uri_formats_are_really_checked() -> None:
    checker = pinned.format_checker()
    assert "date-time" in checker.checkers and "uri" in checker.checkers
    whoami = {"site": "main", "account_id": "a", "display_name": None, "source": "cache"}
    pinned.validate(whoami, "ticketctl/cli/whoami.json")
    good = ticket("ABC-1")
    pinned.validate(good, "ticketctl/defs.json#/$defs/ticket")
    with pytest.raises(jsonschema.ValidationError):
        pinned.validate({**good, "created": "yesterday"}, "ticketctl/defs.json#/$defs/ticket")
    with pytest.raises(jsonschema.ValidationError):
        pinned.validate({**good, "url": "not a uri"}, "ticketctl/defs.json#/$defs/ticket")
