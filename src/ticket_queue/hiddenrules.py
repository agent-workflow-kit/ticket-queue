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

TEXT_MAX = 256


def _fold(text: str) -> str:
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in text)


def glob_match(pattern: str, text: str) -> bool:
    """Whether ``pattern`` matches all of ``text`` (two-pointer scan with one backtrack point)."""
    p = _fold(pattern)
    t = _fold(text[:TEXT_MAX])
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

    def hides(self, key: str, labels: Iterable[str]) -> bool:
        """Whether a ticket with this key (project = its prefix) and these labels is hidden."""
        project = key.rsplit("-", 1)[0]
        if any(glob_match(p, project) for p in self.projects):
            return True
        if not self.labels:
            return False
        return any(glob_match(p, lab) for lab in labels for p in self.labels)


NO_HIDDEN = HiddenRules()
