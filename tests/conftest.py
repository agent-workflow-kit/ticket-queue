from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).parent


@pytest.fixture
def fakebin() -> Path:
    """Directory of fake sibling binaries (ticketctl, claude-session); put it first on PATH."""
    return TESTS_DIR / "fakebin"
