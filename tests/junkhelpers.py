"""Junk ticket rows for the robustness tests (issue #120).

A junk row is a ``tickets`` row whose ``ticket_json`` cannot be read as a stored ticket: no
supported writer produces one (the single writer stores a dict it validated), so the tests inject
them straight into the store through its own connection, in the test's private state directory.
"""

from __future__ import annotations

import json

from ticket_queue.store import Store

from .fakes import ticket

# name -> the value stored in ``ticket_json`` (str is TEXT; bytes is a BLOB).
JUNK: dict[str, str | bytes] = {
    "invalid_json": "{not json",
    "empty_text": "",
    "list": "[]",
    "string": '"x"',
    "null": "null",
    "number": "123",
    "true": "true",
    "empty_object": "{}",
    "nan": '{"key": "ZZ-9", "site": "main", "priority": NaN}',
    "invalid_utf8_blob": b'{"key": "ZZ-9", "title": "\xff\xfe\x80"}',
    "nul_text": "\x00",
    "nul_in_json": '{"key": "ZZ-9", "site": "main", "title": "a\\u0000b"}',
    "deep_nesting": "[" * 200_000 + "]" * 200_000,
    "deep_object_nesting": '{"a":' * 50_000 + "1" + "}" * 50_000,
    "oversized": json.dumps({"key": "ZZ-9", "site": "main", "title": "x" * (9 << 20)}),
}

# Missing one required key at a time, and wrong types for the fields the readers look at.
_VALID = ticket("ZZ-9")
for _name in ("key", "site", "status", "labels", "priority", "title"):
    JUNK[f"missing_{_name}"] = json.dumps({k: v for k, v in _VALID.items() if k != _name})
JUNK["labels_not_list"] = json.dumps({**_VALID, "labels": "backend"})
JUNK["labels_not_strings"] = json.dumps({**_VALID, "labels": [1, None, {}]})
JUNK["status_string"] = json.dumps({**_VALID, "status": "To Do"})
JUNK["status_list"] = json.dumps({**_VALID, "status": []})
JUNK["sprints_not_list"] = json.dumps({**_VALID, "sprints": 7})
JUNK["key_wrong_type"] = json.dumps({**_VALID, "key": 5})
JUNK["key_mismatch"] = json.dumps({**_VALID, "key": "OTHER-1"})
JUNK["incomplete_string"] = json.dumps({**_VALID, "incomplete": "estimate"})
JUNK["blocked_string"] = json.dumps({**_VALID, "blocked": "yes"})
JUNK["title_number"] = json.dumps({**_VALID, "title": 5})
JUNK["estimate_text"] = json.dumps({**_VALID, "estimate": "three"})
JUNK["fields_ok_but_key_is_list"] = json.dumps({**_VALID, "key": ["ZZ-9"]})

# Valid stored tickets that merely lack a field (unknown, as for a stub or a tombstone), or carry
# a NUL in text: they stay readable and must still never crash a command.
TOLERATED = frozenset(
    {
        "missing_status",
        "missing_labels",
        "missing_priority",
        "missing_title",
        "estimate_text",
        "nul_in_json",
    }
)
UNREADABLE = sorted(set(JUNK) - TOLERATED)


def inject(key: str, value: str | bytes, *, board: str | None = "zeta", site: str = "main") -> None:
    """Write a ``tickets`` row with ``value`` as its ``ticket_json`` (and a board membership)."""
    with Store.open() as store, store.write() as tx:
        tx.conn.execute(
            "INSERT OR REPLACE INTO tickets (site, key, ticket_json, degraded, read_at, "
            "first_seen, last_seen) VALUES (?, ?, ?, 0, '2026-12-01T00:00:00Z', "
            "'2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
            (site, key, value),
        )
        if board is not None:
            tx.conn.execute(
                "INSERT OR REPLACE INTO board_members (board, site, key, first_seen, last_seen) "
                "VALUES (?, ?, ?, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
                (board, site, key),
            )
