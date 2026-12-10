import sys
from pathlib import Path

ADVANCED = Path(__file__).resolve().parents[1]
for sub in ("case_review", "agui"):
    sys.path.insert(0, str(ADVANCED / sub))

import pytest  # noqa: E402


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
