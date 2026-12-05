"""Golden files for ``cron install`` and ``cron uninstall`` (issue #44).

Runs against the fake crontab of ``tests/fakecrontab.py`` (never the real one). The block names the
test's private binary directory, so that directory is replaced by ``<BIN>`` before the comparison.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.fakecrontab import FakeCrontab, executable_stub, private_dir
from tests.golden import assert_golden
from tests.helpers import validate_against
from ticket_queue import cron
from ticket_queue.cli import main


def test_cron_goldens(
    tmp_path: Path,
    fake_crontab: FakeCrontab,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("ticket-queue", "ticketctl", "claude-session"):
        executable_stub(fake_crontab.path, name)
    sysdirs = tuple(private_dir(tmp_path / "sys" / n) for n in ("usr-local-bin", "usr-bin", "bin"))
    monkeypatch.setattr(cron, "SYSTEM_DIRS", tuple(str(d) for d in sysdirs))
    monkeypatch.setattr(cron, "_private_group", lambda gid: False)
    monkeypatch.setenv("PATH", ":".join([str(fake_crontab.path), *map(str, sysdirs)]))
    fake_crontab.set(b"MAILTO=nobody\n")
    # The system directories sit under the same temp directory as the binaries.
    base = str(tmp_path)

    def normal(text: str) -> str:
        return text.replace(str(fake_crontab.path), "<BIN>").replace(base, "<TMP>")

    code = main(["cron", "install", "--interval", "30m", "--json"])
    out = normal(capsys.readouterr().out)
    assert code == 0, out
    validate_against("cli/cron-install.json", json.loads(out))
    assert_golden("cron-install.json", out)
    code = main(["cron", "uninstall", "--json"])
    out = normal(capsys.readouterr().out)
    assert code == 0, out
    validate_against("cli/cron-uninstall.json", json.loads(out))
    assert_golden("cron-uninstall.json", out)
