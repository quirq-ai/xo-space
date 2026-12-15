"""The files a checkout can ship: git's own list (tracked, plus new and not ignored)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from tests.required_tools import SEARCH_PATH, clean_env


def repo_files(repo: Path) -> list[Path]:
    git = shutil.which("git", path=SEARCH_PATH)
    if git is None:
        raise RuntimeError("git is not on PATH; the repository scans list files through it")
    listed = subprocess.run([git, "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                            cwd=repo, env=clean_env(), capture_output=True, text=True, timeout=60)
    if listed.returncode != 0:
        raise RuntimeError(f"git can't list the repository's files ({listed.stderr.strip()}); run this from a checkout")
    names = sorted(set(filter(None, listed.stdout.split("\0"))))
    return [Path(name) for name in names if (repo / name).is_file()]
