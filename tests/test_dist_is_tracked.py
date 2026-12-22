"""The shipped file must be in version control.

`dist/` is gitignored with an exception for the deliverable. That exception
once named an exact filename, so renaming the build output silently untracked
it: the one file an owner downloads stopped being committed, `git status` said
"clean", and nothing failed. This fails instead.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DIST = REPO / "dist"


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=REPO, capture_output=True, text=True, check=False
    ).stdout


@pytest.mark.skipif(not (REPO / ".git").exists(), reason="not a git checkout")
def test_every_built_file_in_dist_is_tracked() -> None:
    built = sorted(p.name for p in DIST.glob("*.py"))
    assert built, "dist/ holds no built file; the deliverable is meant to be committed"
    tracked = set(_git("ls-files", "dist/").split())
    for name in built:
        assert f"dist/{name}" in tracked, (
            f"dist/{name} is NOT tracked by git. It is the file an owner "
            f"downloads and runs, and it is being ignored -- check the "
            f"exception pattern in .gitignore. A rename did this once before."
        )


@pytest.mark.skipif(sys.version_info < (3, 12), reason="the builder needs Python 3.12+")
def test_the_shipped_file_is_built_from_this_source(tmp_path: Path) -> None:
    """A rebuild written to the wrong folder left the old engine in `dist/`,
    and every other test still passed."""
    fresh = tmp_path / "built.py"
    subprocess.run(
        [sys.executable, "tools/amalgamate.py", "--out", str(fresh)],
        cwd=REPO, capture_output=True, check=True,
    )
    shipped = DIST / "Metatron_Engine_Prototype_v1.py"
    assert shipped.read_bytes() == fresh.read_bytes(), (
        "dist/ is out of date; run: python3.12 tools/amalgamate.py --out "
        "dist/Metatron_Engine_Prototype_v1.py"
    )
