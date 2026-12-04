"""``validate`` reports skipped saved views as one failing ``views`` check (issue #45)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.cmdhelpers import run, write_config
from tests.fakes import FakeBins
from tests.helpers import validate_against

BASE = "ticketctl: {default_site: main}\nboards:\n  a: {source: {query: q}}\n"


def test_valid_views_add_nothing_to_the_output(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, BASE + "views:\n  - {name: Mine, query: mine}\n")
    code, out, _ = run(capsys, config, "validate", "--json")
    body = json.loads(out)
    assert code == 0
    assert "views" not in {c["name"] for c in body["checks"]}


def test_a_skipped_view_fails_the_views_check_with_one_line_and_exit_12(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(
        tmp_path,
        BASE + "views:\n  - {name: Mine, query: mine}\n  - {name: 'a/b', query: mine}\n  - 5\n",
    )
    code, out, _ = run(capsys, config, "validate", "--json")
    body = json.loads(out)
    check = next(c for c in body["checks"] if c["name"] == "views")
    assert code == 12 and check["ok"] is False
    assert check["message"].startswith("skipped 2: config.yaml views[2]:")
    assert check["message"].endswith("(+1 more)")
    validate_against("cli/validate.json", body)


def test_other_commands_are_not_blocked_by_a_bad_view(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, BASE + "views: [5, {name: x}]\n")
    code, out, err = run(capsys, config, "boards", "--json")
    assert code == 0 and err == ""
    json.loads(out)


def test_the_human_output_does_not_repeat_the_check_name(
    tmp_path: Path, fakebin: FakeBins, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, BASE + "views: [5]\n")
    code, out, _ = run(capsys, config, "validate")
    assert code == 12
    assert "FAIL views: skipped 1: config.yaml views[1]:" in out
    assert "views: views:" not in out
