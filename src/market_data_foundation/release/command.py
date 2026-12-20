"""Resolve entries inside a release. Capabilities and activation are independent."""

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

from market_data_foundation.web.release_profile import ReleaseReadProfile

MACRO = frozenset("claims consumption cpi employment gdp m3 pce ppi retail".split())
ROLES = {
    **dict.fromkeys(MACRO, "mdf_cpi_timeseries_worker.py"),
    "jolts": "mdf_jolts_timeseries_worker.py",
    "financial": "mdf_financial_conditions_worker.py",
    "calendar": "mdf_adopted_calendar_writer.py",
    "evening": "mdf_tdx_exchange_daily.py",
}


def local_child(root, name):
    path = root / name
    if not path.resolve().is_relative_to(root):
        raise ValueError("release path escapes its configured root")
    return path


def checked_roots(release, config, state):
    roots = (release, config, state)
    if not all(x.is_absolute() and x.resolve() == x and x.is_dir() for x in roots):
        raise ValueError(
            "explicit existing absolute release/config/state roots required"
        )
    if any(
        x.is_relative_to(y)
        for i, x in enumerate(roots)
        for j, y in enumerate(roots)
        if i != j
    ):
        raise ValueError("release, config and state must be separate trees")


def read_args(release, config, state):
    network = local_child(config, "network.json")
    ReleaseReadProfile.load(network)
    # No DB, driver, upstream, writer, scheduler or worker capability is bound
    # by the default profile. The three non-secret placeholder pins do not grant
    # access; no read or write capability can be inferred from their presence.
    return "mdf_cpi_timeseries_web.py", [
        "--opt-in-timeseries-web",
        "--release-read-profile",
        str(network),
        "--config-directory",
        str(local_child(config, "capabilities")),
        "--package-store-directory",
        str(local_child(state, "packages")),
        "--environment-id",
        "mdf-release",
        "--pg-role",
        "unbound",
        "--pce-schema-owner",
        "unbound",
        "--pce-schema-oid",
        "1",
        "--schedule-path",
        str(local_child(state, "macro/cpi/schedule.json")),
        "--job-directory",
        str(local_child(state, "macro/cpi/jobs")),
    ]


def worker_args(role, release, config, state):
    if role not in ROLES:
        raise ValueError("unknown worker role")
    cap = local_child(config, f"capabilities/{role}.json")
    grant = local_child(config, f"grants/{role}.json")
    if not cap.is_file() or not grant.is_file():
        raise ValueError(
            "worker disabled: explicit capability and separate activation required"
        )
    data = cap.read_bytes()
    obj = json.loads(data)
    expected = {
        "role": role,
        "activate": True,
        "capability_sha256": hashlib.sha256(data).hexdigest(),
    }
    if json.loads(grant.read_bytes()) != expected or (
        not isinstance(obj, dict)
        or set(obj) != {"role", "args"}
        or obj["role"] != role
        or not isinstance(obj["args"], list)
    ):
        raise ValueError("worker capability or activation does not match")
    args = []
    roots = {"@state/": state, "@config/": config, "@release/": release}
    for token in obj["args"]:
        if not isinstance(token, str) or not token or "\x00" in token:
            raise ValueError("invalid worker argument")
        for prefix, root in roots.items():
            if token.startswith(prefix):
                tail = token.removeprefix(prefix)
                if not tail or Path(tail).is_absolute() or ".." in Path(tail).parts:
                    raise ValueError("invalid rooted worker path")
                token = str(local_child(root, tail))
                break
        else:
            if not re.fullmatch(r"[-a-zA-Z0-9_.:]+", token) or (
                token.startswith("--")
                and (
                    token.startswith(("--asset", "--opt", "--dev-opt"))
                    or any(
                        x.startswith(token)
                        for x in ("--asset", "--opt-in", "--dev-opt-in")
                    )
                )
            ):
                raise ValueError("worker paths and role opt-in may not be overridden")
        args.append(token)
    if role in MACRO:
        args = ["--asset", role, f"--opt-in-{role}-worker", *args]
    elif role in {"jolts", "financial"}:
        args = [f"--opt-in-{role}-worker", *args]
    else:
        args = ["--dev-opt-in", *args]
    return ROLES[role], args


def runtime_env(release, config, state):
    env = {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C.UTF-8",
        "MDF_RELEASE_ROOT": str(release),
    }
    profile = local_child(config, "retained-artifacts.json")
    if profile.is_file():
        doc = json.loads(profile.read_bytes())
        if not isinstance(doc, dict) or set(doc) != {"manifest", "sha256"}:
            raise ValueError("invalid retained artifact configuration")
        if not re.fullmatch(r"[a-f0-9]{64}", doc["sha256"]):
            raise ValueError("invalid retained manifest digest")
        name = Path(doc["manifest"])
        if name.is_absolute() or ".." in name.parts:
            raise ValueError("invalid retained manifest path")
        manifest = local_child(config, str(name))
        if (
            not manifest.is_file()
            or hashlib.sha256(manifest.read_bytes()).hexdigest() != doc["sha256"]
        ):
            raise ValueError("retained manifest mismatch")
        artifacts = local_child(state, "artifacts")
        if not artifacts.is_dir():
            raise ValueError("configured retained artifacts are missing")
        env.update(
            MDF_ARTIFACT_ROOT=str(artifacts),
            MDF_ARTIFACT_MANIFEST=str(manifest),
            MDF_ARTIFACT_MANIFEST_SHA256=doc["sha256"],
        )
    return env


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("release", type=Path)
    p.add_argument("action", choices=("serve", "worker"))
    p.add_argument("--role", choices=sorted(ROLES))
    p.add_argument("--config-root", type=Path, required=True)
    p.add_argument("--state-root", type=Path, required=True)
    a = p.parse_args(argv)
    try:
        checked_roots(a.release, a.config_root, a.state_root)
        if (a.action == "worker") != (a.role is not None):
            raise ValueError("worker requires exactly one explicit role")
        if a.action == "serve":
            file, args = read_args(a.release, a.config_root, a.state_root)
        else:
            file, args = worker_args(a.role, a.release, a.config_root, a.state_root)
        entry = local_child(a.release, "scripts/" + file)
        interpreter = local_child(a.release, "python/bin/python3.14")
        if (
            not entry.is_file()
            or Path(sys.executable).resolve() != interpreter.resolve()
        ):
            raise ValueError("the packaged interpreter and entry are required")
        os.execve(
            str(interpreter),
            [str(interpreter), "-E", "-s", "-B", str(entry), *args],
            runtime_env(a.release, a.config_root, a.state_root),
        )
    except OSError, ValueError, TypeError:
        p.exit(2, "release entry refused: invalid, absent or unauthorized binding\n")


if __name__ == "__main__":
    main()
