"""A per-test copy of the fake ``crontab`` and the helpers to read and arrange its state.

The copy lives in a private directory (mode 0700) next to its state file, so a test never sees
another's crontab and never reaches the real program. ``tests/procguard.py`` lets it run because
the script carries the fake sentinel; the real ``crontab`` stays blocked.
"""

from __future__ import annotations

import json
import os
import shlex
import stat
import sys
from pathlib import Path
from typing import Any

SOURCE = Path(__file__).parent / "fakebin" / "crontab"


class FakeCrontab:
    def __init__(self, directory: Path) -> None:
        self.path = directory
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o755)
        lines = SOURCE.read_text(encoding="utf-8").split("\n")
        target = directory / "crontab"
        shebang = f"#!{sys.executable}"
        if len(shebang) <= 120:
            target.write_text("\n".join([shebang, *lines[1:]]), encoding="utf-8")
        else:
            script = directory / "crontab.py"
            script.write_text("\n".join(lines), encoding="utf-8")
            target.write_text(
                "#!/bin/sh\n# TICKET_QUEUE_FAKE_BINARY wrapper\n"
                f'exec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n',
                encoding="utf-8",
            )
        target.chmod(0o755)

    @property
    def state(self) -> Path:
        return self.path / "crontab-state"

    def set(self, data: bytes | str) -> None:
        self.state.write_bytes(data.encode() if isinstance(data, str) else data)

    def get(self) -> bytes | None:
        return self.state.read_bytes() if self.state.exists() else None

    def scenario(self, **scenario: Any) -> None:
        (self.path / "fake-crontab.json").write_text(json.dumps(scenario), encoding="utf-8")

    def calls(self) -> list[dict[str, Any]]:
        log = self.path / "crontab-calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]

    def writes(self) -> list[dict[str, Any]]:
        return [c for c in self.calls() if c["argv"] != ["-l"]]


def executable_stub(directory: Path, name: str) -> Path:
    """A harmless executable (never run by a test) so ``shutil.which`` finds ``name``."""
    path = directory / name
    path.write_text("#!/bin/sh\n# TICKET_QUEUE_FAKE_BINARY stub\nexit 0\n", encoding="utf-8")
    path.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    return path


def private_dir(path: Path, mode: int = 0o755) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, mode)
    return path
