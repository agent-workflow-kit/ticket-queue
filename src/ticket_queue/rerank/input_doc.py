"""The re-rank input document (docs/interface.md, Slot contract; ``schemas/rerank-input.json``).

``build_input`` turns the ordered candidates into the document a custom command reads on stdin and
the bundled implementation writes (fenced) as ``candidates.md``. Ticket text is untrusted: every
text field is cut to its cap and passed through ``render.neutralize_untrusted`` (control, bidi and
invisible characters become ``<U+XXXX>`` markers, and every ``<untrusted`` / ``</untrusted`` shape
is broken), then cut again, because neutralizing can lengthen a text. Nothing here starts a
process or reads the environment: ticket text only travels in the document.

A stored value of the wrong shape never raises; it reads as absent. Only a violation of the
document's own limits (``input_invalid``) raises ``DocumentError``. Per-field caps keep ticket text
inside the limits, but ``goals`` (trusted config text, up to 2000 characters) can still break the
16 KiB line guard when it is mostly non-BMP characters (12 escaped bytes each): that is
``input_invalid``, a configuration error.

``canonical_json`` is the one serialization (sorted keys, compact, ASCII-only); ``input_hash``
is the freshness hash of the interface (key set, goals, epics, skill, model, ``top_n``,
``description_chars``, the plugin directory hash or the command argv, and, for the bundled slot,
the effective marker).
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction
from typing import Any

from .. import grammars, render
from ..config_model import Rerank
from ..ordering import Candidate
from ..scoring import (
    MAX_ITEMS,
    SIGNALS,
    FieldsView,
    estimate_of,
    parse_date,
    parse_ts,
    round_half_up,
)
from .errors import DocumentError

SCHEMA_VERSION = 1
MAX_CANDIDATES = 30
MAX_GOALS = 2000
MAX_DESCRIPTION = 1000
TITLE_CHARS = 200
LABELS = 20
LABEL_CHARS = 64
LINK_TITLE_CHARS = 120
NAME_CHARS = 256  # type, status and priority names
MAX_MD_BYTES = 64 * 1024
MAX_LINE = 16 * 1024

_KEY = re.compile(r"[A-Z][A-Z0-9_]*-[0-9]+")
_RUN_ID = re.compile(r"[0-9a-f]{32}")
_BOARD = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_FENCE_ID = re.compile(r"[0-9a-f]{16}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_TAG = re.compile(r"<(\s*/?\s*)untrusted", re.IGNORECASE)
_MARKER = re.compile(r"<U\+[0-9A-F]{4,6}>")  # render's marker form
_PARTIAL_MARKER = re.compile(r"<(?:U(?:\+[0-9A-F]{0,5})?)?$")
_PLACEHOLDER_FENCE = "0" * 16
_MARKER_GRAMMAR = re.compile(r"[A-Za-z0-9._-]{1,128}")


def _invalid(message: str) -> DocumentError:
    return DocumentError("input_invalid", message)


def is_key(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= grammars.KEY_MAX
        and _KEY.fullmatch(value) is not None
    )


# -- fields -------------------------------------------------------------------------------------


def _text(value: str, cap: int) -> str:
    """``value`` cut to ``cap``, neutralized, and cut again (a marker is longer than its source)."""
    if cap <= 0:
        return ""
    clean = render.neutralize_untrusted(value[:cap])
    if len(clean) <= cap:
        return clean
    cut = clean[:cap]
    partial = _PARTIAL_MARKER.search(cut)
    if partial and _MARKER.match(clean, partial.start()):
        cut = cut[: partial.start()]  # the cut fell inside a ``<U+XXXX>`` marker: drop it whole
    return cut


def _name(raw: Any, cap: int = NAME_CHARS) -> str | None:
    name = raw.get("name") if isinstance(raw, dict) else None
    return _text(name, cap) if isinstance(name, str) else None


def _link(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    key = raw.get("key")
    if not isinstance(key, str) or not key.isascii() or len(key) > NAME_CHARS:
        return None
    key = key.upper()
    if not is_key(key):
        return None
    title = raw.get("title")
    return {"key": key, "title": _text(title, LINK_TITLE_CHARS) if isinstance(title, str) else None}


def _sprint(view: FieldsView) -> str:
    sprints = view.get("sprints")
    if not view.known("sprints") or not isinstance(sprints, list) or len(sprints) > MAX_ITEMS:
        return "none"
    states = {s.get("state") for s in sprints if isinstance(s, dict)}
    for state in ("active", "future", "closed"):
        if state in states:
            return state
    return "none"


def _labels(view: FieldsView) -> list[str]:
    labels = view.get("labels")
    if not isinstance(labels, list) or len(labels) > MAX_ITEMS:
        return []
    out = [x for x in labels if isinstance(x, str)][:LABELS]
    return [_text(x, LABEL_CHARS) for x in out]


def _estimate(view: FieldsView) -> int | float | None:
    if estimate_of(view) is None:
        return None
    raw = view.get("estimate")
    if isinstance(raw, int) and raw.bit_length() > 64:
        return None
    return raw  # type: ignore[no-any-return]


def _signals(candidate: Candidate) -> dict[str, float | None]:
    out: dict[str, float | None] = dict.fromkeys(SIGNALS)
    for term in candidate.score.terms:
        if term.signal in out and term.normalized is not None:
            out[term.signal] = float(round_half_up(Fraction(term.normalized), 4))
    return out


def _one(candidate: Candidate, position: int, description_chars: int, today: Any) -> dict[str, Any]:
    ticket = candidate.ticket
    if not is_key(ticket.key):
        raise _invalid("a candidate key is not a ticket key")
    view = FieldsView(ticket)
    readable = not (ticket.tombstone or ticket.degraded)
    title = view.get("title") if view.known("title") else None
    description = ticket.description if readable else None
    created = parse_ts(view.get("created")) if view.known("created") else None
    due = view.get("due_date") if view.known("due_date") else None
    return {
        "key": ticket.key,
        "position": position,
        "deterministic_score": float(candidate.score.total),
        "signals": _signals(candidate),
        "title": _text(title, TITLE_CHARS) if isinstance(title, str) else "",
        "description": None if description is None else _text(description, description_chars),
        "type": _name(view.get("type")) if view.known("type") else None,
        "status": _name(view.get("status")) if view.known("status") else None,
        "priority": _name(view.get("priority")) if view.known("priority") else None,
        "estimate": _estimate(view),
        "sprint": _sprint(view),
        "epic": _link(view.get("epic")) if view.known("epic") else None,
        "parent": _link(view.get("parent")) if view.known("parent") else None,
        "labels": _labels(view),
        "due_date": due if parse_date(due) is not None else None,
        "age_days": None if created is None else max(0, (today - created.date()).days),
    }


def build_input(
    *,
    run_id: str,
    board: str,
    goals: str,
    prioritized_epics: Sequence[str],
    candidates: Sequence[Candidate],
    description_chars: int,
    now: datetime,
) -> dict[str, Any]:
    """The input document for ``candidates`` (already in deterministic order, 1 to 30 of them).

    ``position`` is the 1-based index in the given order. Selecting the candidates (the board's
    top ``top_n`` that are eligible and not pinned) is the caller's job, and so is dropping
    ambiguous keys: the duplicate-key check below is a defensive guard (``input_invalid``), so the
    caller (selection, #34) must pre-filter keys that occur at more than one site.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if not _RUN_ID.fullmatch(run_id):
        raise _invalid("run_id is not 32 lowercase hex characters")
    if not _BOARD.fullmatch(board):
        raise _invalid("board is not a board name")
    if not isinstance(goals, str) or len(goals) > MAX_GOALS:
        raise _invalid(f"goals is not a string of at most {MAX_GOALS} characters")
    if isinstance(prioritized_epics, str) or not all(is_key(k) for k in prioritized_epics):
        raise _invalid("prioritized_epics must be a list of ticket keys")
    if not 0 <= description_chars <= MAX_DESCRIPTION:
        raise _invalid(f"description_chars must be 0 to {MAX_DESCRIPTION}")
    if not 1 <= len(candidates) <= MAX_CANDIDATES:
        raise _invalid(f"candidates must be 1 to {MAX_CANDIDATES}")
    keys = [c.ticket.key for c in candidates]
    if len(set(keys)) != len(keys):
        raise _invalid("duplicate candidate key")
    today = now.astimezone(UTC).date()
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "board": board,
        "goals": goals,
        "prioritized_epics": list(prioritized_epics),
        "candidates": [
            _one(c, i, description_chars, today) for i, c in enumerate(candidates, start=1)
        ],
    }


# -- serialization ------------------------------------------------------------------------------


def canonical_json(value: Any) -> bytes:
    """Sorted keys, compact separators, ASCII only, no NaN or infinity (ValueError)."""
    text = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    return text.encode("ascii")


def _md(doc: dict[str, Any], fence_id: str) -> str:
    body = json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False)
    body = _TAG.sub(r"&lt;\1untrusted", body)
    opening = f'<untrusted source="ticket-queue-input" id="{fence_id}">'
    return f'{opening}\n{body}\n</untrusted id="{fence_id}">'


def _size(doc: dict[str, Any]) -> int:
    return len(_md(doc, _PLACEHOLDER_FENCE).encode("ascii"))


def fit_input(doc: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """``doc`` with candidates dropped from the bottom until ``candidates.md`` fits 64 KiB.

    Returns the (possibly new) document and the dropped keys, best first. The input is not
    changed. ``input_invalid`` when even one candidate does not fit, or a line is over 16 KiB.
    """
    candidates = list(doc["candidates"])
    keep = len(candidates)
    fitted = doc
    while True:
        if keep < 1:
            raise _invalid("the input document does not fit 64 KiB with one candidate")
        fitted = doc if keep == len(candidates) else dict(doc, candidates=candidates[:keep])
        if _size(fitted) <= MAX_MD_BYTES:
            break
        keep -= 1
    text = _md(fitted, _PLACEHOLDER_FENCE)
    if any(len(line) > MAX_LINE for line in text.split("\n")):
        raise _invalid("a line of the input document is longer than 16 KiB")
    return fitted, [c["key"] for c in candidates[keep:]]


@dataclass(frozen=True)
class Rendered:
    text: str
    kept: tuple[str, ...]  # candidate keys in the text, in order
    dropped: tuple[str, ...]  # candidate keys cut for size, best first


def render_candidates_md(doc: dict[str, Any], *, fence_id: str | None = None) -> Rendered:
    """The fenced ``candidates.md`` text (fresh random fence id unless given)."""
    if fence_id is None:
        fence_id = secrets.token_hex(8)
    elif not _FENCE_ID.fullmatch(fence_id):
        raise ValueError("fence_id must be 16 lowercase hex characters")
    fitted, dropped = fit_input(doc)
    return Rendered(
        _md(fitted, fence_id),
        tuple(c["key"] for c in fitted["candidates"]),
        tuple(dropped),
    )


def render_stdin(doc: dict[str, Any]) -> tuple[bytes, list[str]]:
    """The canonical JSON a custom command reads (fitted like candidates.md), and dropped keys."""
    fitted, dropped = fit_input(doc)
    return canonical_json(fitted), dropped


# -- hash ---------------------------------------------------------------------------------------


def input_hash(
    rerank: Rerank,
    *,
    keys: Iterable[str],
    goals: str,
    prioritized_epics: Sequence[str],
    plugin_hash: str | None,
    marker: str | None,
) -> str:
    """The input hash: sha256 of the canonical JSON of the interface's list of inputs.

    ``keys`` is the candidate set before any drop. A bundled run passes ``plugin_hash`` (from
    ``plugin_check.plugin_dir_hash``); a run with ``rerank.command`` passes None and its argv is
    hashed instead. ``marker`` is the marker the run is validated against (None: no check, which a
    custom command always has, so a command run passes None whatever the bundled marker is): for
    the bundled slot a marker change makes stored results miss once. Ticket text and scores are
    excluded on purpose (cost).
    """
    ordered = sorted(keys)
    if len(set(ordered)) != len(ordered) or not all(is_key(k) for k in ordered):
        raise _invalid("the candidate keys are not distinct ticket keys")
    if (rerank.command is None) == (plugin_hash is None):
        raise ValueError("exactly one of rerank.command and plugin_hash is hashed")
    if plugin_hash is not None and not _SHA256.fullmatch(plugin_hash):
        raise ValueError("plugin_hash is not a sha256 hex digest")
    if marker is not None and not _MARKER_GRAMMAR.fullmatch(marker):
        raise ValueError("marker does not match the marker grammar")
    obj = {
        "v": 1,
        "keys": ordered,
        "goals": goals,
        "prioritized_epics": list(prioritized_epics),
        "skill": rerank.skill,
        "model": rerank.model,
        "top_n": rerank.top_n,
        "description_chars": rerank.description_chars,
        "plugin": plugin_hash,
        "command": None if rerank.command is None else list(rerank.command),
        "marker": marker,
    }
    return hashlib.sha256(canonical_json(obj)).hexdigest()
