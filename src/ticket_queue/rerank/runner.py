"""The custom re-rank command runner (docs/interface.md, Slot contract; design: Error handling).

``rerank.command`` is an argv list run through ``gateway.run`` (no shell, own process group killed
on expiry before its leader is reaped, never ``os.environ`` inherited). This module adds what the
slot contract asks of a custom command:

- the input document goes to stdin (canonical JSON, fitted like ``candidates.md``), never argv or
  the environment;
- the environment is ``PATH``, ``HOME``, ``LC_ALL=C`` and ``rerank.env_allowlist`` only;
- the working directory is a private empty directory (mode 0700), removed afterwards;
- exit 0 is required; stdout is at most 32 KiB (one more byte is ``output_invalid``); stderr is
  kept to 4 KiB and sanitized; ``rerank.timeout`` expiry is ``deadline``; stdout and stderr
  together are capped at 98305 bytes, and a command that prints more is killed (``output_invalid``);
- stdout is validated by ``parse_output`` with no marker, so a command that prints
  ``skill_marker`` is ``marker_mismatch``.

``run_command`` returns a ``CommandResult`` or raises ``CommandFailure`` (``command_failed``,
``output_invalid``, ``deadline``) or ``DocumentError`` (the output document's own reasons, and
``input_invalid`` for an input that cannot be fitted). ``CommandResult`` and ``CommandFailure``
carry ``log_fields()``, the fields of the ``rerank`` log record the caller writes; a
``DocumentError`` does not (it has no run id or duration), so the caller builds the fields for it.

The command's process group is killed on a deadline or when a descendant holds the pipes open, but
not after a plain successful run: the command must not leave background processes with detached
stdio. A process that calls ``setsid`` escapes any group kill. Cleaning those up is the command
author's job (the gateway behaves the same way for hooks).

The caller (``rerank.execute``) writes the ``rerank`` record, keeps the deterministic order on
failure and fires ``post-rerank``; this module only classifies. A ``DocumentError`` has no
``log_fields()``, so the caller builds that record itself.
"""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .. import gateway, render, scratch
from ..config_model import Rerank
from ..grammars import parse_duration
from .input_doc import render_stdin
from .output_doc import MAX_BYTES, Output, parse_output

STDOUT_CAP = MAX_BYTES  # a custom command may print this many bytes; one more is output_invalid
STDERR_CAP = 4 * 1024  # bytes of stderr kept (then sanitized)
# The gateway caps stdout and stderr together at STDOUT_CAP + 1 + _STDERR_READ (98305) bytes; past
# that the command is killed (output_invalid). Stderr beyond STDERR_CAP is dropped, not kept.
_STDERR_READ = 64 * 1024


class CommandFailure(Exception):
    """The command did not produce a usable output. ``reason`` is a ``rerank`` log reason.

    ``stderr`` is sanitized and at most ``STDERR_CAP`` bytes before sanitizing; the message never
    contains command output.
    """

    def __init__(
        self,
        reason: str,
        message: str,
        *,
        stderr: str = "",
        exit_code: int | None = None,
        run_id: str | None = None,
        duration_ms: int = 0,
        dropped: int = 0,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.stderr = stderr
        self.exit_code = exit_code
        self.run_id = run_id
        self.duration_ms = duration_ms
        self.dropped = dropped

    def log_fields(self) -> dict[str, Any]:
        return _fields("failed", self.reason, self.run_id, self.duration_ms, self.dropped)


@dataclass(frozen=True)
class CommandResult:
    output: Output
    stderr: str
    dropped: tuple[str, ...]
    run_id: str
    duration_ms: int

    def log_fields(self) -> dict[str, Any]:
        return _fields("ok", None, self.run_id, self.duration_ms, len(self.dropped))


def _fields(
    outcome: str, reason: str | None, run_id: str | None, duration_ms: int, dropped: int
) -> dict[str, Any]:
    return {
        "outcome": outcome,
        "reason": reason,
        "run_id": run_id,
        "duration_ms": duration_ms,
        "candidates_dropped": dropped,
    }


def build_env(allowlist: list[str], environ: Mapping[str, str]) -> dict[str, str]:
    """``PATH``, ``HOME`` (when set), ``LC_ALL=C`` and the allowlisted names that are set."""
    env: dict[str, str] = {}
    for name in ("PATH", "HOME", *allowlist):
        if name != "LC_ALL" and name in environ:
            env[name] = environ[name]
    env["LC_ALL"] = "C"
    return env


def _stderr_text(raw: str) -> str:
    kept = raw.encode("utf-8", errors="surrogateescape")[:STDERR_CAP]
    return render.sanitize_text(kept.decode("utf-8", errors="surrogateescape"))


def _remove_tree(path: str) -> None:
    """Remove ``path`` even when the command left entries it cannot list or unlink (mode 000)."""

    def unlock(_func: Any, failed: str, _exc: BaseException) -> None:
        for target in (failed, os.path.dirname(failed)):
            if target != path and not target.startswith(path + os.sep):
                continue  # never touch anything outside the private workdir
            try:
                if not stat.S_ISLNK(os.lstat(target).st_mode):
                    os.chmod(target, 0o700)
            except OSError:
                pass

    for _ in range(4):  # each pass unlocks one more level of nested directories
        shutil.rmtree(path, onexc=unlock)
        if not os.path.lexists(path):
            return


def run_command(
    config: Rerank,
    doc: dict[str, Any],
    *,
    environ: Mapping[str, str] | None = None,
    dropped: int = 0,
) -> CommandResult:
    """Run ``config.command`` on the input document ``doc`` and validate what it prints.

    ``dropped`` is how many candidates the caller already dropped to fit ``doc``; it is added to
    the count a failure logs (``doc`` is already fitted, so the command itself drops none).
    """
    if not config.command:
        raise ValueError("rerank.command is not set")
    source = os.environ if environ is None else environ
    stdin, cut = render_stdin(doc)  # DocumentError(input_invalid) propagates
    run_id: str = doc["run_id"]
    given = [c["key"] for c in doc["candidates"] if c["key"] not in set(cut)]
    timeout = parse_duration(config.timeout, "rerank.timeout").total_seconds()
    env = build_env(config.env_allowlist, source)

    started = time.monotonic()

    def fail(reason: str, message: str, **kw: Any) -> CommandFailure:
        return CommandFailure(
            reason,
            message,
            run_id=run_id,
            duration_ms=int((time.monotonic() - started) * 1000),
            dropped=len(cut) + dropped,
            **kw,
        )

    if timeout <= 0:
        raise fail("command_failed", "rerank.timeout must be positive")
    try:
        workdir = tempfile.mkdtemp(prefix="tq-rerank-")  # mode 0700, empty
    except OSError as exc:
        raise fail("command_failed", "the re-rank command's directory could not be made") from exc
    try:
        try:
            with scratch.hold(workdir):
                done = gateway.run(
                    config.command,
                    stdin=stdin.decode("utf-8", errors="surrogateescape"),
                    timeout=timeout,
                    env=env,
                    cwd=workdir,
                    max_output=STDOUT_CAP + 1 + _STDERR_READ,
                )
        except gateway.DeadlineExceeded as exc:
            raise fail(
                "deadline",
                f"the re-rank command did not finish within {timeout:g} seconds",
                stderr=_stderr_text(exc.stderr),
            ) from exc
        except gateway.OutputTooLarge as exc:
            raise fail(
                "output_invalid",
                "the re-rank command's combined output cap was exceeded (stdout or stderr flood)",
                stderr=_stderr_text(exc.stderr),
            ) from exc
        except (gateway.GatewayError, ValueError, OSError) as exc:
            raise fail("command_failed", "the re-rank command could not be started") from exc
    finally:
        _remove_tree(workdir)

    stderr = _stderr_text(done.stderr)
    if done.returncode != 0:
        raise fail(
            "command_failed",
            f"the re-rank command exited with status {done.returncode}",
            stderr=stderr,
            exit_code=done.returncode,
        )
    data = done.stdout.encode("utf-8", errors="surrogateescape")  # the exact bytes read
    if len(data) > STDOUT_CAP:
        raise fail(
            "output_invalid", "the re-rank command printed more than its output cap", stderr=stderr
        )
    output = parse_output(data, run_id=run_id, keys=given, marker=None, source="command")
    return CommandResult(
        output, stderr, tuple(cut), run_id, int((time.monotonic() - started) * 1000)
    )
