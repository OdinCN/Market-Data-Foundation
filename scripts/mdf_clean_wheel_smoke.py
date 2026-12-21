"""CI: install locked runtime deps + wheel, from outside the source tree, offline."""

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("wheel", type=Path)
    a = p.parse_args()
    wheel = a.wheel.resolve(strict=True)
    repo = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="mdf-wheel-smoke-") as temporary:
        clean = Path(temporary).resolve()
        if clean.is_relative_to(repo):
            raise ValueError("smoke directory must be outside the checkout")
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
        }
        env.update(UV_OFFLINE="1", UV_LINK_MODE="copy", UV_PYTHON_DOWNLOADS="never")

        def call(*args):
            subprocess.run(args, cwd=clean, env=env, check=True)

        # Keep locked wheel URLs and hashes. A fresh CI cache can contain the
        # wheels from uv sync without the index metadata needed by a text export.
        lock = clean / "pylock.runtime.toml"
        call(
            "uv",
            "export",
            "--project",
            str(repo),
            "--locked",
            "--offline",
            "--no-dev",
            "--no-emit-project",
            "--quiet",
            "--output-file",
            str(lock),
        )
        call("uv", "venv", "--offline", "--python", sys.executable, str(clean / "env"))
        python = str(clean / "env/bin/python")
        call(
            "uv",
            "pip",
            "sync",
            "--offline",
            "--require-hashes",
            "--python",
            python,
            str(lock),
        )
        call(
            "uv",
            "pip",
            "install",
            "--offline",
            "--no-index",
            "--no-deps",
            "--python",
            python,
            str(wheel),
        )
        call(
            python,
            "-I",
            "-B",
            "-c",
            """
import sys
from pathlib import Path
from importlib.metadata import distribution
import httpx
import market_data_foundation.web.cpi_timeseries_host as host
from starlette.testclient import TestClient
from market_data_foundation.release.command import ROLES
assert sys.version_info[:3] == (3, 14, 8)
prefix = Path(sys.prefix).resolve()
assert Path(host.__file__).resolve().is_relative_to(prefix)
assert Path(httpx.__file__).resolve().is_relative_to(prefix)
assert set(ROLES) == set(('claims consumption cpi employment gdp m3 pce ppi '
                          'retail jolts financial calendar evening').split())
assert distribution('market-data-foundation').read_text('direct_url.json') is not None
# uv seeds a brand-new venv with exactly this site policy (not a source path).
for hook in Path(host.__file__).parents[2].glob('*.pth'):
    assert hook.name == '_virtualenv.pth'
    assert hook.read_text().strip() == 'import _virtualenv'
print('clean wheel OK:', sys.version.split()[0], httpx.__version__, len(ROLES))
""",
        )


if __name__ == "__main__":
    main()
