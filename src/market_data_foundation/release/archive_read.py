"""Explicit archive-only binding for a release; no discovery or network fallback."""

import hashlib
import os
import re
import stat
from pathlib import Path

import psycopg

from market_data_foundation.canonical.postgres import validate_schema
from market_data_foundation.runtime.retained_artifacts import RetainedArtifacts


def check(condition):
    if not condition:
        raise ValueError("archive_read_binding_invalid")


def relative(value):
    check(isinstance(value, str) and len(value) <= 255)
    path = Path(value)
    check(bool(path.parts) and not path.is_absolute() and ".." not in path.parts)
    check(str(path) == value)
    return path


class ArchiveFiles:
    """Consume only manifest-declared regular bytes, never references inside them."""

    def __init__(self, state):
        self.bound = RetainedArtifacts.from_env()
        check(self.bound is not None and bool(self.bound.members))
        check(self.bound.root == state / "artifacts")

    def bytes(self, name):
        path = relative(name)
        expected = self.bound.members.get(name)
        check(expected is not None)
        root = self.bound.root
        # Pin every directory and never follow a symlink or open a nonregular file.
        flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
        fd = os.open(root, flags)
        try:
            for part in path.parts[:-1]:
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            rawfd = os.open(
                path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
            )
            with os.fdopen(rawfd, "rb") as stream:
                info = os.fstat(stream.fileno())
                check(stat.S_ISREG(info.st_mode) and info.st_size <= 64 * 1024**2)
                raw = stream.read(64 * 1024**2 + 1)
                check(len(raw) == info.st_size)
        finally:
            os.close(fd)
        check(hashlib.sha256(raw).hexdigest() == expected)
        return raw


# Check actual identity and grants on every new connection, before business reads.
# Do not accept an owner/admin elected to run one transaction in read-only mode.
_IDENTITY = """
SELECT current_user, session_user, current_database(), d.oid, n.oid,
       pg_get_userbyid(n.nspowner), current_setting('transaction_read_only'),
       inet_server_addr() IS NULL, r.rolcanlogin,
       NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
         OR r.rolbypassrls OR r.oid=d.datdba OR r.oid=n.nspowner),
       NOT EXISTS (SELECT FROM pg_auth_members m WHERE m.member=r.oid),
       has_database_privilege(d.oid,'CONNECT'),
       NOT has_database_privilege(d.oid,'CREATE,TEMP'),
       has_schema_privilege(n.oid,'USAGE'),
       NOT EXISTS (SELECT FROM pg_namespace s
                    WHERE has_schema_privilege(s.oid,'CREATE')),
       NOT EXISTS (
           SELECT FROM pg_class t JOIN pg_namespace s ON s.oid=t.relnamespace
            WHERE s.nspname !~ '^pg_' AND s.nspname <> 'information_schema'
              AND ((t.relkind IN ('r','p','v','m','f') AND
                   (has_table_privilege(t.oid,
                    'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN')
                    OR has_any_column_privilege(t.oid,'INSERT,UPDATE,REFERENCES')))
                OR (t.relkind='S' AND has_sequence_privilege(t.oid,'USAGE,UPDATE')))
       ),
       EXISTS (SELECT FROM pg_class t WHERE t.relnamespace=n.oid AND
           t.relname='live_jobs' AND t.relkind='r'
           AND has_table_privilege(t.oid,'SELECT'))
  FROM pg_roles r, pg_database d, pg_namespace n
 WHERE r.rolname=current_user AND d.datname=current_database() AND n.nspname=%s
"""


class ArchiveDatabase:
    def __init__(self, spec, state):
        required = {
            "version",
            "database",
            "database_oid",
            "role",
            "schema",
            "schema_oid",
            "schema_owner",
            "port",
            "jobs",
            "index_daily",
            "official_series",
        }
        allowed_shapes = (required, required | {"workbench_state"})
        check(type(spec) is dict and set(spec) in allowed_shapes)
        check(type(spec["version"]) is int and spec["version"] == 1)
        for key in ("database", "role", "schema", "schema_owner"):
            name = spec[key]
            check(type(name) is str and re.fullmatch("[a-z][a-z0-9_]{0,62}", name))
        check(spec["database"] not in {"postgres", "template0", "template1"})
        check(spec["role"] != spec["schema_owner"])
        self.schema = validate_schema(spec["schema"])
        for key in ("schema_oid", "database_oid"):
            check(type(spec[key]) is int and 0 < spec[key] <= 4294967295)
        check(type(spec["port"]) is int and 1024 <= spec["port"] <= 65535)
        check(spec["port"] != 18768)
        self.spec = dict(spec)
        self.socket = state / "pg-socket"

    def connect(self):
        spec = self.spec
        sock = self.socket / (".s.PGSQL." + str(spec["port"]))
        check(self.socket.resolve(strict=True) == self.socket)
        check(self.socket.is_dir() and stat.S_ISSOCK(sock.lstat().st_mode))
        connection = psycopg.connect(
            host=str(self.socket),
            port=spec["port"],
            dbname=spec["database"],
            user=spec["role"],
            passfile="/dev/null",
            sslmode="disable",
            gssencmode="disable",
            connect_timeout=3,
            autocommit=True,
            options="-c default_transaction_read_only=on -c search_path=pg_catalog "
            "-c statement_timeout=3000 -c lock_timeout=1000",
            application_name="mdf-release-archive-read",
        )
        try:
            row = connection.execute(_IDENTITY, (self.schema,)).fetchone()
            check(
                row
                == (
                    spec["role"],
                    spec["role"],
                    spec["database"],
                    spec["database_oid"],
                    spec["schema_oid"],
                    spec["schema_owner"],
                    "on",
                    *([True] * 10),
                )
            )
            return connection
        except BaseException:
            connection.close()
            raise
