import subprocess
import sys
from pathlib import Path

import pytest


FORMATTER = Path(__file__).resolve().parents[1] / "tools" / "format.py"


@pytest.mark.parametrize("absolute", [False, True], ids=["relative", "absolute"])
def test_explicit_path_can_be_checked_and_formatted(tmp_path, absolute):
    catalog = tmp_path / "catalog.json"
    original = '{"name":"demo"}\n'
    catalog.write_text(original, encoding="utf-8")
    argument = str(catalog) if absolute else catalog.name
    command = [sys.executable, str(FORMATTER)]

    check = subprocess.run(
        [*command, "--check", argument], cwd=tmp_path, capture_output=True, text=True
    )
    assert check.returncode == 1
    assert check.stdout.splitlines() == [
        f"not normalized: {argument}",
        "rerun without --check to format the files",
    ]
    assert check.stderr == ""
    assert catalog.read_text(encoding="utf-8") == original

    rewrite = subprocess.run(
        [*command, argument], cwd=tmp_path, capture_output=True, text=True
    )
    assert rewrite.returncode == 0, rewrite.stderr
    assert rewrite.stdout == f"formatted {argument}\n"
    assert catalog.read_text(encoding="utf-8") == '{\n  "name": "demo"\n}\n'

    normalized = subprocess.run(
        [*command, "--check", argument], cwd=tmp_path, capture_output=True, text=True
    )
    assert normalized.returncode == 0, normalized.stderr
