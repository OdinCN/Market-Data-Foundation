"""Immutable issuer evidence for an open week with genuine elapsed gaps.

Stored once alongside the original generation, not reconstructed from its
rows. An inspector may repopulate 015 for fully replayed weeks but cannot
confer authority on an incomplete one, even if its output is unchanged.
"""

from hashlib import sha256

from psycopg import Connection


def relation(cur, memo):
    """Only trust a lockstep owner-only relation, in this transaction."""
    if not isinstance(cur.connection, Connection):
        return None
    if "basis_relation" not in memo:
        row = cur.execute("""
            SELECT b.oid, b.relfilenode,
              (b.relkind='r' AND b.relpersistence='p'
               AND NOT b.relrowsecurity AND NOT b.relhassubclass
               AND b.relowner=g.relowner AND pg_get_userbyid(b.relowner)=current_user
               AND has_table_privilege(b.oid,'SELECT')
               AND has_table_privilege(b.oid,'INSERT')
               AND NOT EXISTS (
                   SELECT FROM aclexplode(b.relacl) a
                   WHERE a.grantee<>b.relowner AND a.privilege_type IN
                     ('INSERT','UPDATE','DELETE','TRUNCATE','TRIGGER')
               )
               AND NOT EXISTS (
                   SELECT FROM pg_attribute col, aclexplode(col.attacl) a
                   WHERE col.attrelid=b.oid AND a.grantee<>b.relowner
                     AND a.privilege_type IN ('INSERT','UPDATE')
               )) AS trusted
            FROM pg_class b
            JOIN pg_class g
              ON g.oid='mdf_tdx_daily.stock_derived_weekly_generation'::regclass
            WHERE b.oid=to_regclass('mdf_tdx_daily.stock_derived_weekly_basis')
        """).fetchone()
        memo["basis_untrusted"] = bool(row and not row["trusted"])
        memo["basis_relation"] = (
            (row["oid"], row["relfilenode"]) if row and row["trusted"] else None
        )
    return memo["basis_relation"]


def _key(table, version, token):
    # token includes the durable issuer, generation, source time, calendar,
    # original members, daily frontier, pending days and effective weekly facts.
    return sha256(f"weekly-gap-v1:{table}:{version}:{token}".encode()).hexdigest()


def issue(cur, version, token, memo):
    """Called only by the original, default publisher; no update/upsert."""
    table = relation(cur, memo)
    if table is None:
        return
    from market_data_foundation.storage.tdx_stock_weekly_proof import (
        persistent_namespace,
    )

    if persistent_namespace(cur, memo):
        cur.execute(
            """
            INSERT INTO mdf_tdx_daily.stock_derived_weekly_basis
                (version,publication_key) VALUES (%s,%s)
            """,
            (version, _key(table, version, token)),
        )


def receipt(cur, version, memo):
    """A separately reinserted basis cannot authorize a prior generation."""
    table = relation(cur, memo)
    if table is None:
        # An unsafe relation is not a legacy, pre-017 installation.
        return False if memo.get("basis_untrusted") else None
    row = cur.execute(
        """
        SELECT b.publication_key, b.xmin=g.xmin AS original
        FROM mdf_tdx_daily.stock_derived_weekly_basis b
        JOIN mdf_tdx_daily.stock_derived_weekly_generation g USING (version)
        WHERE b.version=%s
        """,
        (version,),
    ).fetchone()
    if row is None:
        return None
    from market_data_foundation.storage.tdx_stock_weekly_proof import (
        persistent_namespace,
    )

    if not row["original"] or not persistent_namespace(cur, memo):
        return False
    return table, version, row["publication_key"]


def matches(receipt, certificate):
    if not receipt or not certificate:
        return False
    table, version, issued = receipt
    _, _, candidate, _, publisher = certificate
    return candidate == version and issued == _key(table, version, publisher)
