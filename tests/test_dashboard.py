"""Offline regression checks for the dashboard's executable DOM behavior."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_dashboard_dom_behavior():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for offline dashboard DOM behavior checks")
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [node, str(root / "tests" / "dashboard_behavior.cjs")],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
