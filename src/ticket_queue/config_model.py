"""The Pydantic models of ``schemas/config.json`` (interface.md, Config).

Strict throughout: no coercion (``"5"`` is not an int, ``1`` is not a bool), unknown keys refused,
the bounds of the Config table. The JSON schema and these models describe the same document; a
test keeps them in step. Error messages here never echo the offending value.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainValidator,
    StringConstraints,
    field_validator,
    model_validator,
)

from . import grammars
from .exitcodes import TqError

INT_MAX = 2**31 - 1  # the cap of every otherwise unbounded count
DURATION_PATTERN = r"^[0-9]{1,6}(ms|s|m|h|d|w)$"
_DURATION = re.compile(DURATION_PATTERN)


def _within_cap(value: str) -> str:
    """The shared duration grammar's maximum (100 years), so ``now + duration`` stays in range."""
    try:
        grammars.parse_duration(value)
    except TqError:
        raise ValueError("a duration is at most 100 years (3153600000s)") from None
    return value


Duration = Annotated[str, StringConstraints(pattern=DURATION_PATTERN), AfterValidator(_within_cap)]
SiteName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
BoardName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
ProjectKey = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]*$", max_length=64)]
EnvName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")]
Unit = Annotated[float, Field(ge=0, le=1)]
Weight = Annotated[float, Field(ge=0, le=1000)]
KeyInput = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]*-[0-9]+$", max_length=grammars.KEY_MAX)
]

DEFAULT_PRIORITY_MAP: dict[str, float] = {
    "Highest": 1,
    "High": 0.75,
    "Medium": 0.5,
    "Low": 0.25,
    "Lowest": 0,
}


def _unique[T](items: list[T]) -> list[T]:
    if len(set(items)) != len(items):
        raise ValueError("entries must be unique")
    return items


def _upper_unique(items: list[str]) -> list[str]:
    return _unique([item.upper() for item in items])


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, validate_default=False)


# --- plain-value validators (a plain validator keeps error locations at the field) ------


def _enum_or_false(*allowed: str) -> Any:
    def check(value: Any) -> Any:
        if value is False:
            return value
        if isinstance(value, str) and value in allowed:
            return value
        raise ValueError(f"must be false or one of: {', '.join(allowed)}")

    return PlainValidator(check)


def _status_category(value: Any) -> Any:
    if value is False:
        return value
    ok = isinstance(value, list) and 1 <= len(value) <= 2
    if ok and all(isinstance(v, str) and v in ("new", "indeterminate") for v in value):
        return _unique(list(value))
    raise ValueError("must be false or a unique list of new, indeterminate")


def _duration_or_zero(value: Any) -> Any:
    if type(value) is int and value == 0:
        return value
    if isinstance(value, str) and _DURATION.fullmatch(value):
        return _within_cap(value)
    raise ValueError("must be 0 or a duration such as 30m, 24h, 7d")


def _hook_timeout(value: Any) -> Any:
    if type(value) is int and 1 <= value <= 600:
        return value
    if isinstance(value, str) and _DURATION.fullmatch(value):
        return _within_cap(value)
    raise ValueError("must be 1 to 600 seconds or a duration such as 30s")


PRE_CLAIM_TIMEOUT_DEFAULT = 5
PRE_CLAIM_TIMEOUT_MAX_S = 60


def _pre_claim_timeout(value: Any) -> Any:
    """1 to 60 seconds, or a duration of at most 60 seconds (a gate on every new claim)."""
    message = "must be 1 to 60 seconds or a duration of at most 60s such as 5s or 500ms"
    if type(value) is int and 1 <= value <= PRE_CLAIM_TIMEOUT_MAX_S:
        return value
    if isinstance(value, str) and _DURATION.fullmatch(value):
        seconds = grammars.parse_duration(value).total_seconds()
        if 0 < seconds <= PRE_CLAIM_TIMEOUT_MAX_S:
            return value
    raise ValueError(message)


# --- sections ---------------------------------------------------------------------------


class Me(Model):
    name: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._@-]{1,64}$")] | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _not_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("must be a string (omit the key for the default)")
        return value


class Ticketctl(Model):
    config: Annotated[str, StringConstraints(min_length=1)] | None = None
    pass_env: Annotated[list[EnvName], AfterValidator(_unique)] = Field(default_factory=list)
    default_site: SiteName | None = None


class ClaudeSession(Model):
    pass_env: Annotated[list[EnvName], AfterValidator(_unique)] = Field(default_factory=list)


class Claim(Model):
    ttl: Duration = "72h"
    max_ttl: Duration = "30d"
    max_failures: Annotated[int, Field(ge=1, le=INT_MAX)] = 3
    dead_grace: Duration = "7d"
    scan_limit: Annotated[int, Field(ge=1, le=100)] = 20


class Refresh(Model):
    stale_after: Duration = "30m"
    full_every: Duration = "24h"
    overlap: Duration = "5m"
    max_pages: Annotated[int, Field(ge=1, le=1000)] = 20


class Rerank(Model):
    enabled: bool = False
    command: Annotated[list[Annotated[str, Field(min_length=1)]], Field(min_length=1)] | None = None
    skill: Annotated[str, StringConstraints(min_length=1, max_length=256)] = (
        "ticket-queue:rank-tickets"
    )
    # Absent means the bundled marker when skill and plugin_dir are the defaults, else none; the
    # loader tells absent from null with ``model_fields_set`` (``plugin_check.effective_marker``).
    marker: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]{1,128}$")] | None = None
    model: Annotated[str, StringConstraints(min_length=1, max_length=128)] = "haiku"
    top_n: Annotated[int, Field(ge=1, le=30)] = 20
    description_chars: Annotated[int, Field(ge=0, le=1000)] = 1000
    ttl: Duration = "24h"
    min_interval: Duration = "1h"
    daily_limit: Annotated[int, Field(ge=1, le=INT_MAX)] = 8
    # USD of recorded cost per local day that automatic runs may add up to (D-39); null: no cap
    max_cost: Annotated[float, Field(ge=1e-6, le=10000, allow_inf_nan=False)] | None = None
    auto: bool = False
    permission_profile: Annotated[str, StringConstraints(min_length=1)] | None = None
    plugin_dir: Annotated[str, StringConstraints(min_length=1)] | None = None
    sandbox: Literal["required", "preferred"] = "preferred"
    setting_sources: Annotated[
        list[Literal["user", "project", "local"]], AfterValidator(_unique)
    ] = Field(default_factory=list)
    env_allowlist: Annotated[list[EnvName], AfterValidator(_unique)] = Field(
        default_factory=lambda: ["PATH"]
    )
    max_turns: Annotated[int, Field(ge=1, le=INT_MAX)] = 12
    timeout: Duration = "150s"


class Hidden(Model):
    projects: Annotated[
        list[Annotated[str, StringConstraints(min_length=1, max_length=256)]], Field(max_length=100)
    ] = Field(default_factory=list)
    labels: Annotated[
        list[Annotated[str, StringConstraints(min_length=1, max_length=256)]], Field(max_length=100)
    ] = Field(default_factory=list)


class Browse(Model):
    refresh_interval: Annotated[Any, PlainValidator(_duration_or_zero)] = "120s"
    detail_collapsed: Annotated[
        list[Literal["facts", "description", "score", "links", "comments", "history"]],
        AfterValidator(_unique),
    ] = Field(default_factory=list)
    query: Annotated[str, StringConstraints(max_length=1000)] | None = None


class Cron(Model):
    env_file: Annotated[str, StringConstraints(pattern=r"^/")] | None = None


class HookEntry(Model):
    cmd: Annotated[str, StringConstraints(min_length=1, max_length=4096)]
    timeout: Annotated[Any, PlainValidator(_hook_timeout)] = 30
    # A field named ``async`` is a syntax error in Python.
    async_: bool = Field(default=False, alias="async")


class PreClaimEntry(Model):
    """A ``pre-claim`` entry: synchronous by nature, so no ``async``; a short default timeout."""

    cmd: Annotated[str, StringConstraints(min_length=1, max_length=4096)]
    timeout: Annotated[Any, PlainValidator(_pre_claim_timeout)] = PRE_CLAIM_TIMEOUT_DEFAULT


def _hooks() -> list[HookEntry]:
    return []


def _pre_claim_entries() -> list[PreClaimEntry]:
    return []


class Hooks(Model):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=False)

    post_claim: list[HookEntry] = Field(default_factory=_hooks, alias="post-claim")
    post_release: list[HookEntry] = Field(default_factory=_hooks, alias="post-release")
    post_auto_skip: list[HookEntry] = Field(default_factory=_hooks, alias="post-auto-skip")
    post_refresh: list[HookEntry] = Field(default_factory=_hooks, alias="post-refresh")
    post_rerank: list[HookEntry] = Field(default_factory=_hooks, alias="post-rerank")
    pre_claim: list[PreClaimEntry] = Field(default_factory=_pre_claim_entries, alias="pre-claim")
    refresh_repeat: Duration = "6h"


class Log(Model):
    max_bytes: Annotated[str, StringConstraints(pattern=r"^[0-9]{1,9}(B|KiB|MiB|GiB)$")] = "10MiB"
    keep: Annotated[int, Field(ge=0, le=INT_MAX)] = 3


class Retention(Model):
    tickets: Duration = "30d"
    events: Duration = "14d"


# --- boards -----------------------------------------------------------------------------


class BoardSource(Model):
    query: Annotated[str, StringConstraints(min_length=1, max_length=128)] | None = None
    projects: Annotated[list[ProjectKey], Field(min_length=1), AfterValidator(_unique)] | None = (
        None
    )
    types: (
        Annotated[
            list[Annotated[str, Field(max_length=256)]],
            Field(min_length=1),
            AfterValidator(_unique),
        ]
        | None
    ) = None
    labels: (
        Annotated[
            list[Annotated[str, Field(max_length=256)]],
            Field(min_length=1),
            AfterValidator(_unique),
        ]
        | None
    ) = None
    assignee: (
        Annotated[list[Literal["none", "me"]], Field(min_length=1), AfterValidator(_unique)] | None
    ) = None
    sprint: (
        Annotated[list[Literal["open", "future"]], Field(min_length=1), AfterValidator(_unique)]
        | None
    ) = None

    @model_validator(mode="after")
    def _one_form(self) -> BoardSource:
        given = [name for name in type(self).model_fields if getattr(self, name) is not None]
        if not given:
            raise ValueError(
                "needs query or at least one of projects, types, labels, assignee, sprint"
            )
        if "query" in given and len(given) > 1:
            raise ValueError(
                "query cannot be combined with projects, types, labels, assignee, sprint"
            )
        return self


class Rules(Model):
    status_category: Annotated[Any, PlainValidator(_status_category)] = Field(
        default_factory=lambda: ["new"]
    )
    pointed: bool = True
    sprint: Annotated[Any, _enum_or_false("open", "open_or_future", "any")] = "open"
    unblocked: bool = True
    assignee: Annotated[Any, _enum_or_false("me_or_none", "me", "none", "any")] = "me_or_none"


class Weights(Model):
    priority: Weight = 40
    sprint: Weight = 25
    epic: Weight = 20
    due: Weight = 20
    assignee: Weight = 10
    age: Weight = 5
    labels: Weight = 0
    size: Weight = 0


class SprintSignal(Model):
    active: Unit = 1
    future: Unit = 0.3


class Signals(Model):
    priority_map: Annotated[dict[str, Unit], Field(validate_default=True)] = Field(
        default_factory=dict
    )
    priority_levels: Annotated[int, Field(ge=2, le=100)] = 5
    sprint: SprintSignal = Field(default_factory=SprintSignal)
    label_bonus: dict[str, Unit] = Field(default_factory=dict)

    @field_validator("priority_map", mode="after")
    @classmethod
    def _overlay_defaults(cls, given: dict[str, float]) -> dict[str, float]:
        if len(given) > 64:
            raise ValueError("at most 64 entries")
        merged = dict(DEFAULT_PRIORITY_MAP)
        by_fold = {name.casefold(): name for name in merged}
        seen: set[str] = set()
        for name, value in given.items():
            fold = name.casefold()
            if fold in seen:
                raise ValueError("two entries differ only in letter case")
            seen.add(fold)
            merged[by_fold.get(fold, name)] = value
        return merged

    @field_validator("label_bonus", mode="after")
    @classmethod
    def _cap_label_bonus(cls, value: dict[str, float]) -> dict[str, float]:
        if len(value) > 256:
            raise ValueError("at most 256 entries")
        return value


class BoardRerank(Model):
    enabled: bool | None = None
    top_n: Annotated[int, Field(ge=1, le=30)] | None = None


class Board(Model):
    enabled: bool = True
    site: SiteName | None = None
    source: BoardSource
    goals: Annotated[str, StringConstraints(max_length=2000)] = ""
    goals_file: Annotated[str, StringConstraints(min_length=1)] | None = None
    prioritized_epics: Annotated[list[KeyInput], AfterValidator(_upper_unique)] = Field(
        default_factory=list
    )
    parent_allow: Annotated[list[KeyInput], AfterValidator(_upper_unique)] = Field(
        default_factory=list
    )
    parent_deny: Annotated[list[KeyInput], AfterValidator(_upper_unique)] = Field(
        default_factory=list
    )
    rules: Rules = Field(default_factory=Rules)
    weights: Weights = Field(default_factory=Weights)
    signals: Signals = Field(default_factory=Signals)
    rerank: BoardRerank = Field(default_factory=BoardRerank)

    @model_validator(mode="after")
    def _goals_xor_file(self) -> Board:
        if "goals" in self.model_fields_set and "goals_file" in self.model_fields_set:
            raise ValueError("goals and goals_file cannot both be set")
        return self


class ConfigModel(Model):
    me: Me = Field(default_factory=Me)
    ticketctl: Ticketctl = Field(default_factory=Ticketctl)
    claude_session: ClaudeSession = Field(default_factory=ClaudeSession)
    boards: dict[BoardName, Board] = Field(default_factory=dict)
    claim: Claim = Field(default_factory=Claim)
    refresh: Refresh = Field(default_factory=Refresh)
    rerank: Rerank = Field(default_factory=Rerank)
    hidden: Hidden = Field(default_factory=Hidden)
    browse: Browse = Field(default_factory=Browse)
    cron: Cron = Field(default_factory=Cron)
    hooks: Hooks = Field(default_factory=Hooks)
    log: Log = Field(default_factory=Log)
    retention: Retention = Field(default_factory=Retention)
    # Saved views are read leniently by ``views.build`` (a bad entry is skipped with a note, never
    # an error), so the model only lets the key through.
    views: Any = None
