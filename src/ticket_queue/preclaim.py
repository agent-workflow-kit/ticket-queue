"""The synchronous ``pre-claim`` hook: a veto before a new claim is made (#46, design D-38).

docs/interface.md, Hooks. Called by ``claim KEY`` and ``next --claim`` between two transactions:
the first one stored the fresh read and found the ticket eligible for a NEW claim, the second one
(after the hook) re-validates everything and writes the claim. No transaction is open while the
hook runs, so a hanging hook can hold up only its own command, and only for its timeout.

Rules: every entry runs ``sh -c`` in its own process group (``gateway.run``) with a small JSON
payload on stdin (identifiers only, never ticket text) and the hook environment of the post-hooks.
Only the exit code ``VETO_EXIT`` (11) vetoes; a crash, a signal, a timeout, any other exit code, an
output flood or a command that cannot start fails open (the claim proceeds) with the warning
``pre_claim_failed``. The first veto stops the remaining entries. One ``Budget`` per command bounds
the cumulative hook wall time: each entry's timeout is cut to what is left, and once it is spent
the remaining entries do not run (fail open, ``pre_claim_failed``).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from . import gateway, grammars, outbox, render
from .config import Config
from .config_model import PreClaimEntry
from .store import format_ts

VETO_EXIT = 11
REASON_MAX = 200
BUDGET_S = 60.0  # cumulative hook wall time one command may spend (all entries, all candidates)


def _clock() -> float:
    return time.monotonic()


class Budget:
    """The hook wall time one command has left; ``check`` charges every entry it runs."""

    def __init__(self, total_s: float | None = None) -> None:
        self.total_s = BUDGET_S if total_s is None else total_s
        self.spent = 0.0
        self.runs = 0  # entries started: a hook ran, so time passed and the world may have changed

    def remaining(self) -> float:
        return self.total_s - self.spent

    def exhausted(self) -> bool:
        return self.remaining() <= 0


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


def exhausted_verdict(key: str) -> Verdict:
    """The verdict of a ticket asked after the budget was spent: no entry runs, one warning."""
    return Verdict(warnings=[_failure(key, "pre-claim budget exhausted")])


def check(
    cfg: Config,
    *,
    site: str,
    key: str,
    board: str | None,
    holder: str | None,
    ttl_s: int,
    budget: Budget | None = None,
) -> Verdict:
    """Run every ``pre-claim`` entry for the ticket; the first veto wins."""
    verdict = Verdict()
    budget = Budget() if budget is None else budget
    if budget.exhausted():
        return exhausted_verdict(key)
    try:
        payload = json.dumps(
            outbox.pre_claim_payload(
                format_ts(datetime.now(UTC)), site=site, key=key, board=board, holder=holder,
                ttl_s=ttl_s,
            ),
            ensure_ascii=True, allow_nan=False, sort_keys=True,
        )  # fmt: skip
        object_id = outbox.ticket_object_id(site, key)
    except ValueError:  # an identifier the payload cannot carry: no entry runs, the claim goes on
        verdict.warnings.append(_failure(key, "could not run"))
        return verdict
    for entry in cfg.hooks.pre_claim:
        left = budget.remaining()
        if left <= 0:  # the rest of the entries do not run: one warning for all of them
            verdict.warnings.extend(exhausted_verdict(key).warnings)
            break
        env = outbox.hook_env(cfg, "pre-claim", "ticket", object_id, os.environ)
        began = _clock()
        budget.runs += 1
        try:
            done = gateway.run(
                ["sh", "-c", entry.cmd], stdin=payload, timeout=min(_timeout_s(entry), left),
                env=env, max_output=outbox.HOOK_OUTPUT_CAP, term_grace=outbox.HOOK_TERM_GRACE_S,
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
        finally:
            budget.spent += max(_clock() - began, 0.0)
        if done.returncode == VETO_EXIT:
            verdict.vetoed = True
            verdict.reason = _reason(done.stdout)
            return verdict
        if done.returncode != 0:
            how = f"exit {done.returncode}" if done.returncode > 0 else "killed by a signal"
            verdict.warnings.append(_failure(key, how))
    return verdict
