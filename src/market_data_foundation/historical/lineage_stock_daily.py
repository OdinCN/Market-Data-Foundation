"""Bind one published daily value version to its retained native Type9 row."""

import json
import re
import struct
import zlib
from contextlib import nullcontext
from datetime import date

from psycopg.rows import dict_row

from market_data_foundation.canonical.model import ContractError, require
from market_data_foundation.historical.lineage_corrections import (
    _FIELDS,
    _bind,
    _receipt,
)
from market_data_foundation.historical.tdx_p0_contract import DATASET_ID
from market_data_foundation.historical.tdx_p0_jobs import MARKETS
from market_data_foundation.historical.tdx_p0_roster import a_share
from market_data_foundation.historical.tdx_roster_verification import receipt_time
from market_data_foundation.storage.tdx_daily_pg import ARCHIVE_SOURCE, PRIMARY_SOURCE
from market_data_foundation.storage.tdx_p0 import (
    PgStore,
    member_scope,
    visible_versions,
)
from market_data_foundation.storage.tdx_stock_archive_pg import archive_original

_PUBLICATION = """
    SELECT source,batch_id,available_at FROM mdf_tdx_daily.p0_visible_batch_publications
    WHERE available_at<=%(cutoff)s
      AND (batch_id=%(revision)s OR source || '/' || batch_id=%(revision)s)
    LIMIT 2
"""
_DETAIL = """
    SELECT r.*,v.value_digest FROM mdf_tdx_daily.source_refresh_batches r
    LEFT JOIN LATERAL (
        SELECT value_digest FROM mdf_tdx_daily.bars_daily_current
        WHERE (value_source,batch_id,market,instrument,trading_day,period,basis)=
          (r.source,r.batch_id,r.market,r.instrument,%(start)s,'1d','native_projection')
        UNION
        SELECT old_digest FROM mdf_tdx_daily.bars_daily_corrections
        WHERE (old_source,old_batch_id,market,instrument,trading_day,period,basis)=
          (r.source,r.batch_id,r.market,r.instrument,%(start)s,'1d','native_projection')
    ) v ON true
    WHERE (r.source,r.batch_id,r.market,r.instrument,r.period,r.basis)=
      (%(source)s,%(batch)s,%(market)s,%(instrument)s,'1d','native_projection')
"""


def _original(row, detail, roots):
    evidence = detail.get("evidence")
    if row["source"] == ARCHIVE_SOURCE:
        return archive_original(
            row=row,
            evidence=evidence,
            source=row["source"],
            batch_id=row["batch_id"],
            value_digest=detail.get("value_digest"),
            role="provider_response",
        )
    proof = evidence[0] if isinstance(evidence, list) and len(evidence) == 1 else {}
    proof = proof if isinstance(proof, dict) else {}
    sha = proof.get("line_sha256")
    original = dict(
        backend="local",
        locator=None,
        sha256=sha,
        role="provider_response",
        representation="tdx_receipt",
        record_binding="request_evidence_missing",
        selector=dict(
            source=row["source"],
            batch_id=row["batch_id"],
            value_digest=detail.get("value_digest"),
            request_index=proof.get("request_index"),
        ),
    )
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        return original
    if row["source"] != PRIMARY_SOURCE:
        original["record_binding"] = "provider_binding_not_supported"
        return original
    state, locator, raw = _receipt(row["batch_id"], sha, roots)
    original.update(locator=locator, record_binding=state)
    if raw is not None:
        try:
            require(
                row["received_at"]
                <= detail["last_confirmed_at"]
                <= detail["admitted_at"]
                <= row["available_at"],
                "stock_daily_receipt_clock",
            )
            require(
                row["trading_day"] in detail["confirmed_days"],
                "stock_daily_confirmed_day_missing",
            )
            # Reuse the correction adapter's identity, digest, native Type9 and
            # six-value checks with this single value version as its one side.
            selector = _bind(
                raw,
                proof,
                dict(row, role="value", value_digest=detail.get("value_digest")),
                row,
                dict(value_values=[row[k] for k in _FIELDS]),
            )
            selector["request"] = json.loads(raw)["request"]
        except ContractError as error:
            state = error.args[0]
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            struct.error,
            zlib.error,
        ):
            state = "original_format_invalid"
        else:
            state = "matched"
            original["selector"].update(selector)
        # record_lineage also gates hash verification on this explicit binding.
        original["record_binding"] = state
    return original


def lookup_stock_daily(
    conn, *, exchange, code, day, cutoff, revision=None, archive_roots=()
):
    """Read with PgStore's PIT rules in the caller's read-only transaction.

    A pin names the batch that supplied the value, never a later confirming
    batch. Its publication must be visible at cutoff; read that publication's
    instant to recover historical values without weakening the publication gate.
    """
    require(exchange in MARKETS.values(), "stock_exchange_invalid")
    market = next(m for m, name in MARKETS.items() if name == exchange)
    require(
        isinstance(code, str)
        and re.fullmatch(r"[0-9]{6}", code)
        and a_share(market, code),
        "instrument_invalid",
    )
    require(
        type(day) is date and date(1990, 1, 1) <= day <= date(2100, 12, 31),
        "day_invalid",
    )
    cutoff = receipt_time(cutoff)
    require(
        revision is None or isinstance(revision, str) and revision, "revision_invalid"
    )
    query_cutoff, pinned = cutoff, None
    with conn.cursor(row_factory=dict_row) as cursor:
        if revision is not None:
            publications = cursor.execute(
                _PUBLICATION, dict(cutoff=cutoff, revision=revision)
            ).fetchall()
            if not publications:
                return None
            require(len(publications) == 1, "stock_daily_revision_ambiguous")
            pinned = publications[0]
            query_cutoff = pinned["available_at"]
        roster = PgStore(lambda: nullcontext(conn)).universe(
            as_of=query_cutoff, day=day
        )
        params = dict(
            start=day,
            end=day,
            market=market,
            instrument=code,
            cutoff=query_cutoff,
            snapshot=(roster or {}).get("snapshot_id"),
        )
        scope = (
            "b.trading_day=%(start)s AND b.market=%(market)s "
            "AND b.instrument=%(instrument)s AND " + member_scope(roster is not None)
        )
        rows = cursor.execute(
            visible_versions(scope)
            + """ SELECT v.*,(
                SELECT count(DISTINCT (a.source,a.batch_id,a.open,a.high,a.low,
                                       a.close,a.volume,a.amount,a.received_at))
                FROM archived a
                WHERE a.value_order=(SELECT max(value_order) FROM archived)
              ) AS archive_choices FROM versions v LIMIT 2""",
            params,
        ).fetchall()
        if not rows:
            return None
        require(len(rows) == 1, "stock_daily_business_row_ambiguous")
        row = rows[0]
        require(row["archive_choices"] <= 1, "stock_daily_history_ambiguous")
        if pinned and (row["source"], row["batch_id"]) != (
            pinned["source"],
            pinned["batch_id"],
        ):
            return None
        details = cursor.execute(
            _DETAIL, dict(params, source=row["source"], batch=row["batch_id"])
        ).fetchall()
    detail = details[0] if len(details) == 1 else {}
    original = _original(row, detail, archive_roots)
    gaps = (
        [] if original["record_binding"] == "matched" else [original["record_binding"]]
    )
    if len(details) != 1:
        gaps.append("value_batch_evidence_missing_or_ambiguous")
    return dict(
        asset=DATASET_ID,
        key=dict(market=market, instrument=code, day=day, period="1d"),
        business_row={
            k: row[k] for k in ("market", "instrument", "trading_day", *_FIELDS)
        },
        revision=row["source"] + "/" + row["batch_id"],
        publication_id=dict(source=row["source"], batch_id=row["batch_id"]),
        batch_id=row["batch_id"],
        source=row["source"],
        roster_revision=params["snapshot"],
        observed_at=detail.get("last_confirmed_at"),
        received_at=row["received_at"],
        received_at_raw=original["selector"].get("receipt_received_at"),
        available_at=row["available_at"],
        source_event_time=None,
        value_digest=detail.get("value_digest"),
        batch_digest=detail.get("batch_digest"),
        request_evidence=detail.get("evidence"),
        units=dict(price="0.001 CNY", amount="0.001 CNY", volume="hand"),
        evidence_gaps=gaps,
        originals=[original],
    )
