"""A fake browser opener for the TUI tests (issue #41): records its argv, environment and streams.

The script carries the fake sentinel, so ``procguard`` lets it run; it is the only "opener" a test
ever starts. ``Recorded`` reads what the last run wrote (the script writes the files last, by
rename, so a reader that sees them sees them whole).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

SCRIPT = """#!/bin/sh
# TICKET_QUEUE_FAKE_BINARY
d={dir}
in0=$(readlink /proc/$$/fd/0)
out1=$(readlink /proc/$$/fd/1)
err2=$(readlink /proc/$$/fd/2)
printf '%s\\0' "$@" > "$d/argv.tmp"
env -0 > "$d/env.tmp"
echo "$in0" > "$d/stdin.tmp"
echo "$out1" > "$d/stdout.tmp"
echo "$err2" > "$d/stderr.tmp"
pwd > "$d/cwd.tmp"
for n in stdin stdout stderr cwd env; do mv "$d/$n.tmp" "$d/$n"; done
mv "$d/argv.tmp" "$d/argv"
exit {code}
"""


@dataclass(frozen=True)
class Recorded:
    argv: list[str]
    env: dict[str, str]
    stdin: str
    stdout: str
    stderr: str
    cwd: str


class FakeOpener:
    def __init__(self, directory: Path, name: str = "xdg-open", *, code: int = 0) -> None:
        self.dir = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.script = directory / name
        self.script.write_text(SCRIPT.format(dir=str(directory), code=code), encoding="utf-8")
        self.script.chmod(0o755)

    def ran(self) -> bool:
        return (self.dir / "argv").exists()

    def recorded(self) -> Recorded:
        raw = (self.dir / "argv").read_bytes().split(b"\0")[:-1]
        env: dict[str, str] = {}
        for item in (self.dir / "env").read_bytes().split(b"\0"):
            if item:
                name, _, value = item.decode("utf-8", "surrogateescape").partition("=")
                env[name] = value
        text = lambda n: (self.dir / n).read_text(encoding="utf-8").strip()  # noqa: E731
        return Recorded(
            [a.decode("utf-8", "surrogateescape") for a in raw],
            env,
            text("stdin"),
            text("stdout"),
            text("stderr"),
            text("cwd"),
        )

    @staticmethod
    def put_first_on_path(directory: Path, current: str) -> str:
        return f"{directory}{os.pathsep}{current}"
