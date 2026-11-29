"""Structural checks of a re-rank plugin directory (interface.md, Slot contract; ``validate``).

The bundled plugin and a custom ``rerank.plugin_dir`` follow one contract: the four sandbox
placeholders (``.claude/`` holding only ``.gitkeep``, ``.mcp.json`` equal to ``{}``, empty
``CLAUDE.md`` and ``CLAUDE.local.md``), no ``hooks/`` or ``agents/`` directory, a ``plugin.json``
without ``hooks``, ``mcpServers`` or ``commands``, and ``skills/<skill name>/SKILL.md``. A custom
directory must also be owned by the user or root with nothing writable by group or others.
Nothing is followed through a link. Each check returns a list of problems (empty means good).

TODO(#37): the launch-time checks (the same ownership and mode rule for the bundled directory,
the hash walker's file and size limits, the marker reference file) belong to the re-rank launch.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from . import gateway, inputfile, render
from .exitcodes import TqError

# The bundled CLAUDE.md files hold this one sentence rather than nothing; it is accepted too.
PLACEHOLDER_TEXT = "Placeholder so a read-only plugin directory works in claude-session's sandbox."
SKILL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_ENTRIES = 5000  # a hostile directory cannot make the walk run without bound
SMALL_CAP = 64 * 1024
FORBIDDEN_MANIFEST_KEYS = ("hooks", "mcpServers", "commands")
FORBIDDEN_DIRS = ("hooks", "agents")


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
    except OSError:
        return None


def _read(path: Path) -> str | None:
    try:
        return inputfile.read_text_file(path, cap=SMALL_CAP, what="plugin file")
    except TqError:
        return None


def _walk(root: Path, *, custom: bool) -> list[str]:
    """Links, special files, ownership and mode over the whole tree, bounded."""
    problems: list[str] = []
    euid = os.geteuid()
    todo = [root]
    seen = 0
    while todo:
        entry = todo.pop()
        seen += 1
        if seen > MAX_ENTRIES:
            problems.append(f"the plugin directory holds more than {MAX_ENTRIES} entries")
            break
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
            if custom and st.st_mode & 0o022:
                problems.append(f"{rel} is writable by group or others")
            if stat.S_ISDIR(st.st_mode):
                try:
                    todo.extend(sorted(entry.iterdir(), reverse=True))
                except OSError:
                    problems.append(f"{rel} cannot be listed")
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
    return [f".claude/ must hold nothing but .gitkeep (found {_shown(extra[0])})"] if extra else []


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
    if text.strip() not in ("", PLACEHOLDER_TEXT):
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


def check_plugin_dir(path: Path, skill: str, *, custom: bool) -> list[str]:
    """The problems of the plugin directory ``path`` for the skill ``skill``; none is a pass."""
    st = _lstat(path)
    if st is None:
        return [f"the plugin directory {_shown(path)} does not exist"]
    if stat.S_ISLNK(st.st_mode):
        # A link to the directory is refused like every link: the hash walker follows none.
        return [f"the plugin directory {_shown(path)} is a symbolic link (refused)"]
    if not stat.S_ISDIR(st.st_mode):
        return [f"the plugin directory {_shown(path)} is not a directory"]
    problems = _walk(path, custom=custom)
    for name in FORBIDDEN_DIRS:
        if _lstat(path / name) is not None:
            problems.append(f"the plugin must not have a {name}/ directory")
    problems += _check_dot_claude(path)
    problems += _check_mcp(path)
    problems += _check_instructions(path, "CLAUDE.md")
    problems += _check_instructions(path, "CLAUDE.local.md")
    problems += _check_manifest(path)
    problems += _check_skill(path, skill)
    return problems
