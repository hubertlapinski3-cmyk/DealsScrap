from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"

# A fake token with the real shape; never a real one.
FAKE_TOKEN = "123456789:AAFakeTokenForTestsOnly_abcdefghijklmnopq"


@pytest.fixture
def fixtures() -> Path:
    return FIXTURES


@pytest.fixture
def root() -> Path:
    return ROOT
