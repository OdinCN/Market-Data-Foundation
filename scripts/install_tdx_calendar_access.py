"""Install point-in-time daily SQL access to the existing A-share calendar."""

import argparse
import os
import re
from pathlib import Path

import psycopg
from psycopg import sql

from market_data_foundation.canonical.model import require

DDL = (
    Path(__file__).resolve().parents[1] / "db" / "tdx_daily/012_calendar_day_access.sql"
)


def install(connection, calendar_schema, *, reader_role="odin_dba"):
    public_schema = "mdf_calendar"
    require(
        calendar_schema == "mdf_tdx_daily"
        or re.fullmatch(r"mdf_tdx_p0_test_[a-f0-9]{12}", calendar_schema),
        "unsafe_calendar_source_schema",
    )
    require(
        0 < len(reader_role.encode()) <= 63
        and "\x00" not in reader_role
        and reader_role.lower() != "public",
        "invalid_calendar_reader_role",
    )
    public = sql.Identifier(public_schema)
    reader = sql.Identifier(reader_role)
    source = sql.Identifier(calendar_schema)
    with connection.transaction():
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", ("mdf-calendar-days-access",)
        )
        owns_source, owns_target = connection.execute(
            """SELECT (SELECT nspowner=current_user::regrole
                       FROM pg_catalog.pg_namespace WHERE nspname=%s),
                      (SELECT nspowner=current_user::regrole
                       FROM pg_catalog.pg_namespace WHERE nspname=%s)""",
            (calendar_schema, public_schema),
        ).fetchone()
        require(owns_source is True, "calendar_source_schema_owner_required")
        require(owns_target is not False, "calendar_reader_schema_owner_required")
        relation = f"{calendar_schema}.p0_trading_calendar"
        source_oid = connection.execute(
            "SELECT to_regclass(%s)::oid", (relation,)
        ).fetchone()[0]
        require(source_oid is not None, "calendar_source_table_required")
        require(
            connection.execute(
                "SELECT has_table_privilege(current_user,%s::oid,'SELECT')",
                (source_oid,),
            ).fetchone()
            == (True,),
            "calendar_source_table_read_required",
        )
        require(
            connection.execute(
                "SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=%s", (reader_role,)
            ).fetchone()
            is not None,
            "calendar_reader_role_missing",
        )
        connection.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(public))
        connection.execute(
            DDL.read_text()
            .replace("__SOURCE__", source.as_string(connection))
            .replace("__PUBLIC__", public.as_string(connection))
        )
        connection.execute(
            sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(public, reader)
        )
        connection.execute(
            sql.SQL(
                "GRANT EXECUTE ON FUNCTION {}.days_at(date,date,timestamptz) TO {}"
            ).format(public, reader)
        )
        usable, unsafe = connection.execute(
            """SELECT has_function_privilege(%(reader)s,f.oid,'EXECUTE'),
                      has_schema_privilege(%(reader)s,%(target)s,'CREATE')
                   OR has_table_privilege(
                       %(reader)s,%(source)s::oid,
                       'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'
                   )
                   OR has_any_column_privilege(
                       %(reader)s,%(source)s::oid,'SELECT,INSERT,UPDATE,REFERENCES'
                   )
                   OR EXISTS (
                       SELECT FROM pg_catalog.aclexplode(
                           coalesce(f.proacl, pg_catalog.acldefault('f',f.proowner))
                       ) acl
                       WHERE acl.privilege_type='EXECUTE' AND acl.grantee<>f.proowner
                         AND (acl.grantee<>to_regrole(%(reader)s)::oid
                              OR acl.is_grantable)
                   )
               FROM pg_catalog.pg_proc f
               WHERE f.oid=to_regprocedure(
                   'mdf_calendar.days_at(date,date,timestamptz)'
               )""",
            dict(reader=reader_role, target=public_schema, source=source_oid),
        ).fetchone()
        require(usable and not unsafe, "calendar_reader_privileges")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calendar-schema", required=True)
    parser.add_argument("--apply", action="store_true", required=True)
    args = parser.parse_args()
    with psycopg.connect(
        os.environ["MDF_TDX_CALENDAR_PG_DSN"], autocommit=True
    ) as conn:
        install(conn, args.calendar_schema)


if __name__ == "__main__":
    main()
