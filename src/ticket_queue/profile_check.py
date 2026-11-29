"""Read a re-rank permission profile far enough for ``validate`` (interface.md, Slot contract).

Only the ``permissions.allow`` list is looked at: ``validate`` warns ``profile_skill_mismatch``
when no rule in it is exactly ``Skill(<rerank.skill>)``. The file is read by the trust-boundary
reader (``inputfile``) and parsed by the hardened YAML loader; the content is never echoed.
"""

from __future__ import annotations

import os
from typing import Any

from . import inputfile
from .exitcodes import TqError
from .yamlsafe import YamlRefused, load_yaml

PROFILE_CAP = 64 * 1024  # bytes


def _bad(message: str) -> TqError:
    return TqError("invalid_argument", message, reason="invalid_config")


def load_profile(path: str | os.PathLike[str]) -> dict[str, Any]:
    """The profile document; an unusable file raises ``TqError`` (exit 2)."""
    text = inputfile.read_text_file(path, cap=PROFILE_CAP, what="the permission profile")
    try:
        doc = load_yaml(text)
    except YamlRefused as exc:
        raise _bad(f"the permission profile is not acceptable YAML: {exc}") from None
    if doc is None:
        return {}
    if not isinstance(doc, dict):
        raise _bad("the permission profile must be a mapping")
    permissions = doc.get("permissions")
    if permissions is not None:
        if not isinstance(permissions, dict):
            raise _bad("the permission profile's permissions must be a mapping")
        allow = permissions.get("allow")
        if allow is not None and not (
            isinstance(allow, list) and all(isinstance(rule, str) for rule in allow)
        ):
            raise _bad("the permission profile's permissions.allow must be a list of strings")
    return doc


def allows_skill(profile: dict[str, Any], skill: str) -> bool:
    """True when ``permissions.allow`` holds exactly the rule ``Skill(<skill>)``."""
    permissions = profile.get("permissions") or {}
    allow = permissions.get("allow") or []
    return f"Skill({skill})" in allow
