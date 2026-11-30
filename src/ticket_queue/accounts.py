"""The ``whoami`` identity per site and its storage (issue #20).

``fetch_whoami`` runs ``ticketctl whoami --site S`` and validates the (untrusted) answer;
``refresh_account`` fetches, stores and falls back to the stored account; the read helpers
(``account_id``, ``account_ids``, ``stored_account``) are what the rules, scoring and the query
evaluator call for ``me``.

One account per site: the ``accounts`` table's key allows two rows for a site, so the writer
deletes the site's other rows and a reader that finds more than one (or an id that is not of the
grammar) says unknown rather than guess. A stored account never expires: a failed ``whoami`` keeps
it (interface.md, refresh), and only a good answer replaces it. ``me`` compares exact,
case-sensitive account ids; a null or missing id never matches (callers test ``if not account_id``).
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from . import gateway, render
from .config_model import Ticketctl
from .exitcodes import TqError
from .store import Store, Tx, format_ts

ACCOUNT_ID = re.compile(r"[A-Za-z0-9:_.-]{1,128}")  # tests/pinned/ticketctl defs: account_id
SITE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
DISPLAY_MAX = 256
# Seconds for one ``whoami`` call: above ticketctl's own 120 s whole-command deadline, so ticketctl
# reports its ``timeout`` envelope before this tool kills it.
WHOAMI_TIMEOUT = 130.0
_RAW_DISPLAY_CAP = 4096  # characters looked at before sanitizing (a hostile name may be huge)


@dataclass(frozen=True)
class Account:
    site: str
    account_id: str
    display_name: str | None
    fetched_at: str  # ``Z`` timestamp of the whoami call that produced it


@dataclass(frozen=True)
class WhoamiFailure:
    """Why a ``whoami`` call gave no account.

    ``kind``: ``ticketctl`` (non-zero exit or error envelope), ``gateway`` (deadline, output cap,
    spawn failure) or ``invalid_response`` (malformed output; ``reason`` names the check:
    ``malformed``, ``site``, ``account_id`` or ``display_name``). ``message`` is fixed text: the
    child's own text is never copied into it.
    """

    kind: str
    code: str | None = None
    reason: str | None = None
    message: str = ""
    lower_error: dict[str, Any] | None = None


@dataclass(frozen=True)
class WhoamiResult:
    site: str
    account: Account | None = None
    failure: WhoamiFailure | None = None


@dataclass(frozen=True)
class SiteAccount:
    """The account in effect for a site after a refresh-time ``whoami``."""

    site: str
    account: Account | None  # the fresh one, else the stored one, else None
    fresh: bool  # the account came from this run's call
    failure: WhoamiFailure | None  # set when the call failed (the stored account, if any, stands)

    @property
    def account_id(self) -> str | None:
        return self.account.account_id if self.account else None

    @property
    def me_unknown(self) -> bool:
        """True when no account is known: the board warns ``me_unknown``."""
        return self.account is None


# --- the call --------------------------------------------------------------------------------


def _text(value: Any) -> str | None:
    return value[:64] if isinstance(value, str) and value.isprintable() else None


def _clock() -> datetime:
    return datetime.now(UTC)


# The one shape of ``fetched_at`` (``format_ts`` output); any other stored stamp is malformed.
_TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_TS_GLOB = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z"


def _invalid(site: str, reason: str, message: str) -> WhoamiResult:
    return WhoamiResult(
        site, failure=WhoamiFailure("invalid_response", reason=reason, message=message)
    )


def fetch_whoami(
    site: str, *, ticketctl: Ticketctl, now: datetime, refresh: bool = False
) -> WhoamiResult:
    """Run ``ticketctl whoami`` for ``site`` and check the answer (no store access).

    ``refresh`` adds ``--refresh`` (a full refresh asks the provider, not the cache). A missing
    ticketctl raises ``TqError`` ``tool_missing``; every other failure is in the result.
    """
    if SITE.fullmatch(site) is None:
        raise ValueError(f"not a site name: {site!r}")
    args = ["--site", site, "whoami"]
    if refresh:
        args.append("--refresh")
    try:
        res = gateway.ticketctl(
            args, pass_env=ticketctl.pass_env, config=ticketctl.config, timeout=WHOAMI_TIMEOUT
        )
    except TqError as exc:
        if exc.code == "tool_missing":
            raise
        return WhoamiResult(
            site,
            failure=WhoamiFailure(
                "gateway", code=exc.code, reason=exc.reason, message=f"whoami failed: {exc.message}"
            ),
        )
    if res.returncode != 0 or res.error is not None:
        error = res.error or {}
        code, reason = _text(error.get("code")), _text(error.get("reason"))
        exit_code = res.returncode if res.returncode >= 0 else 128 - res.returncode
        return WhoamiResult(
            site,
            failure=WhoamiFailure(
                "ticketctl",
                code=code,
                reason=reason,
                message=f"ticketctl whoami failed with exit {res.returncode}",
                lower_error={
                    "tool": "ticketctl",
                    "exit": exit_code,
                    "code": code,
                    "reason": reason,
                },
            ),
        )
    data = res.data
    if data is None:
        return _invalid(site, "malformed", "ticketctl whoami printed no JSON object")
    if data.get("site") != site:
        return _invalid(site, "site", "ticketctl whoami answered for another site")
    ident = data.get("account_id")
    if not isinstance(ident, str) or ACCOUNT_ID.fullmatch(ident) is None:
        return _invalid(site, "account_id", "ticketctl whoami returned an invalid account_id")
    display = data.get("display_name", ...)
    if display is ... or not (display is None or isinstance(display, str)):
        return _invalid(site, "display_name", "ticketctl whoami returned an invalid display_name")
    return WhoamiResult(site, account=Account(site, ident, _display(display), format_ts(now)))


def _display(raw: str | None) -> str | None:
    if raw is None:
        return None
    text = render.sanitize_line(raw[:_RAW_DISPLAY_CAP], max_chars=DISPLAY_MAX).strip()
    return text or None


# --- storage ---------------------------------------------------------------------------------


def _valid(account: Account) -> bool:
    return SITE.fullmatch(account.site) is not None and (
        ACCOUNT_ID.fullmatch(account.account_id) is not None
    )


def save_account(tx: Tx, account: Account) -> None:
    """Store ``account`` as the site's only account (inside the caller's write transaction)."""
    if not _valid(account):
        raise ValueError("invalid account")
    newer = tx.conn.execute(
        "SELECT 1 FROM accounts WHERE site = ? AND typeof(fetched_at) = 'text' "
        f"AND fetched_at GLOB '{_TS_GLOB}' AND fetched_at > ?",
        (account.site, account.fetched_at),
    ).fetchone()
    if newer is not None:  # a later run already stored a newer answer: keep it (and one row)
        tx.conn.execute(
            "DELETE FROM accounts WHERE site = ? AND rowid NOT IN ("
            "SELECT rowid FROM accounts WHERE site = ? "
            "ORDER BY fetched_at DESC, rowid DESC LIMIT 1)",
            (account.site, account.site),
        )
        return
    tx.conn.execute("DELETE FROM accounts WHERE site = ?", (account.site,))
    tx.conn.execute(
        "INSERT INTO accounts(site, account_id, display_name, fetched_at) VALUES (?, ?, ?, ?)",
        (account.site, account.account_id, account.display_name, account.fetched_at),
    )


def stored_account(conn: sqlite3.Connection, site: str) -> Account | None:
    """The site's stored account; None when none, when two are stored or the row is malformed."""
    rows = conn.execute(
        "SELECT site, account_id, display_name, fetched_at FROM accounts WHERE site = ? LIMIT 2",
        (site,),
    ).fetchall()
    if len(rows) != 1:
        return None
    row_site, ident, display, fetched = rows[0]
    account = Account(row_site, ident, display, fetched)
    if (
        not isinstance(ident, str)
        or not (display is None or isinstance(display, str))
        or not isinstance(fetched, str)
        or _TS.fullmatch(fetched) is None
        or row_site != site
        or not _valid(account)
    ):
        return None
    return account


def account_id(conn: sqlite3.Connection, site: str) -> str | None:
    """The account id ``me`` means on ``site`` (None: unknown, the comparison is ``me_unknown``)."""
    account = stored_account(conn, site)
    return account.account_id if account else None


def account_ids(conn: sqlite3.Connection, sites: Iterable[str]) -> dict[str, str]:
    """``account_id`` for each of ``sites`` that has one."""
    found: dict[str, str] = {}
    for site in dict.fromkeys(sites):
        ident = account_id(conn, site)
        if ident is not None:
            found[site] = ident
    return found


def refresh_account(
    store: Store,
    site: str,
    *,
    ticketctl: Ticketctl,
    refresh: bool = False,
    persist: bool = True,
    clock: Callable[[], datetime] = _clock,
) -> SiteAccount:
    """Read the site's account once: store a good answer, else keep the stored account.

    ``persist=False`` (``refresh --dry-run``) fetches without writing. Call it outside any other
    transaction (it makes the ticketctl call first, then one short write).
    """
    res = fetch_whoami(site, ticketctl=ticketctl, now=store.now, refresh=refresh)
    if res.account is not None:
        # Stamp when the call returned, not at command start: a slower, older run must not
        # overwrite a newer account (save_account keeps the newer row).
        account = replace(res.account, fetched_at=format_ts(clock()))
        if persist:
            with store.write() as tx:
                save_account(tx, account)
        return SiteAccount(site, account, True, None)
    with store.read() as conn:
        kept = stored_account(conn, site)
    return SiteAccount(site, kept, False, res.failure)
