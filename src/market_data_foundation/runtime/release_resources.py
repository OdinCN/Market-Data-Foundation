"""Choose the immutable release companion files, never the working directory."""

import os
from pathlib import Path


def release_root():
    declared = os.environ.get("MDF_RELEASE_ROOT")
    if declared:
        candidate = Path(declared)
        if not candidate.is_absolute() or ".." in candidate.parts:
            raise ValueError("invalid_release_root")
        root = candidate.resolve(strict=True)
        if not root.is_dir():
            raise ValueError("invalid_release_root")
        return root
    package = Path(__file__).resolve()
    if package.parents[2].name == "src":
        return package.parents[3]
    # Optional assets are checked at use. Never use site-packages, an old
    # checkout or cwd as a guessed release: an installer must pass the root.
    return Path("/nonexistent/mdf-unconfigured-release")
