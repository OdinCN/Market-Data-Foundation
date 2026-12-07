"""Install the stable read-only stock daily corrections function on MDF-DEV."""

import argparse
from pathlib import Path

from market_data_foundation.canonical.model import require
from market_data_foundation.storage.market_dataset_postgres import preflight
from market_data_foundation.storage.tdx_p0 import connect

SQL = (
    Path(__file__).resolve().parents[1]
    / "db/tdx_stock_daily_corrections/001_access.sql"
)

SIGNATURE = (
    "mdf_stock.daily_corrections_at("
    "timestamptz,integer,text,date,date,text,integer,integer)"
)


def install(conn):
    with conn.transaction():
        require(
            conn.execute(
                """SELECT count(*) = 2 FROM pg_namespace
                   WHERE nspname IN ('mdf_stock','mdf_tdx_daily')
                     AND nspowner=current_user::regrole"""
            ).fetchone()[0],
            "tdx_stock_daily_correction_schema_owner",
        )
        require(
            conn.execute(
                """SELECT to_regclass('mdf_tdx_daily.bars_daily_corrections')
                             IS NOT NULL
                         AND to_regclass(
                             'mdf_tdx_daily.p0_visible_batch_publications'
                         ) IS NOT NULL"""
            ).fetchone()[0],
            "tdx_stock_daily_correction_storage_required",
        )
        require(
            conn.execute(
                """SELECT has_table_privilege(
                              current_user,'mdf_tdx_daily.bars_daily_corrections','SELECT'
                          ) AND has_table_privilege(
                              current_user,'mdf_tdx_daily.p0_batch_publications','SELECT'
                          ) AND has_table_privilege(
                              current_user,
                              'mdf_tdx_daily.p0_visible_batch_publications','SELECT'
                          )"""
            ).fetchone()[0],
            "tdx_stock_daily_correction_storage_read_required",
        )
        conn.execute(SQL.read_text())
        usage, create, authorized, writable, leaked = conn.execute(
            """SELECT has_schema_privilege('odin_dba','mdf_stock','USAGE'),
                      has_schema_privilege('odin_dba','mdf_stock','CREATE'),
                      has_function_privilege('odin_dba',%s,'EXECUTE'),
                      EXISTS (
                          SELECT FROM pg_class c JOIN pg_namespace n
                            ON n.oid=c.relnamespace
                          WHERE n.nspname='mdf_tdx_daily'
                            AND c.relname IN ('bars_daily_corrections',
                                              'p0_batch_publications',
                                              'p0_visible_batch_publications')
                            AND has_table_privilege(
                                'odin_dba', c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE'
                            )
                      ),
                      EXISTS (
                          SELECT FROM pg_proc f
                          CROSS JOIN LATERAL aclexplode(
                            coalesce(f.proacl,acldefault('f',f.proowner))
                          ) a
                          WHERE f.oid=to_regprocedure(%s)
                            AND a.privilege_type='EXECUTE'
                            AND a.grantee<>f.proowner
                            AND (a.grantee<>'odin_dba'::regrole OR a.is_grantable)
                      )""",
            (SIGNATURE, SIGNATURE),
        ).fetchone()
        require(
            usage and authorized and not (create or writable or leaked),
            "tdx_stock_daily_correction_reader_privileges",
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", required=True)
    parser.parse_args()
    with connect() as conn:
        preflight(conn)
        install(conn)


if __name__ == "__main__":
    main()
