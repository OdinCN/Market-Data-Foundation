"""Seal an assembled release as a deterministic, verifiable archive."""

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import tarfile
from pathlib import Path


def seal(root, release_id, out):
    root = root.resolve(strict=True)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", release_id):
        raise ValueError("invalid release id")
    if out.resolve().is_relative_to(root) or (root / "CONTENTS.json").exists():
        raise ValueError("archive and manifest must be external to input")
    files = {}
    for p in sorted(root.rglob("*")):
        key = p.relative_to(root).as_posix()
        if set(p.relative_to(root).parts) & {
            ".git",
            ".venv",
            "__pycache__",
            "node_modules",
        } or p.suffix in {".pth", ".pyc"}:
            raise ValueError("development-only input: " + key)
        if p.is_symlink():
            target = os.readlink(p)
            if Path(target).is_absolute() or not p.resolve(strict=True).is_relative_to(
                root
            ):
                raise ValueError("unqualified release link")
            files[key] = {"symlink": target}
        elif p.is_file():
            with p.open("rb") as source:
                sha = hashlib.file_digest(source, "sha256").hexdigest()
            files[key] = {"sha256": sha, "exec": bool(p.stat().st_mode & 0o111)}
        elif not p.is_dir():
            raise ValueError("non-file release input")
    manifest = (
        json.dumps(
            {"format": 1, "release_id": release_id, "files": files},
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
        + b"\n"
    )
    with (
        out.open("xb") as f,
        gzip.GzipFile(
            filename="", fileobj=f, mode="wb", compresslevel=2, mtime=0
        ) as gz,
        tarfile.open(fileobj=gz, mode="w|") as tar,
    ):
        info = tarfile.TarInfo("CONTENTS.json")
        info.size = len(manifest)
        tar.addfile(info, io.BytesIO(manifest))
        for key, spec in files.items():
            p = root / key
            entry = tarfile.TarInfo(key)
            if "symlink" in spec:
                entry.type = tarfile.SYMTYPE
                entry.linkname = spec["symlink"]
                tar.addfile(entry)
            else:
                entry.mode = 0o755 if spec["exec"] else 0o644
                entry.size = p.stat().st_size
                with p.open("rb") as source:
                    tar.addfile(entry, source)
    with out.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--release-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(seal(args.directory, args.release_id, args.output), args.output.name)
