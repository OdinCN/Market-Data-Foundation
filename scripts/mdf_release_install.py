"""Install one authenticated offline archive into an empty new release, nothing else."""

import argparse
import hashlib
import json
import os
import re
import shutil
import tarfile
import tempfile
from pathlib import Path, PurePosixPath


def safe_name(value):
    p = PurePosixPath(value)
    if (
        not value
        or p.is_absolute()
        or str(p) != value
        or set(p.parts) & {".", "..", ".git"}
    ):
        raise ValueError("invalid release member name")
    return p


def install(archive, expected_sha256, releases):
    if not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
        raise ValueError("a trusted external SHA-256 is required")
    if (
        not releases.is_absolute()
        or not releases.is_dir()
        or releases != releases.resolve()
    ):
        raise ValueError("releases must be an existing absolute directory")
    with archive.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != expected_sha256:
            raise ValueError("archive checksum mismatch")
        source.seek(0)
        with tarfile.open(fileobj=source, mode="r:gz") as tar:
            entries = {}
            for m in tar:
                safe_name(m.name)
                if m.name in entries or not (m.isfile() or m.issym()):
                    raise ValueError("duplicate or unsupported release member")
                entries[m.name] = m
            meta = entries.pop("CONTENTS.json")
            if not meta.isfile() or meta.size > 8 * 1024 * 1024:
                raise ValueError("invalid release manifest")
            raw = tar.extractfile(meta).read()
            doc = json.loads(raw)
            release_id = doc["release_id"]
            if doc["format"] != 1 or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", release_id
            ):
                raise ValueError("invalid release identifier")
            files = doc["files"]
            if not isinstance(files, dict) or files.keys() != entries.keys():
                raise ValueError("manifest and archive inventory differ")
            for key in entries:
                if any(str(p) in entries for p in PurePosixPath(key).parents):
                    raise ValueError("release member used as a directory")
            target = releases / release_id
            gate = releases / (".lock-" + release_id)
            with gate.open("x"):
                stage = None
                private_stage = None
                try:
                    if target.exists() or target.is_symlink():
                        raise FileExistsError("release already installed")
                    private_stage = Path(
                        tempfile.mkdtemp(prefix=".mdf-stage-", dir=releases)
                    )
                    stage = private_stage / "payload"
                    stage.mkdir(mode=0o755)
                    for key, m in entries.items():
                        dst = stage / key
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        spec = files[key]
                        if m.issym():
                            if (
                                spec != {"symlink": m.linkname}
                                or not m.linkname
                                or Path(m.linkname).is_absolute()
                            ):
                                raise ValueError("untrusted link")
                            continue
                        if (
                            set(spec) != {"sha256", "exec"}
                            or type(spec["exec"]) is not bool
                        ):
                            raise ValueError("invalid regular file contract")
                        with os.fdopen(
                            os.open(
                                dst,
                                os.O_WRONLY | os.O_EXCL | os.O_CREAT,
                                0o755 if spec["exec"] else 0o644,
                            ),
                            "wb",
                        ) as out:
                            with tar.extractfile(m) as content:
                                shutil.copyfileobj(content, out)
                        with dst.open("rb") as read:
                            if (
                                hashlib.file_digest(read, "sha256").hexdigest()
                                != spec["sha256"]
                            ):
                                raise ValueError("installed file digest mismatch")
                    for key, m in entries.items():
                        if m.issym():
                            (stage / key).symlink_to(m.linkname)
                    for key, m in entries.items():
                        if m.issym() and not (stage / key).resolve(
                            strict=True
                        ).is_relative_to(stage):
                            raise ValueError("link escaped release")
                    (stage / "CONTENTS.json").write_bytes(raw)
                    stage.rename(target)
                    stage = None
                finally:
                    if private_stage is not None:
                        shutil.rmtree(private_stage)
                    gate.unlink()
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--releases", required=True, type=Path)
    args = parser.parse_args()
    print(install(args.archive, args.sha256, args.releases))
