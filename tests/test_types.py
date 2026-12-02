"""ty runs with the tests: `uv run pytest` fails on any type error in the repo."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_ty_check_passes() -> None:
    ty = Path(sys.executable).parent / "ty"  # installed by the dev group
    r = subprocess.run([str(ty), "check", "--output-format", "concise"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
