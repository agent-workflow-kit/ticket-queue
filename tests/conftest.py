import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from . import procguard
from .fakecrontab import FakeCrontab
from .fakes import FakeBins

TESTS_DIR = Path(__file__).parent


@pytest.fixture(autouse=True)
def _isolated_home(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Never read the user's real config: HOME and the XDG dirs point into a temp dir.

    Every ``TICKET_QUEUE_*`` variable is removed too, so a developer's environment cannot change
    a test. Tests that need a variable set it with ``monkeypatch.setenv``.
    """
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "state"))
    # The scratch-directory sweep (issue #103) looks in the temporary directory: keep it private
    # so no test can ever remove a real leftover, and so a sweep sees only what the test made.
    scratch_root = tmp_path_factory.mktemp("tmpdir")
    monkeypatch.setenv("TMPDIR", str(scratch_root))
    monkeypatch.setattr("tempfile.tempdir", None)
    for name in [n for n in os.environ if n.startswith("TICKET_QUEUE_")]:
        monkeypatch.delenv(name)
    return home


@pytest.fixture(autouse=True)
def process_launches(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[procguard.Launches]:
    """No test starts a real sibling binary, ``crontab`` or a browser opener; no test leaks a child.

    ``Popen`` is wrapped (see ``procguard``): a launch of a blocked program that is not one of the
    fakes raises, and every launch is recorded. A first ``PATH`` entry holds stubs for the blocked
    names, so a shell started by a test cannot reach the real ones either. At teardown whatever a
    test left running is killed (by recorded pid, group and session, never by pattern) and the
    test fails.
    """
    poison = tmp_path_factory.mktemp("poison")
    for name in sorted(procguard.BLOCKED):
        stub = poison / name
        stub.write_text(
            "#!/bin/sh\necho 'blocked: a test must not run the real program' >&2\nexit 97\n"
        )
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{poison}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}")
    launches = procguard.Launches()
    undo = procguard.install(launches, str(poison))
    try:
        yield launches
    finally:
        undo()
        killed = launches.reap()
    assert not killed, f"the test left child processes running (killed pids: {killed})"


@pytest.fixture
def fakebin(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> FakeBins:
    """Private copies of the fake ``ticketctl`` and ``claude-session``, first on ``PATH``."""
    fakes = FakeBins(tmp_path_factory.mktemp("fakebin"))
    monkeypatch.setenv("PATH", f"{fakes.path}{os.pathsep}{os.environ['PATH']}")
    return fakes


@pytest.fixture
def fake_crontab(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> FakeCrontab:
    """A fake ``crontab`` first on ``PATH``; its state file is the whole crontab of the test."""
    fake = FakeCrontab(tmp_path_factory.mktemp("fakecrontab"))
    monkeypatch.setenv("PATH", f"{fake.path}{os.pathsep}{os.environ['PATH']}")
    return fake
