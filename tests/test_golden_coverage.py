"""Every ``--json`` output has a schema and a golden file, and every golden matches its schema.

``SCHEMA_OF`` names the schema each JSON golden must satisfy. A new golden that is not listed, a
listed golden that does not exist and a schema in ``schemas/cli/`` without any golden all fail
here, so the acceptance criterion of issue #44 cannot silently erode.
"""

from __future__ import annotations

import json

import pytest

from tests.golden import GOLDEN_DIR
from tests.helpers import SCHEMAS, validate_against

# Outputs that cannot have a golden, with the reason. Empty: every schema has one.
NO_GOLDEN: dict[str, str] = {}

ERRORS = (
    "claim-refused",
    "why-hidden",
    "error-not-found",
    "error-invalid-argument",
    "error-ambiguous-key",
    "error-vetoed",
    "error-lower-failed",
    "error-rerank-failed",
    "error-unavailable",
)

SCHEMA_OF: dict[str, str] = {
    "boards": "boards",
    "browse-result-back": "browse-result",
    "browse-result-open": "browse-result",
    "browse-result-start": "browse-result",
    "claim": "claim",
    "claim-batch-partial": "claim-batch",
    "claims": "claims",
    "claims-unreadable": "claims",
    "cron-install": "cron-install",
    "cron-uninstall": "cron-uninstall",
    "list-all": "list",
    "move": "move",
    "next": "next",
    "next-claim": "next",
    "next-claim-empty": "next",
    "next-claim-vetoed": "next",
    "next-empty": "next",
    "pin": "pin",
    "prune": "prune",
    "refresh": "refresh",
    "refresh-rerank-max-cost": "refresh",
    "refresh-rerank-max-cost-unknown": "refresh",
    "release": "release",
    "release-auto-skip": "release",
    "release-unchanged": "release",
    "rerank": "rerank",
    "show": "show",
    "show-nopool": "show",
    "skip": "skip",
    "unpin": "unpin",
    "unskip": "unskip",
    "validate": "validate",
    "validate-damaged": "validate",
    "validate-failed": "validate",
    "why-eligible": "why",
    "why-ineligible": "why",
    "why-pinned": "why",
    **{name: "error" for name in ERRORS},
}


def json_goldens() -> set[str]:
    return {p.stem for p in GOLDEN_DIR.glob("*.json")}


def test_every_json_golden_is_registered_and_every_registered_one_exists() -> None:
    assert json_goldens() == set(SCHEMA_OF)


@pytest.mark.parametrize("name", sorted(SCHEMA_OF))
def test_every_json_golden_validates_against_its_schema(name: str) -> None:
    text = (GOLDEN_DIR / f"{name}.json").read_text(encoding="utf-8")
    validate_against(f"cli/{SCHEMA_OF[name]}.json", json.loads(text))


def test_every_cli_schema_has_a_golden_or_a_stated_reason() -> None:
    schemas = {p.stem for p in (SCHEMAS / "cli").glob("*.json")}
    covered = set(SCHEMA_OF.values()) | set(NO_GOLDEN)
    assert schemas - covered == set(), "add a golden (and list it in SCHEMA_OF) for these schemas"
    assert covered - schemas == set(), "SCHEMA_OF or NO_GOLDEN names a schema that does not exist"
    assert all(NO_GOLDEN.values()), "every allowlisted output needs a reason"
