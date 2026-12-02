"""Structural checks of a re-rank plugin directory (interface.md, Slot contract; ``validate``).

The bundled plugin and a custom ``rerank.plugin_dir`` follow one contract: the four sandbox
placeholders (``.claude/`` holding only ``.gitkeep``, ``.mcp.json`` equal to ``{}``, empty
``CLAUDE.md`` and ``CLAUDE.local.md``), no ``hooks``, ``agents`` or ``commands`` entry, a
``plugin.json`` without ``hooks``, ``mcpServers`` or ``commands``, and
``skills/<skill name>/SKILL.md``. A custom directory must also be owned by the user or root with
nothing writable by group or others.
Nothing is followed through a link. Each check returns a list of problems (empty means good).

The hash walker's limits (500 files and 4 MiB in total) are checked here too; the launch checks
them again.

The launch-time half lives here as well (issue #37): ``check_launch_dir`` applies the ownership
rule and a not-world-writable rule to the bundled directory too, ``plugin_dir_hash`` is the hash
walker (it enforces the limits on the bytes it reads), ``read_marker`` and ``effective_marker``
give the marker. Each raises ``LaunchFailed``, which the re-rank runner reports as
``launch_failed`` (the bundled runner, ``rerank.bundled``, maps it).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path

from . import gateway, inputfile, render
from .config_model import Rerank
from .exitcodes import TqError

# The bundled CLAUDE.md files hold this one sentence rather than nothing; it is accepted too.
DEFAULT_SKILL = "ticket-queue:rank-tickets"
MARKER_CAP = 256  # bytes of the marker reference file
MARKER_GRAMMAR = re.compile(r"[A-Za-z0-9._-]{1,128}")  # the grammar of ``rerank.marker``
PLACEHOLDER_TEXT = "Placeholder so a read-only plugin directory works in claude-session's sandbox."
SKILL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_ENTRIES = 5000  # a hostile directory cannot make the walk run without bound
MAX_FILES = 500  # the hash walker's limits (interface.md, Slot contract)
MAX_BYTES = 4 * 1024 * 1024
SMALL_CAP = 64 * 1024
MANIFEST_REL = ".claude-plugin/plugin.json"  # relative to the plugin directory
FORBIDDEN_MANIFEST_KEYS = ("hooks", "mcpServers", "commands")
FORBIDDEN_DIRS = ("hooks", "agents", "commands")


def bundled_plugin_dir() -> Path:
    """The packaged plugin directory, else the ``plugin/`` of a source checkout."""
    packaged = Path(__file__).resolve().parent / "plugin"
    if packaged.is_dir():
        return packaged
    return Path(__file__).resolve().parents[2] / "plugin"


def skill_name(skill: str) -> str:
    """The part of ``rerank.skill`` after the plugin prefix (``plugin:skill``)."""
    return skill.partition(":")[2] if ":" in skill else skill


def _shown(path: Path | str) -> str:
    return render.sanitize_line(str(path), max_chars=200)


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except (OSError, ValueError):  # ValueError: an embedded NUL
        return None


def _read(path: Path) -> str | None:
    try:
        return inputfile.read_text_file(path, cap=SMALL_CAP, what="plugin file")
    except TqError:
        return None


def _walk(root: Path, *, custom: bool, world_only: bool = False) -> list[str]:
    """Links, special files, ownership, mode and the walker's limits over the tree, bounded."""
    problems: list[str] = []
    euid = os.geteuid()
    todo = [root]
    seen = 1
    files = 0
    total = 0
    while todo:
        entry = todo.pop()
        rel = _shown(entry.relative_to(root)) if entry != root else "the plugin directory"
        st = _lstat(entry)
        if st is None:
            problems.append(f"{rel} cannot be read")
        elif stat.S_ISLNK(st.st_mode):
            problems.append(f"{rel} is a symbolic link (refused)")
        elif not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
            problems.append(f"{rel} is not a regular file or directory")
        else:
            if custom and st.st_uid not in (euid, 0):
                problems.append(f"{rel} is owned by another user")
            if custom and world_only and st.st_mode & 0o002:
                problems.append(f"{rel} is writable by others")
            elif custom and not world_only and st.st_mode & 0o022:
                problems.append(f"{rel} is writable by group or others")
            if stat.S_ISREG(st.st_mode):
                files += 1
                total += st.st_size
            else:
                names: list[str] = []
                try:
                    with os.scandir(entry) as it:
                        for found in it:
                            seen += 1
                            if seen > MAX_ENTRIES:
                                break
                            names.append(found.name)
                except OSError:
                    problems.append(f"{rel} cannot be listed")
                if seen > MAX_ENTRIES:
                    problems.append(f"the plugin directory holds more than {MAX_ENTRIES} entries")
                    break
                todo.extend(entry / name for name in sorted(names, reverse=True))
    if files > MAX_FILES:
        problems.append(f"the plugin directory holds more than {MAX_FILES} files")
    if total > MAX_BYTES:
        problems.append(f"the plugin directory holds more than {MAX_BYTES // (1024 * 1024)} MiB")
    return problems


def _check_dot_claude(root: Path) -> list[str]:
    path = root / ".claude"
    st = _lstat(path)
    if st is None:
        return [".claude/ is missing"]
    if not stat.S_ISDIR(st.st_mode):
        return [".claude must be a directory"]
    try:
        names = sorted(p.name for p in path.iterdir())
    except OSError:
        return [".claude/ cannot be listed"]
    extra = [n for n in names if n != ".gitkeep"]
    if extra:
        return [f".claude/ must hold nothing but .gitkeep (found {_shown(extra[0])})"]
    keep = _lstat(path / ".gitkeep")
    if keep is None:
        return [".claude/.gitkeep is missing"]
    if not stat.S_ISREG(keep.st_mode) or keep.st_size != 0:
        return [".claude/.gitkeep must be an empty regular file"]
    return []


def _check_mcp(root: Path) -> list[str]:
    text = _read(root / ".mcp.json")
    if text is None:
        return [".mcp.json is missing or not a plain file"]
    doc = gateway.parse_json_object(text)
    return [] if doc == {} else [".mcp.json must be an empty object ({})"]


def _check_instructions(root: Path, name: str) -> list[str]:
    text = _read(root / name)
    if text is None:
        return [f"{name} is missing or not a plain file"]
    if text not in ("", PLACEHOLDER_TEXT, PLACEHOLDER_TEXT + "\n"):
        return [f"{name} must be empty (or the bundled placeholder sentence)"]
    return []


def _check_manifest(root: Path) -> list[str]:
    text = _read(root / ".claude-plugin" / "plugin.json")
    if text is None:
        return [".claude-plugin/plugin.json is missing or not a plain file"]
    doc = gateway.parse_json_object(text)
    if doc is None:
        return [".claude-plugin/plugin.json must be a JSON object"]
    return [
        f"plugin.json must not have a {key} key" for key in FORBIDDEN_MANIFEST_KEYS if key in doc
    ]


def _check_skill(root: Path, skill: str) -> list[str]:
    name = skill_name(skill)
    if not SKILL_NAME.fullmatch(name) or ".." in name:
        return ["the skill name of rerank.skill is not a plain name (letters, digits, . _ -)"]
    for part in (root / "skills", root / "skills" / name):
        st = _lstat(part)
        if st is None or not stat.S_ISDIR(st.st_mode):
            return [f"skills/{name}/SKILL.md is missing"]
    st = _lstat(root / "skills" / name / "SKILL.md")
    if st is None or not stat.S_ISREG(st.st_mode):
        return [f"skills/{name}/SKILL.md is missing or not a plain file"]
    return []


def check_plugin_dir(
    path: Path, skill: str, *, custom: bool, world_only: bool = False
) -> list[str]:
    """The problems of the plugin directory ``path`` for the skill ``skill``; none is a pass.

    ``custom`` adds the owner and mode rule (group or others may not write); with ``world_only``
    the mode rule is relaxed to "not world-writable" (the bundled directory: an installed wheel
    follows the installer's umask, so group-writable is normal there).
    """
    st = _lstat(path)
    if st is None:
        return [f"the plugin directory {_shown(path)} does not exist"]
    if stat.S_ISLNK(st.st_mode):
        # A link to the directory is refused like every link: the hash walker follows none.
        return [f"the plugin directory {_shown(path)} is a symbolic link (refused)"]
    if not stat.S_ISDIR(st.st_mode):
        return [f"the plugin directory {_shown(path)} is not a directory"]
    problems = _walk(path, custom=custom, world_only=world_only)
    for name in FORBIDDEN_DIRS:
        if _lstat(path / name) is not None:
            problems.append(f"the plugin must have no {name} entry")
    problems += _check_dot_claude(path)
    problems += _check_mcp(path)
    problems += _check_instructions(path, "CLAUDE.md")
    problems += _check_instructions(path, "CLAUDE.local.md")
    problems += _check_manifest(path)
    problems += _check_skill(path, skill)
    return problems


# --- launch time ---------------------------------------------------------------------------


class LaunchFailed(Exception):
    """A plugin, marker or walker problem found at launch; the run ends ``launch_failed``."""


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = (
    os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_NOCTTY", 0)
)


def read_marker(plugin_dir: Path, skill: str) -> str:
    """The marker in ``skills/<name>/references/marker.md``, read without following any link.

    A regular file of at most 256 bytes, strict UTF-8, one trailing newline stripped, and what is
    left must fit the ``rerank.marker`` grammar (so an empty file fails). Errors never echo content.
    """
    name = skill_name(skill)
    if not SKILL_NAME.fullmatch(name) or ".." in name:
        raise LaunchFailed("the skill name of rerank.skill is not a plain name")
    where = f"skills/{name}/references/marker.md"
    fds: list[int] = []
    try:
        try:
            fd = os.open(plugin_dir, _DIR_FLAGS)
            fds.append(fd)
            for part in ("skills", name, "references"):
                fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
                fds.append(fd)
            fd = os.open("marker.md", _FILE_FLAGS, dir_fd=fd)
            fds.append(fd)
        except (OSError, ValueError):
            raise LaunchFailed(f"{where} is missing or is not reached without links") from None
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LaunchFailed(f"{where} is not a regular file")
        try:
            data = os.read(fd, MARKER_CAP + 1)
        except OSError:
            raise LaunchFailed(f"{where} cannot be read") from None
    finally:
        for opened in fds:
            os.close(opened)
    if len(data) > MARKER_CAP:
        raise LaunchFailed(f"{where} is larger than {MARKER_CAP} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise LaunchFailed(f"{where} is not UTF-8") from None
    if text.endswith("\n"):
        text = text[:-1]
    if not MARKER_GRAMMAR.fullmatch(text):
        raise LaunchFailed(
            f"{where} does not hold one marker of 1 to 128 characters (A-Za-z0-9._-)"
        )
    return text


def effective_marker(rerank: Rerank) -> str | None:
    """The marker the output must carry, or ``None`` when the check is the run id only.

    A ``marker`` given in the config (even ``null``) wins. Absent, it is the bundled reference
    value when ``skill`` and ``plugin_dir`` are the defaults, else none. The loader tells absent
    from null with ``model_fields_set``.
    """
    if "marker" in rerank.model_fields_set:
        return rerank.marker
    if rerank.skill == DEFAULT_SKILL and rerank.plugin_dir is None:
        return read_marker(bundled_plugin_dir(), rerank.skill)
    return None


def check_launch_dir(rerank: Rerank) -> Path:
    """The plugin directory of a run after the full structural, ownership and mode checks.

    Unlike ``validate``, the bundled directory is held to the owner rule and a relaxed mode rule
    (owned by the user or root, nothing world-writable; an installed wheel follows the installer's
    umask, so group-writable is normal). A custom directory must have nothing writable by group
    or others.
    """
    path = Path(rerank.plugin_dir) if rerank.plugin_dir is not None else bundled_plugin_dir()
    problems = check_plugin_dir(
        path, rerank.skill, custom=True, world_only=rerank.plugin_dir is None
    )
    if problems:
        extra = f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""
        raise LaunchFailed(problems[0] + extra)
    return path


def _frame(name: bytes) -> bytes:
    return len(name).to_bytes(8, "big") + name


def plugin_dir_hash(path: Path) -> str:
    """The sha256 over the sorted relative paths and bytes of the files under ``path``.

    Every entry is opened without following links and must be a regular file or directory; at
    most 500 files and 4 MiB of bytes in total are read, else ``LaunchFailed``. Names and contents
    are length-prefixed, so no two trees share a digest by shifting a boundary.
    """
    fds: list[int] = []
    files: list[tuple[bytes, bytes]] = []
    entries = 0
    total = 0
    try:
        try:
            root = os.open(path, _DIR_FLAGS)
        except (OSError, ValueError):
            raise LaunchFailed(
                f"the plugin directory {_shown(path)} is missing or a link or not a directory"
            ) from None
        fds.append(root)
        todo: list[tuple[int, str]] = [(root, "")]
        while todo:
            dir_fd, prefix = todo.pop()
            try:
                names = sorted(os.listdir(dir_fd))
            except OSError:
                raise LaunchFailed(
                    f"{_shown(prefix or 'the plugin directory')} cannot be listed"
                ) from None
            for name in names:
                entries += 1
                rel = prefix + name
                if entries > MAX_ENTRIES:
                    raise LaunchFailed(
                        f"the plugin directory holds more than {MAX_ENTRIES} entries"
                    )
                try:
                    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except OSError:
                    raise LaunchFailed(f"{_shown(rel)} cannot be read") from None
                if stat.S_ISLNK(st.st_mode):
                    raise LaunchFailed(f"{_shown(rel)} is a symbolic link (refused)")
                if stat.S_ISDIR(st.st_mode):
                    try:
                        child = os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
                    except OSError:
                        raise LaunchFailed(f"{_shown(rel)} cannot be opened") from None
                    fds.append(child)
                    todo.append((child, rel + "/"))
                elif stat.S_ISREG(st.st_mode):
                    if len(files) >= MAX_FILES:
                        raise LaunchFailed(
                            f"the plugin directory holds more than {MAX_FILES} files"
                        )
                    data = _read_walked(name, dir_fd, rel, MAX_BYTES - total)
                    total += len(data)
                    key = rel.encode("utf-8", "surrogateescape")
                    if rel == MANIFEST_REL:
                        canonical = _without_manifest_version(data)
                        if canonical is not None:
                            # A file name never holds NUL, so no raw file can share this key.
                            key += b"\0manifest-without-version"
                            data = canonical
                    files.append((key, data))
                else:
                    raise LaunchFailed(f"{_shown(rel)} is not a regular file or directory")
    finally:
        for opened in fds:
            os.close(opened)
    digest = hashlib.sha256()
    for rel_bytes, data in sorted(files):
        digest.update(_frame(rel_bytes))
        digest.update(_frame(data))
    return digest.hexdigest()


def _without_manifest_version(data: bytes) -> bytes | None:
    """The manifest's canonical JSON without its ``version`` field, or ``None`` to hash it raw.

    The release job bumps the bundled manifest's version on every release; hashing it would make
    every stored re-rank result miss once per release although no skill, profile or marker
    changed. Anything that is not a strictly parsed JSON object with a string ``version`` (the
    parser ``validate`` uses: no duplicate keys, ``NaN`` or over-deep nesting) is hashed raw.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    doc = gateway.parse_json_object(text)
    if doc is None or not isinstance(doc.get("version"), str):
        return None
    del doc["version"]
    try:
        return json.dumps(doc, sort_keys=True).encode("utf-8")
    except (ValueError, RecursionError):
        return None


def _read_walked(name: str, dir_fd: int, rel: str, budget: int) -> bytes:
    """One file's bytes from its own descriptor; more than ``budget`` bytes is a failure."""
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=dir_fd)
    except OSError:
        raise LaunchFailed(f"{_shown(rel)} cannot be opened without following links") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LaunchFailed(f"{_shown(rel)} is not a regular file")
        chunks: list[bytes] = []
        read = 0
        while True:
            try:
                chunk = os.read(fd, 64 * 1024)
            except OSError:
                raise LaunchFailed(f"{_shown(rel)} cannot be read") from None
            if not chunk:
                return b"".join(chunks)
            read += len(chunk)
            if read > budget:
                raise LaunchFailed(
                    f"the plugin directory holds more than {MAX_BYTES // (1024 * 1024)} MiB"
                )
            chunks.append(chunk)
    finally:
        os.close(fd)
