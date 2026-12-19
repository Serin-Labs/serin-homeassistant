"""`python -m serin_conformance [pytest options]`: run the suite.

python -m serin_conformance                       # against the four mocks
python -m serin_conformance --host 192.0.2.10 --token <value>
python -m serin_conformance --host 192.0.2.10 --token <value> --commands
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SUITE = Path(__file__).resolve().parent / "suite"


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    sys.exit(pytest.main([str(SUITE), "-p", "no:cacheprovider", "-rs", *args]))


if __name__ == "__main__":
    main()
