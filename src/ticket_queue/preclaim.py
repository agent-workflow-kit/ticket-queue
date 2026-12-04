"""The synchronous ``pre-claim`` hook: a veto before a new claim is made (#46, design D-38).

docs/interface.md, Hooks. Called by ``claim KEY`` and ``next --claim`` between two transactions:
the first one stored the fresh read and found the ticket eligible for a NEW claim, the second one
(after the hook) re-validates everything and writes the claim. No transaction is open while the
hook runs, so a hanging hook can hold up only its own command, and only for its timeout.

Rules: every entry runs ``sh -c`` in its own process group (``gateway.run``) with a small JSON
payload on stdin (identifiers only, never ticket text) and the hook environment of the post-hooks.
Only the exit code ``VETO_EXIT`` (11) vetoes; a crash, a signal, a timeout, any other exit code, an
output flood or a command that cannot start fails open (the claim proceeds) with the warning
``pre_claim_failed``. The first veto stops the remaining entries.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from . import gateway, grammars, outbox, render
from .config import Config
from .config_model import PreClaimEntry
from .store import format_ts

VETO_EXIT = 11
REASON_MAX = 200


@dataclass
class Verdict:
    vetoed: bool = False
    reason: str | None = None  # the hook's first output line, sanitized (a veto only)
    warnings: list[dict[str, Any]] = field(default_factory=list)  # one per failed entry


def wanted(cfg: Config) -> bool:
    return bool(cfg.hooks.pre_claim)


def _timeout_s(entry: PreClaimEntry) -> float:
    raw = entry.timeout
    seconds = float(raw) if isinstance(raw, int) else grammars.parse_duration(raw).total_seconds()
    return min(max(seconds, 0.001), 60.0)


def _reason(stdout: str) -> str | None:
    for line in stdout.splitlines():
        if line.strip():
            return render.sanitize_line(line.strip(), max_chars=REASON_MAX)
    return None


def _failure(key: str, how: str) -> dict[str, Any]:
    return {
        "code": "pre_claim_failed",
        "key": key,
        "message": f"the pre-claim hook failed for {key} ({how}); the claim proceeded",
    }


def check(
    cfg: Config, *, site: str, key: str, board: str | None, holder: str | None, ttl_s: int
) -> Verdict:
    """Run every ``pre-claim`` entry for the ticket; the first veto wins."""
    verdict = Verdict()
    payload = json.dumps(
        outbox.pre_claim_payload(
            format_ts(datetime.now(UTC)), site=site, key=key, board=board, holder=holder,
            ttl_s=ttl_s,
        ),
        ensure_ascii=True, allow_nan=False, sort_keys=True,
    )  # fmt: skip
    object_id = outbox.ticket_object_id(site, key)
    for entry in cfg.hooks.pre_claim:
        env = outbox.hook_env(cfg, "pre-claim", "ticket", object_id, os.environ)
        try:
            done = gateway.run(
                ["sh", "-c", entry.cmd], stdin=payload, timeout=_timeout_s(entry), env=env,
                max_output=outbox.HOOK_OUTPUT_CAP, term_grace=outbox.HOOK_TERM_GRACE_S,
            )  # fmt: skip
        except gateway.DeadlineExceeded:
            verdict.warnings.append(_failure(key, "timed out"))
            continue
        except gateway.OutputTooLarge:
            verdict.warnings.append(_failure(key, "too much output"))
            continue
        except (gateway.GatewayError, ValueError, OSError):
            verdict.warnings.append(_failure(key, "could not run"))
            continue
        if done.returncode == VETO_EXIT:
            verdict.vetoed = True
            verdict.reason = _reason(done.stdout)
            return verdict
        if done.returncode != 0:
            how = f"exit {done.returncode}" if done.returncode > 0 else "killed by a signal"
            verdict.warnings.append(_failure(key, how))
    return verdict
