"""Explicitly expose typed A-share lifecycle facts on the DEV SQL reader."""

import argparse

from market_data_foundation.canonical.model import require
from market_data_foundation.storage.market_dataset_postgres import preflight
from market_data_foundation.storage.tdx_daily_pg import SQL_DIR
from market_data_foundation.storage.tdx_p0 import connect


def install(conn):
    with conn.transaction():
        conn.execute("SET LOCAL lock_timeout = '1s'")
        require(
            conn.execute(
                """SELECT bool_and(coalesce(
                              has_column_privilege(
                                  to_regrole('odin_dba')::oid, a.attrelid, a.attnum,
                                  'SELECT'
                              ), false
                          ))
                   FROM (VALUES
                       ('p0_members','snapshot_id'), ('p0_members','market'),
                       ('p0_members','instrument'), ('p0_members','name'),
                       ('p0_members','evidence'), ('p0_universes','snapshot_id'),
                       ('p0_universes','observed_at'), ('p0_universes','available_at')
                   ) AS required(relation_name,column_name)
                   LEFT JOIN pg_catalog.pg_attribute a
                     ON a.attrelid=to_regclass(
                         'mdf_tdx_daily.' || required.relation_name
                     )
                    AND a.attname=required.column_name
                    AND a.attnum>0 AND NOT a.attisdropped"""
            ).fetchone()
            == (True,),
            "tdx_roster_lifecycle_source_select_required",
        )
        conn.execute("CREATE SCHEMA IF NOT EXISTS mdf_stock")
        require(
            conn.execute(
                "SELECT nspowner = current_user::regrole "
                "FROM pg_namespace WHERE nspname='mdf_stock'"
            ).fetchone()
            == (True,),
            "tdx_roster_lifecycle_reader_owner",
        )
        conn.execute((SQL_DIR / "roster_lifecycle_view.sql").read_text())
        require(
            conn.execute(
                """SELECT has_table_privilege('odin_dba',
                            'mdf_stock.roster_lifecycle','SELECT'),
                          has_table_privilege('odin_dba',
                            'mdf_stock.roster_lifecycle','INSERT,UPDATE,DELETE,TRUNCATE'),
                          has_schema_privilege('odin_dba','mdf_stock','CREATE')"""
            ).fetchone()
            == (True, False, False),
            "tdx_roster_lifecycle_reader_acl",
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply-dev", action="store_true", required=True)
    parser.parse_args()
    with connect() as conn:
        preflight(conn)
        install(conn)


if __name__ == "__main__":
    main()
