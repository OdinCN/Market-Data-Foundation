"""Read-only HTTP access to the isolated TDX company-action replay."""

import re
from datetime import datetime

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import JSONResponse
from psycopg.pq import TransactionStatus

from market_data_foundation.historical.tdx_p0_roster import a_share
from market_data_foundation.storage.tdx_corporate_actions import MARKETS, query_retained

_STOCK_ID = re.compile(r"stock:(sh|sz|bj)([0-9]{6})")
_VERSION = re.compile(r"tdx-gbbq-(?:v0087|v100)-[0-9a-f]{64}")


def corporate_actions_router(read_connection, schema):
    """Opt-in assembly for the archive reader. No live source is available."""
    router = APIRouter()

    @router.get("/api/r5/tdx/corporate-actions/query", response_class=JSONResponse)
    def query(
        security_id: str, as_of: str | None = None, version: str | None = None
    ) -> Response:
        identity = _STOCK_ID.fullmatch(security_id)
        if identity is None or not a_share(MARKETS.index(identity[1]), identity[2]):
            raise HTTPException(400, "invalid_security_identity")
        if version is not None and _VERSION.fullmatch(version) is None:
            raise HTTPException(400, "invalid_version")
        cutoff = None
        if as_of is not None:
            try:
                cutoff = datetime.fromisoformat(as_of)
            except ValueError:
                raise HTTPException(400, "invalid_as_of") from None
            if cutoff.tzinfo is None:
                raise HTTPException(400, "invalid_as_of")

        with read_connection() as connection:
            if connection.info.transaction_status != TransactionStatus.IDLE:
                raise RuntimeError(
                    "tdx_corporate_action_reader_requires_idle_connection"
                )
            with connection.transaction():
                connection.execute("SET TRANSACTION READ ONLY")
                if cutoff is None:
                    cutoff = connection.execute(
                        "SELECT transaction_timestamp()"
                    ).fetchone()[0]
                body = query_retained(connection, schema, security_id, cutoff, version)
        # PostgreSQL has already encoded the JSON with the retained numeric literals.
        return Response(content=body, media_type="application/json")

    return router
