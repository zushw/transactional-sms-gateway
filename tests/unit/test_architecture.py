"""Architecture contracts: the domain must stay free of infrastructure. Delegates to
import-linter so the CI job and this test enforce exactly the same contracts (pyproject.toml)."""

import shutil
import subprocess
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_import_linter_contracts_hold() -> None:
    executable = shutil.which("lint-imports")
    assert executable is not None, "import-linter not installed in the environment"
    result = subprocess.run(
        [executable],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        # Windows defaults to cp1252, which chokes on import-linter's unicode output.
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 0, f"Architecture contracts broken:\n{result.stdout}{result.stderr}"
