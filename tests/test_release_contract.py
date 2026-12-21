import hashlib
import io
import json
import tarfile
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from market_data_foundation.release.command import (
    ROLES,
    checked_roots,
    read_args,
    worker_args,
)
from market_data_foundation.web.pce_dev_host import admitted
from market_data_foundation.web.release_profile import ReleaseReadProfile
from scripts.mdf_release_install import install


def request(profile, method="GET", headers=None, peer="127.0.0.1"):
    app = SimpleNamespace(
        state=SimpleNamespace(
            mdf_release_read_profile=profile, mdf_dev_read_origin=profile.origin
        )
    )
    return Request(
        dict(
            type="http",
            headers=headers
            if headers is not None
            else [(b"host", b"reader.example.test")],
            client=(peer, 7123),
            app=app,
            method=method,
        )
    )


def profile():
    return ReleaseReadProfile(
        "127.0.0.1", 47133, "https://reader.example.test", ("127.0.0.1/32",)
    )


def test_network_identity_is_explicit_and_never_authorizes_writes(tmp_path):
    p = profile()
    assert p.listener == ("127.0.0.1", 47133)
    assert admitted(request(p), origin=p.origin)
    assert admitted(request(p, "HEAD"), origin=p.origin)
    assert not admitted(request(p, "POST"), origin=p.origin)
    assert not admitted(request(p, peer="127.0.0.2"), origin=p.origin)
    assert not admitted(
        request(p, headers=[(b"host", b"localhost:47133")]), origin=p.origin
    )
    assert not admitted(
        request(
            p,
            headers=[
                (b"host", b"reader.example.test"),
                (b"origin", b"https://other.test"),
            ],
        ),
        origin=p.origin,
    )
    with pytest.raises(ValueError):
        ReleaseReadProfile.load(tmp_path / "missing.json")


@pytest.mark.parametrize(
    ("host", "origin", "expected"),
    [
        ("reader.example.test", None, "request_not_authorized"),
        ("reader.example.test", "https://other.test", "request_not_authorized"),
        ("other.test", "https://reader.example.test", "request_not_authorized"),
        ("reader.example.test", "https://reader.example.test", "release_read_only"),
    ],
)
def test_release_write_refusal_is_public_and_never_grants(host, origin, expected):
    p = profile()
    headers = [(b"host", host.encode()), (b"content-length", b"2")]
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    r = request(p, "POST", headers)
    assert not p.admits(r)
    assert p.rejection_class(r) == expected
    assert p.rejection_class(request(p, "POST", headers, peer="127.0.0.2")) == (
        "request_not_authorized"
    )


def test_unconfigured_roles_do_not_create_state(tmp_path):
    rel, conf, state = [tmp_path / p for p in ("rel", "conf", "state")]
    for p in (rel, conf, state):
        p.mkdir()
    checked_roots(rel, conf, state)
    with pytest.raises(ValueError):
        checked_roots(rel, conf, conf)
    with pytest.raises(ValueError):
        read_args(rel, conf, state)
    for role in ROLES:
        with pytest.raises(ValueError):
            worker_args(role, rel, conf, state)
    assert not list(state.iterdir())
    net = dict(
        listen_ip="127.0.0.1",
        listen_port=47133,
        origin="https://reader.example.test",
        peers=["127.0.0.1/32"],
    )
    (conf / "network.json").write_text(json.dumps(net))
    file, args = read_args(rel, conf, state)
    assert file == "mdf_cpi_timeseries_web.py" and "--release-read-profile" in args
    assert not any(a.startswith("--allow") or a.startswith("--enable") for a in args)
    assert not {"--pg-role", "--pce-schema-owner", "--pce-schema-oid"} & set(args)


def test_unbound_runtime_never_reads_pg_config_or_connects(tmp_path, monkeypatch):
    from market_data_foundation.canonical.consumer_read import ReadContractError
    from market_data_foundation.web import readonly_host
    from market_data_foundation.web.cpi_query import CpiQueryAccess

    def unexpected(*args, **kwargs):
        pytest.fail("unbound runtime accessed a DB capability")

    monkeypatch.setattr(readonly_host, "load_pg_config", unexpected)
    cfg = tmp_path / "capabilities"
    packages = tmp_path / "packages"
    settings = readonly_host.ReadonlySettings(cfg, packages, "release", None, None)
    runtime = readonly_host.ReadonlyRuntime(settings, connector=unexpected)
    assert runtime.profile is None
    with pytest.raises(readonly_host.PackageError, match="postgres_unbound"):
        runtime.connect()
    with pytest.raises(readonly_host.PackageError, match="credential_storage_unbound"):
        runtime._secret("postgres", "password")
    for scope in runtime.scopes.values():
        with pytest.raises(ReadContractError), scope():
            pytest.fail("unbound runtime opened a read scope")
    with pytest.raises(ValueError, match="readonly_unbound_pg_access"):
        readonly_host.ReadonlyRuntime(
            settings,
            connector=unexpected,
            cpi_access=CpiQueryAccess(read_permission="allowed"),
        )
    assert not list(tmp_path.iterdir())


def test_explicit_pg_identity_still_requires_matching_profile(tmp_path, monkeypatch):
    from market_data_foundation.web import readonly_host

    pin = readonly_host.DevReadIdentity("reader", "schema_owner", 10)
    cfg = tmp_path / "cfg"
    packages = tmp_path / "packages"
    with pytest.raises(ValueError, match="readonly_incomplete_pg_binding"):
        readonly_host.ReadonlySettings(cfg, packages, "release", pin, None)
    settings = readonly_host.ReadonlySettings(cfg, packages, "release", pin, pin)
    seen = []

    def load(path):
        seen.append(path)
        return SimpleNamespace(user="other")

    monkeypatch.setattr(readonly_host, "load_pg_config", load)
    with pytest.raises(ValueError, match="readonly_role_profile_mismatch"):
        readonly_host.ReadonlyRuntime(settings)
    assert seen == [cfg / "runtime.toml"]


def test_activation_binds_only_one_role_and_capability(tmp_path):
    config = tmp_path / "config"
    for sub in ("capabilities", "grants"):
        (config / sub).mkdir(parents=True, exist_ok=True)
    cap = config / "capabilities/cpi.json"
    data = json.dumps(
        {"role": "cpi", "args": ["--job-directory", "@state/cpi/jobs"]}
    ).encode()
    cap.write_bytes(data)
    with pytest.raises(ValueError):
        worker_args("cpi", tmp_path / "rel", config, tmp_path / "state")
    (config / "grants/cpi.json").write_text(
        json.dumps(
            {
                "role": "cpi",
                "activate": True,
                "capability_sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    )
    file, args = worker_args("cpi", tmp_path / "rel", config, tmp_path / "state")
    assert file == "mdf_cpi_timeseries_worker.py" and args == [
        "--asset",
        "cpi",
        "--opt-in-cpi-worker",
        "--job-directory",
        str(tmp_path / "state/cpi/jobs"),
    ]
    cap.write_bytes(data + b" ")
    with pytest.raises(ValueError):
        worker_args("cpi", tmp_path / "rel", config, tmp_path / "state")


def test_install_only_new_release_with_external_digest(tmp_path):
    package = tmp_path / "demo.tgz"
    data = b"fresh build\n"
    files = {"example.txt": {"exec": False, "sha256": hashlib.sha256(data).hexdigest()}}
    manifest = json.dumps(
        {"format": 1, "release_id": "example", "files": files}
    ).encode()
    with tarfile.open(package, "w:gz") as tar:
        for name, value in {"example.txt": data, "CONTENTS.json": manifest}.items():
            m = tarfile.TarInfo(name)
            m.size = len(value)
            tar.addfile(m, io.BytesIO(value))
    out = tmp_path / "new"
    out.mkdir()
    with pytest.raises(ValueError, match="checksum"):
        install(package, "0" * 64, out)
    assert not list(out.iterdir())
    sha = hashlib.sha256(package.read_bytes()).hexdigest()
    target = install(package, sha, out)
    assert target == out / "example" and (target / "example.txt").read_bytes() == data
    with pytest.raises(FileExistsError):
        install(package, sha, out)
    assert list(out.iterdir()) == [target]
