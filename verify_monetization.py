"""Run only isolated pytest checks. Never import the production engine here."""

import subprocess
import sys
from pathlib import Path

if __name__ == "__main__":
    raise SystemExit(
        subprocess.call(
            [sys.executable, "-m", "pytest", "tests/test_account.py"],
            cwd=Path(__file__).resolve().parent,
        )
    )
