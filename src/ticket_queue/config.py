"""Load, merge, override and validate the configuration (interface.md, Config).

Layers, lowest first: built-in defaults, ``config.yaml``, the ``config.d/*.yaml`` drop-ins in
lexical order, ``TICKET_QUEUE_*`` environment variables (scalars only). A board's own keys and a
command flag sit above those (``Config.resolve``). Every refusal is exit 2 ``invalid_argument``
with reason ``invalid_config`` (or ``unsafe_path`` for a file or directory that fails the owner,
mode, link or file-type checks) and names the offending key or file, never its content.
"""

from __future__ import annotations

import errno
import os
import re
import stat
import types
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Union, get_args, get_origin

from pydantic import BaseModel, PrivateAttr, ValidationError

from . import identity, inputfile
from . import views as views_mod
from .config_model import ConfigModel
from .exitcodes import TqError
from .yamlsafe import YamlRefused, load_yaml

CONFIG_FILE_MAX = 256 * 1024  # bytes, per file (interface.md, Trust boundary)
DROPIN_MAX = 256  # a hostile directory cannot make the loader read without bound
ERRORS_MAX = 20
ENV_PREFIX = "TICKET_QUEUE_"
# Set by ticket-queue itself for hook children; never config keys.
ENV_RESERVED = frozenset({"TICKET_QUEUE_HOOK", "TICKET_QUEUE_ID", "TICKET_QUEUE_OBJECT_TYPE"})
_ENV_SUFFIX = re.compile(r"[A-Z0-9_]+")  # ASCII only: no Unicode name may alias a key

# Keys where a board's own value sits above the environment and the global config, as a path in
# the board (``Board`` field names). ``rerank.enabled`` is not here: it is a gate (rerank_enabled).
BOARD_OVERRIDES: dict[str, tuple[str, ...]] = {
    "rerank.top_n": ("rerank", "top_n"),
    "ticketctl.default_site": ("site",),
}


def _invalid(message: str, **details: Any) -> TqError:
    return TqError("invalid_argument", message, reason="invalid_config", details=details)


def _unsafe(message: str) -> TqError:
    return TqError("invalid_argument", message, reason="unsafe_path")


class Config(ConfigModel):
    """The validated configuration plus where it came from."""

    _config_dir: Path | None = PrivateAttr(default=None)
    _env_keys: dict[str, str] = PrivateAttr(default_factory=dict)
    _config_file: Path | None = PrivateAttr(default=None)
    _view_set: views_mod.ViewSet = PrivateAttr(default_factory=views_mod.ViewSet)

    @property
    def config_dir(self) -> Path | None:
        """The directory of the resolved config file (``goals_file`` is relative to it)."""
        return self._config_dir

    @property
    def dropin_dir(self) -> Path | None:
        return None if self._config_dir is None else self._config_dir / "config.d"

    @property
    def config_file(self) -> Path | None:
        """The main config file that was asked for (it may not exist)."""
        return self._config_file

    @property
    def saved_views(self) -> views_mod.ViewSet:
        """The valid saved views and the notes about skipped ones (never an error)."""
        return self._view_set

    @property
    def me_name(self) -> str:
        """``me.name``, else the OS username normalized to the actor-name grammar."""
        return self.me.name or identity.os_me_name()

    @property
    def env_keys(self) -> dict[str, str]:
        """Config key (dotted) to the environment variable that set it."""
        return dict(self._env_keys)

    def rerank_enabled(self, board: str) -> bool:
        """The global switch is a gate for every board; a board can only turn itself off."""
        return self.rerank.enabled and self.boards[board].rerank.enabled is not False

    def resolve(self, key: str, *, flag: Any = None, board: str | None = None) -> Any:
        """One setting by precedence: flag, board, environment, global config, built-in default.

        The environment, drop-ins and defaults are already folded into the global value. A flag or
        board value of ``None`` means "not given". Only keys in ``BOARD_OVERRIDES`` have a board
        layer.
        """
        if flag is not None:
            return flag
        if board is not None and key in BOARD_OVERRIDES:
            value: Any = self.boards[board]
            for part in BOARD_OVERRIDES[key]:
                value = getattr(value, part)
            if value is not None:
                return value
        value = self
        for part in key.split("."):
            value = getattr(value, part)
        return value


# --- files ------------------------------------------------------------------------------


def _euid() -> int:
    return os.geteuid()


def _check_owner_and_mode(st: os.stat_result, what: str) -> None:
    if st.st_uid != _euid():
        raise _unsafe(f"{what} is owned by another user")
    if st.st_mode & 0o022:
        raise _unsafe(
            f"{what} is writable by group or others (mode {stat.S_IMODE(st.st_mode):04o})"
        )


def _read_text(path: str, what: str, *, dir_fd: int | None = None) -> str:
    """Open ``path`` as interface.md's file-reader rules say and return its strict UTF-8 text.

    Raises ``FileNotFoundError`` for a missing file (the caller decides whether that matters).
    """
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(path, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise _unsafe(f"{what} is a symbolic link (refused)") from None
        if exc.errno == errno.ENXIO:  # a socket (or a FIFO without a writer) cannot be opened
            raise _unsafe(f"{what} is not a regular file") from None
        raise _invalid(f"cannot open {what}: {os.strerror(exc.errno or 0)}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _unsafe(f"{what} is not a regular file")
        resolved = inputfile.fd_path(fd)
        if resolved is None:
            raise _unsafe(f"{what} cannot be checked (its location is unknown)")
        if inputfile.is_refused_location(resolved):
            raise _unsafe(f"{what} is under /proc, /sys or /dev")
        _check_owner_and_mode(st, what)
        os.set_blocking(fd, True)
        chunks: list[bytes] = []
        total = 0
        while total <= CONFIG_FILE_MAX:
            chunk = os.read(fd, CONFIG_FILE_MAX + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    finally:
        os.close(fd)
    if total > CONFIG_FILE_MAX:
        raise _invalid(f"{what} is larger than {CONFIG_FILE_MAX // 1024} KiB")
    try:
        return b"".join(chunks).decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _invalid(f"{what} is not valid UTF-8") from None


def _parse(text: str, what: str) -> dict[str, Any]:
    try:
        doc = load_yaml(text)
    except YamlRefused as exc:
        raise _invalid(f"{what}: {exc}") from None
    if doc is None:
        return {}
    if not isinstance(doc, dict):
        raise _invalid(f"{what}: the top level must be a mapping")
    return doc


def _dropins(directory: Path) -> list[tuple[str, dict[str, Any]]]:
    """Parsed ``*.yaml`` drop-ins of ``directory`` in lexical order; none when it is absent."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    what_dir = f"config directory {directory}"
    try:
        dfd = os.open(directory, flags)
    except FileNotFoundError:
        return []
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise _unsafe(f"{what_dir} is a symbolic link (refused)") from None
        if exc.errno == errno.ENOTDIR:
            # O_DIRECTORY|O_NOFOLLOW reports a symlink as ENOTDIR on Linux; tell the two apart.
            try:
                is_link = stat.S_ISLNK(os.lstat(directory).st_mode)
            except OSError:
                is_link = False
            if is_link:
                raise _unsafe(f"{what_dir} is a symbolic link (refused)") from None
            raise _unsafe(f"{what_dir} is not a directory") from None
        raise _invalid(f"cannot open {what_dir}: {os.strerror(exc.errno or 0)}") from None
    try:
        _check_owner_and_mode(os.fstat(dfd), what_dir)
        names = sorted(n for n in os.listdir(dfd) if n.endswith(".yaml") and not n.startswith("."))
        if len(names) > DROPIN_MAX:
            raise _invalid(f"{what_dir} holds more than {DROPIN_MAX} drop-ins")
        out: list[tuple[str, dict[str, Any]]] = []
        for name in names:
            what = f"drop-in {directory / name}"
            try:
                text = _read_text(name, what, dir_fd=dfd)
            except FileNotFoundError:
                raise _invalid(f"{what} disappeared while loading") from None
            out.append((what, _parse(text, what)))
        return out
    finally:
        os.close(dfd)


# --- merge and environment --------------------------------------------------------------


def merge_documents(base: dict[str, Any], over: dict[str, Any]) -> None:
    """Merge ``over`` into ``base``: maps merge, hook lists append, every other value replaces."""
    _merge(base, over, ())


def _merge(base: dict[str, Any], over: dict[str, Any], path: tuple[str, ...]) -> None:
    for key, value in over.items():
        current = base.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            _merge(current, value, (*path, key))
        elif path == ("hooks",) and isinstance(current, list) and isinstance(value, list):
            base[key] = [*current, *value]
        else:
            base[key] = value


# Keys a later layer may reset to "not set" with an explicit null, so a drop-in can switch a board
# between goals and goals_file or between a named query and a field source. Null stays refused
# everywhere else.
NULL_RESET_KEYS = ("goals", "goals_file", "source.query", "source.projects")


def reset_nulls(doc: dict[str, Any]) -> None:
    """Drop a null at ``boards.<id>.{goals,goals_file,source.query,source.projects}`` in place."""
    boards = doc.get("boards")
    if not isinstance(boards, dict):
        return
    for board in boards.values():
        if not isinstance(board, dict):
            continue
        for key in NULL_RESET_KEYS:
            *parents, leaf = key.split(".")
            node: Any = board
            for part in parents:
                node = node.get(part) if isinstance(node, dict) else None
            if isinstance(node, dict) and leaf in node and node[leaf] is None:
                del node[leaf]


def _is_structured(annotation: Any) -> bool:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return True
    origin = get_origin(annotation)
    if origin in (list, dict, set, tuple):
        return True
    if origin in (Union, types.UnionType) or origin is not None:
        return any(_is_structured(arg) for arg in get_args(annotation))
    return False


def _env_target(variable: str) -> tuple[str, ...]:
    """The config path a variable names; refuses unknown names and structured keys."""
    suffix = variable[len(ENV_PREFIX) :]
    if not _ENV_SUFFIX.fullmatch(suffix):
        raise _invalid(f"environment variable {variable} does not name a config key")
    parts = tuple(suffix.lower().split("__"))
    if parts[0] == "views":
        raise _invalid(f"environment variable {variable}: structured config (saved views)")
    model: type[BaseModel] = ConfigModel
    for index, part in enumerate(parts):
        field = model.model_fields.get(part)
        if field is None:
            raise _invalid(f"environment variable {variable} does not name a config key")
        last = index == len(parts) - 1
        annotation = field.annotation
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            if last:
                raise _invalid(f"environment variable {variable}: {part} is structured config")
            model = annotation
        elif not last:
            raise _invalid(f"environment variable {variable} does not name a config key")
        elif _is_structured(annotation):
            raise _invalid(
                f"environment variable {variable}: structured config (lists, maps, boards, hooks) "
                "cannot come from the environment"
            )
    return parts


def _env_value(variable: str, raw: str) -> Any:
    if raw == "":
        raise _invalid(f"environment variable {variable} is empty (unset it instead)")
    try:
        value = load_yaml(raw)
    except YamlRefused as exc:
        raise _invalid(f"environment variable {variable}: {exc}") from None
    if isinstance(value, (dict, list)):
        raise _invalid(f"environment variable {variable} must be a single scalar value")
    return value


def apply_environment(doc: dict[str, Any], env: Mapping[str, str]) -> dict[str, str]:
    """Overlay ``TICKET_QUEUE_*`` scalars onto ``doc``; returns dotted key to variable name."""
    applied: dict[str, str] = {}
    for variable in sorted(env):
        if not variable.startswith(ENV_PREFIX) or variable in ENV_RESERVED:
            continue
        parts = _env_target(variable)
        value = _env_value(variable, env[variable])
        node = doc
        for part in parts[:-1]:
            child = node.setdefault(part, {})
            if not isinstance(child, dict):
                break  # the file's own value for the parent is invalid; validation names it
            node = child
        else:
            node[parts[-1]] = value
            applied[".".join(parts)] = variable
    return applied


# --- validation -------------------------------------------------------------------------


def _format_key(loc: tuple[Any, ...]) -> str:
    out = ""
    for part in loc:
        if part == "[key]" or part == "[value]":
            continue
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
    return out or "(top level)"


def validate_config(raw: dict[str, Any], *, env_keys: Mapping[str, str] | None = None) -> Config:
    """Validate a merged document; ``invalid_config`` names the offending key."""
    if not isinstance(raw, dict):
        raise _invalid("the config top level must be a mapping")
    try:
        config = Config.model_validate(raw)
    except ValidationError as exc:
        errors = [
            {"key": _format_key(e["loc"]), "message": e["msg"]} for e in exc.errors()[:ERRORS_MAX]
        ]
        first = errors[0]
        origin = (env_keys or {}).get(first["key"])
        suffix = f" (set by environment variable {origin})" if origin else ""
        raise _invalid(
            f"invalid config: {first['key']}: {first['message']}{suffix}",
            key=first["key"],
            errors=errors,
        ) from None
    default_site = config.ticketctl.default_site
    for name, board in config.boards.items():
        if board.site is None:
            if default_site is None:
                raise _invalid(
                    f"invalid config: boards.{name}.site: the board has no site and "
                    "ticketctl.default_site is not set",
                    key=f"boards.{name}.site",
                    board=name,
                )
            board.site = default_site
    if env_keys:
        config._env_keys = dict(env_keys)
    return config


# --- entry point ------------------------------------------------------------------------


def default_config_path(env: Mapping[str, str]) -> Path:
    """``$XDG_CONFIG_HOME/ticket-queue/config.yaml`` (absolute), else under ``~/.config``."""
    xdg = env.get("XDG_CONFIG_HOME", "")
    if xdg and os.path.isabs(xdg):
        base = Path(xdg)
    else:
        home = env.get("HOME") or os.path.expanduser("~")
        base = Path(home) / ".config"
    return base / "ticket-queue" / "config.yaml"


def load_config(
    path: str | os.PathLike[str] | None = None, *, env: Mapping[str, str] | None = None
) -> Config:
    """Load ``path`` (default: the XDG path), its ``config.d`` drop-ins and the environment.

    A missing default file is fine (everything is defaulted); a missing explicit ``path`` is not.
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    explicit = path is not None
    main = Path(os.fspath(path)) if explicit else default_config_path(environ)  # type: ignore[arg-type]
    doc: dict[str, Any] = {}
    layers = read_layers(main, explicit=explicit)
    view_layers: list[tuple[str, Any]] = []
    for label, layer in layers:
        # ``views`` is read leniently (views.build): a bad view is skipped, never an error.
        if "views" in layer:
            view_layers.append((label, layer.pop("views")))
        merge_documents(doc, layer)
    reset_nulls(doc)
    env_keys = apply_environment(doc, environ)
    config = validate_config(doc, env_keys=env_keys)
    config._config_dir = main.parent
    config._config_file = main
    config._view_set = views_mod.build(view_layers)
    return config


def read_layers(main: Path, *, explicit: bool) -> list[tuple[str, dict[str, Any]]]:
    """``(label, document)`` of the main file (when it exists) and of every drop-in, in order."""
    out: list[tuple[str, dict[str, Any]]] = []
    try:
        text = _read_text(os.fspath(main), f"config file {main}")
        out.append((main.name, _parse(text, f"config file {main}")))
    except FileNotFoundError:
        if explicit:
            raise _invalid(f"config file {main} does not exist") from None
    for what, dropin in _dropins(main.parent / "config.d"):
        out.append((f"config.d/{what.rsplit('/', 1)[-1]}", dropin))
    return out


def reload_views(config: Config, *, strict: bool = False) -> views_mod.ViewSet:
    """Read the saved views again (after the TUI wrote its drop-in).

    On a failure the old set is returned, or ``TqError`` is raised with ``strict``.
    """
    main = config.config_file
    if main is None:
        return config.saved_views
    try:
        layers = read_layers(main, explicit=False)
    except TqError:
        if strict:
            raise
        return config.saved_views
    fresh = views_mod.build(
        [(label, layer["views"]) for label, layer in layers if "views" in layer]
    )
    config._view_set = fresh
    return fresh
