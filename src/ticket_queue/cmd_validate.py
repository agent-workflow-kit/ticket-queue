"""``validate`` without ``--probe``: offline checks of config, plugin, profile and sibling tools.

Registered in ``cli.HANDLERS`` by name (see ``cli._lazy``). Exit 0 when every check is ok (a
warning never fails it), exit 12 with the normal output when a check fails; an invalid config
never reaches this module (the loader exits 2 naming the key). No check makes a model call.

The checks, in order: ``config``, ``plugin`` and ``profile`` (always: the bundled files or the
custom ones), ``goals_file.<board>`` for each board with a ``goals_file``, ``cron.env_file`` (only
when the key is set: the rules of ``cron install``), ``ticketctl`` and ``claude-session`` (the
latter ``not needed`` unless the global ``rerank.enabled`` is true and ``rerank.command`` is null).
Child output is never echoed (it is untrusted); a check says what
failed and, for a sibling, the exit code.

``--probe`` (``probe.run_probe``) runs after these checks: one re-rank of the sample through the
configured slot, reported as the ``probe`` check and object; ``sandbox_inactive`` is warned when
the probe's sandbox was inactive. It changes no durable state.
The ``tickets`` check (D-40) appears only when stored ticket rows cannot be read: it fails with
their count (never a key or content). It reads the rows without the housekeeping sweep.
``undelivered_events`` and the ``orphan_events`` warning come from the store (read only; a
missing or unreadable store reports 0).
The per-site checks follow the ``ticketctl`` check: ``whoami.<site>`` (``ticketctl whoami``, read
through ``accounts.fetch_whoami``, nothing is stored) and ``fields.<site>`` (``ticketctl fields
check``: ok when it lists no problem) for each site of an enabled board. They are skipped when the
``ticketctl`` check itself failed (it already fails the run). Only fixed text, exit codes and
logical field names appear in their messages.
"""

from __future__ import annotations

import os
import re
import sqlite3
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from . import accounts, cron, gateway, inputfile, model, outbox, probe, render, store
from .cli import Context, Outcome
from .config import Config
from .exitcodes import TqError
from .plugin_check import LaunchFailed, bundled_plugin_dir, check_plugin_dir, effective_marker
from .profile_check import allows_skill, load_profile

CLAUDE_SESSION_FLOOR = (0, 37, 0)
SIBLING_TIMEOUT = 30.0  # seconds for one ``--version`` call (only)
# One ``fields check`` call: above ticketctl's own 120 s whole-command deadline, so ticketctl
# reports its ``timeout`` envelope before this tool kills it.
FIELDS_CHECK_TIMEOUT = 130.0
# Wider than ticketctl's pinned field-name grammar (display names may be dotted or mixed case).
_LOGICAL = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,63}")
MESSAGE_MAX = 1024  # schemas/defs.json: check and warning messages
GOALS_CAP = inputfile.GOALS_CAP
_VERSION = re.compile(r"^(?P<tool>[a-z-]+) (?P<version>[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6})$")

Check = dict[str, Any]


def _msg(text: str) -> str:
    return render.sanitize_line(text, max_chars=MESSAGE_MAX)


def _check(name: str, ok: bool, message: str | None = None, count: int | None = None) -> Check:
    check: Check = {"name": name, "ok": ok}
    if message is not None:
        check["message"] = _msg(message)
    if count is not None:
        check["count"] = count
    return check


def _warning(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": _msg(message)}


# --- plugin, profile, goals ----------------------------------------------------------------


def _plugin_check(cfg: Config) -> Check:
    custom = cfg.rerank.plugin_dir is not None
    path = Path(cfg.rerank.plugin_dir) if cfg.rerank.plugin_dir else bundled_plugin_dir()
    problems = check_plugin_dir(path, cfg.rerank.skill, custom=custom)
    try:
        effective_marker(cfg.rerank)  # reads the bundled reference file when it is the default
    except LaunchFailed as err:
        problems.append(str(err))
    if problems:
        extra = f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""
        return _check("plugin", False, problems[0] + extra)
    return _check("plugin", True, "custom plugin directory" if custom else "bundled plugin")


def _profile_check(cfg: Config) -> tuple[Check, list[dict[str, str]]]:
    configured = cfg.rerank.permission_profile
    if configured is None:
        path = bundled_plugin_dir() / "profiles" / "rank.yaml"
    elif configured == "-":
        path = Path(os.path.abspath(configured))  # a file named "-", never standard input
    else:
        path = Path(configured)
    try:
        profile = load_profile(path)
    except TqError as err:
        return _check("profile", False, err.message), []
    warnings: list[dict[str, str]] = []
    if not allows_skill(profile, cfg.rerank.skill):
        warnings.append(
            _warning(
                "profile_skill_mismatch",
                f"the permission profile has no allow rule Skill({cfg.rerank.skill})",
            )
        )
    return _check("profile", True, "custom profile" if configured else "bundled profile"), warnings


def _goals_checks(cfg: Config) -> list[Check]:
    checks: list[Check] = []
    for name, board in cfg.boards.items():
        if board.goals_file is None:
            continue
        base = cfg.config_dir or Path()
        try:
            inputfile.read_text_file(
                base / board.goals_file, cap=GOALS_CAP, what=f"boards.{name}.goals_file"
            )
        except TqError as err:
            checks.append(_check(f"goals_file.{name}", False, err.message))
        else:
            checks.append(_check(f"goals_file.{name}", True))
    return checks


def _cron_checks(cfg: Config) -> list[Check]:
    if cfg.cron.env_file is None:
        return []
    try:
        cron.check_env_file(cfg.cron.env_file)
    except TqError as err:
        return [_check("cron.env_file", False, err.message)]
    return [_check("cron.env_file", True)]


# --- sibling tools -------------------------------------------------------------------------


def _parse_version(tool: str, stdout: str) -> str | None:
    lines = stdout.strip().splitlines()
    match = _VERSION.fullmatch(lines[0]) if len(lines) == 1 else None
    return match["version"] if match and match["tool"] == tool else None


def _sibling(tool: str, result_or_error: Any) -> tuple[Check, str | None]:
    """The check and version of one ``<tool> --version`` call (a ToolResult or a TqError)."""
    if isinstance(result_or_error, TqError):
        return _check(tool, False, result_or_error.message), None
    result: gateway.ToolResult = result_or_error
    if result.returncode != 0:
        return _check(tool, False, f"{tool} --version exited {result.lower_error()['exit']}"), None
    version = _parse_version(tool, result.stdout)
    if version is None:
        return _check(tool, False, f"{tool} --version printed an unrecognized version"), None
    return _check(tool, True, f"version {version}"), version


def _call(tool: str, cfg: Config) -> Any:
    try:
        if tool == "ticketctl":
            return gateway.ticketctl(
                ["--version"],
                pass_env=cfg.ticketctl.pass_env,
                config=cfg.ticketctl.config,
                timeout=SIBLING_TIMEOUT,
            )
        return gateway.claude_session(
            ["--version"], pass_env=cfg.claude_session.pass_env, timeout=SIBLING_TIMEOUT
        )
    except TqError as err:
        if err.code in ("tool_missing", "lower_failed"):
            return err
        raise


def _sites(cfg: Config) -> list[str]:
    """The sites of the enabled boards, sorted (a board's site is resolved by the loader)."""
    return sorted({b.site for b in cfg.boards.values() if b.enabled and b.site is not None})


def _whoami_check(cfg: Config, site: str) -> Check:
    name = f"whoami.{site}"
    try:
        res = accounts.fetch_whoami(
            site, ticketctl=cfg.ticketctl, now=datetime.now(UTC), refresh=True
        )
    except TqError as err:
        if err.code in ("tool_missing", "lower_failed"):
            return _check(name, False, err.message)
        raise
    if res.account is not None:
        return _check(name, True, "account resolved")
    failure = res.failure
    assert failure is not None
    return _check(name, False, failure.message)


def _logical(name: str) -> str:
    """A logical field name from the child, echoed only when it is of the field-name grammar."""
    return name if _LOGICAL.fullmatch(name) else "?"


_FIELD_PROBLEMS = {"missing", "ambiguous", "type_mismatch"}


def _fields_check(cfg: Config, site: str) -> Check:
    name = f"fields.{site}"
    try:
        res = gateway.ticketctl(
            ["--site", site, "fields", "check"],
            pass_env=cfg.ticketctl.pass_env,
            config=cfg.ticketctl.config,
            timeout=FIELDS_CHECK_TIMEOUT,
        )
    except TqError as err:
        if err.code in ("tool_missing", "lower_failed"):
            return _check(name, False, err.message)
        raise
    if res.returncode != 0 or res.error is not None:
        return _check(name, False, f"fields check exited {res.lower_error()['exit']}")
    data = res.data
    problems = data.get("problems") if data is not None else None
    if (
        data is None
        or data.get("site") != site
        or not isinstance(problems, list)
        or not all(
            isinstance(p, dict)
            and isinstance(p.get("logical"), str)
            and p.get("problem") in _FIELD_PROBLEMS
            for p in problems
        )
    ):
        return _check(name, False, "fields check printed an unrecognized answer")
    if not problems:
        return _check(name, True, "mappings are sound")
    shown = ", ".join(f"{_logical(p['logical'])} ({p['problem']})" for p in problems[:5])
    more = f" and {len(problems) - 5} more" if len(problems) > 5 else ""
    return _check(name, False, f"{len(problems)} field problem(s): {shown}{more}")


def _site_checks(cfg: Config) -> list[Check]:
    result: list[Check] = []
    for site in _sites(cfg):
        result.append(_whoami_check(cfg, site))
        result.append(_fields_check(cfg, site))
    return result


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _claude_session_needed(cfg: Config) -> bool:
    return cfg.rerank.enabled and cfg.rerank.command is None


# --- warnings ------------------------------------------------------------------------------


def _exact(value: Fraction) -> str:
    """The exact decimal of ``value`` (denominator 2^a*5^b); no exponent, no trailing zeros."""
    denominator = value.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    if denominator != 1:
        raise ValueError(f"not a terminating decimal: {value}")
    digits = max(twos, fives)
    scaled = abs(value.numerator) * 10**digits // value.denominator
    text = str(scaled).rjust(digits + 1, "0")
    if digits:
        text = f"{text[:-digits]}.{text[-digits:]}".rstrip("0").rstrip(".")
    return f"-{text}" if value < 0 else text


def _weights_warning(cfg: Config) -> list[dict[str, str]]:
    """``weights_differ``: the exact weight sums of the enabled boards are not all equal."""
    sums = {
        name: sum((Fraction(str(v)) for v in board.weights.model_dump().values()), Fraction(0))
        for name, board in cfg.boards.items()
        if board.enabled
    }
    if len(set(sums.values())) <= 1:
        return []
    shown = ", ".join(f"{name}={_exact(total)}" for name, total in sums.items())
    return [_warning("weights_differ", f"the weight sums of the boards differ: {shown}")]


def _pass_env_warning(cfg: Config) -> list[dict[str, str]]:
    shared = sorted(set(cfg.ticketctl.pass_env) & set(cfg.claude_session.pass_env))
    if not shared:
        return []
    names = ", ".join(shared)
    return [
        _warning(
            "pass_env_overlap",
            f"ticketctl.pass_env and claude_session.pass_env both list: {names}",
        )
    ]


def _outbox(cfg: Config) -> tuple[int, list[dict[str, str]]]:
    """The undelivered count and the ``orphan_events`` warning (never creates the store)."""
    if not store.exists():
        return 0, []
    try:
        with store.Store.open() as opened, opened.read() as conn:
            total = outbox.undelivered_count(conn)
            orphans = outbox.orphan_count(conn, cfg.hooks)
    except TqError:
        return 0, []
    if not orphans:
        return total, []
    message = (
        f"{orphans} undelivered event row(s) belong to a hook entry whose cmd was edited or "
        "removed; they end with a final hook_failed record"
    )
    return total, [_warning("orphan_events", message)]


# --- the command ---------------------------------------------------------------------------


def _text(data: dict[str, Any]) -> str:
    lines = []
    for c in data["checks"]:
        suffix = f": {c['message']}" if "message" in c else ""
        lines.append(f"{'ok  ' if c['ok'] else 'FAIL'} {c['name']}{suffix}")
    lines += [f"warning {w['code']}: {w['message']}" for w in data["warnings"]]
    return "".join(f"{render.sanitize_line(line)}\n" for line in lines)


def _views_checks(cfg: Config) -> list[Check]:
    """One failing ``views`` check naming the first skipped saved view; none when all are fine.

    The views are skipped at load, never an error (a bad view cannot stop another command), so
    this is where a user finds out; nothing is added to the output when no view was skipped.
    """
    summary = cfg.saved_views.summary()
    # The check name already says "views"; the TUI status line keeps the full line.
    return [_check("views", False, summary.removeprefix("views: "))] if summary else []


def _tickets_checks() -> list[Check]:
    """One failing ``tickets`` check with the count of unreadable stored ticket rows (D-40).

    Reads every ``tickets`` row in one read transaction, without the sweep (which deletes some
    damaged rows) and writes nothing. Every unreadable row counts, a damaged tombstone and a row
    whose ``site`` or ``key`` is not UTF-8 too, so the number never depends on whether the ticket
    would have been hidden. Nothing is added when there is no store, it cannot be read, or every
    row is readable.
    """
    if not store.exists():
        return []
    junk: list[tuple[str, str]] = []
    hidden_junk: list[tuple[str, str]] = []
    try:
        with store.Store.open() as opened, opened.read() as conn:
            for _ in model.load_all(conn, junk, hidden_junk):
                pass
    except (TqError, sqlite3.Error):
        return []
    n = len(junk) + len(hidden_junk)
    if n == 0:
        return []
    plural = "s" if n != 1 else ""
    return [_check("tickets", False, f"{n} stored ticket row{plural} cannot be read", n)]


def validate(ctx: Context) -> Outcome:
    cfg = ctx.cfg
    checks: list[Check] = [_check("config", True, "valid")]
    checks.append(_plugin_check(cfg))
    profile_check, profile_warnings = _profile_check(cfg)
    checks.append(profile_check)
    checks += _goals_checks(cfg)
    checks += _views_checks(cfg)
    checks += _tickets_checks()
    checks += _cron_checks(cfg)
    tc_check, tc_version = _sibling("ticketctl", _call("ticketctl", cfg))
    checks.append(tc_check)
    if tc_check["ok"]:
        checks += _site_checks(cfg)
    cs_version: str | None = None
    if _claude_session_needed(cfg):
        cs_check, cs_version = _sibling("claude-session", _call("claude-session", cfg))
        if cs_version is not None and _version_tuple(cs_version) < CLAUDE_SESSION_FLOOR:
            floor = ".".join(map(str, CLAUDE_SESSION_FLOOR))
            older = f"version {cs_version} is older than {floor}"
            cs_check = _check("claude-session", False, older)
        checks.append(cs_check)
    else:
        checks.append(_check("claude-session", True, "not needed"))
    probe_data: dict[str, Any] | None = None
    probe_warnings: list[dict[str, str]] = []
    if ctx.args.probe:  # after the offline checks, which stay as they are
        result = probe.run_probe(cfg)
        probe_data = result.data()
        checks.append(_check("probe", result.ok, result.message))
        if result.sandbox_active is False:
            probe_warnings.append(
                _warning("sandbox_inactive", "the probe ran with the sandbox inactive")
            )
    ok = all(c["ok"] for c in checks)
    undelivered, outbox_warnings = _outbox(cfg)
    data: dict[str, Any] = {
        "ok": ok,
        "checks": checks,
        "claude_session_version": cs_version,
        "ticketctl_version": tc_version,
        "probe": probe_data,
        "undelivered_events": undelivered,
        "warnings": [
            *profile_warnings,
            *_weights_warning(cfg),
            *_pass_env_warning(cfg),
            *outbox_warnings,
            *probe_warnings,
        ],
    }
    return Outcome(exit_code=0 if ok else 12, data=data, text=_text(data))
