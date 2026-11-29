from pathlib import Path

import pytest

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
    import os

    for name in [n for n in os.environ if n.startswith("TICKET_QUEUE_")]:
        monkeypatch.delenv(name)
    return home


@pytest.fixture
def fakebin() -> Path:
    """Directory of fake sibling binaries (ticketctl, claude-session); put it first on PATH."""
    return TESTS_DIR / "fakebin"
