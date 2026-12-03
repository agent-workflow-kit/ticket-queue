"""The ``hidden.projects`` / ``hidden.labels`` matcher and their normalized digest.

docs/interface.md, Eligibility rules: globs ``*`` and ``?``, fullmatch, ASCII case-insensitive.
The matcher is iterative (the family of ``LIKE``, never a regular expression), works on the text
cut to 256 characters, folds case for ASCII letters only and treats ``[`` as a literal character.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import cached_property

TEXT_MAX = 256


_FOLD = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}


def _fold(text: str) -> str:
    """ASCII letters lowered, every other character kept (not ``str.lower``, which folds more)."""
    return text.lower() if text.isascii() else text.translate(_FOLD)


def glob_match(pattern: str, text: str) -> bool:
    """Whether ``pattern`` matches all of ``text`` (two-pointer scan with one backtrack point)."""
    return _match_folded(_fold(pattern), _fold(text[:TEXT_MAX]))


def _match_folded(p: str, t: str) -> bool:
    """``glob_match`` on a pattern and a text that are already folded (and cut)."""
    pi = ti = 0
    star = -1
    mark = 0
    while ti < len(t):
        if pi < len(p) and p[pi] == "*":
            star, mark = pi, ti
            pi += 1
        elif pi < len(p) and (p[pi] == "?" or p[pi] == t[ti]):
            pi += 1
            ti += 1
        elif star >= 0:
            mark += 1
            ti = mark
            pi = star + 1
        else:
            return False
    while pi < len(p) and p[pi] == "*":
        pi += 1
    return pi == len(p)


def _normalized(patterns: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted({_fold(p) for p in patterns}))


@dataclass(frozen=True)
class HiddenRules:
    """The current ``hidden.*`` lists (patterns as configured)."""

    projects: Sequence[str] = ()
    labels: Sequence[str] = ()

    def normalized(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Sorted, de-duplicated, ASCII-folded lists: what the digests are computed over."""
        return _normalized(self.projects), _normalized(self.labels)

    def digest(self) -> str:
        """sha256 of the normalized lists (meta ``hidden.hash``; also part of ``source_hash``)."""
        projects, labels = self.normalized()
        doc = json.dumps(
            {"labels": labels, "projects": projects},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
        return hashlib.sha256(doc.encode("ascii")).hexdigest()

    @cached_property
    def _folded_projects(self) -> tuple[str, ...]:
        return tuple(_fold(p) for p in self.projects)

    @cached_property
    def _folded_labels(self) -> tuple[str, ...]:
        return tuple(_fold(p) for p in self.labels)

    def hides(self, key: str, labels: Iterable[str]) -> bool:
        """Whether a ticket with this key (project = its prefix) and these labels is hidden.

        Each pattern and each text is folded once (the cost is patterns x labels matches, not
        that many folds).
        """
        project = _fold(key.rsplit("-", 1)[0][:TEXT_MAX])
        if any(_match_folded(p, project) for p in self._folded_projects):
            return True
        patterns = self._folded_labels
        if not patterns:
            return False
        return any(
            _match_folded(p, folded)
            for folded in (_fold(lab[:TEXT_MAX]) for lab in labels)
            for p in patterns
        )


NO_HIDDEN = HiddenRules()
