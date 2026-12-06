"""Historical replay summaries from an explicitly supplied canonical snapshot.

These are publications, never live jobs. No collector or runtime is imported.
The host owns transaction consistency, transport admission and the clock.
"""

import json
from datetime import UTC, datetime

from market_data_foundation.canonical.kernel import CanonicalKernel
from market_data_foundation.canonical.model import Decision, digest, instant, require
from market_data_foundation.historical.etf_kline_contract import DEFINITION as ETF_DAILY
from market_data_foundation.historical.fund_roster_contract import (
    DEFINITION as ETF_LIST,
)
from market_data_foundation.historical.index_kline_contract import (
    DEFINITION as INDEX_DAILY,
)

DEFINITIONS = {
    "etf-list": ETF_LIST.key,
    "etf-daily": ETF_DAILY.key,
    "index-daily": INDEX_DAILY.key,
}


class PublishedExecutions:
    def __init__(self, ledger, *, clock=lambda: datetime.now(UTC)):
        self.ledger, self.clock = ledger, clock

    def executions(self, asset, *, as_of=None):
        require(asset in DEFINITIONS, "tdx_execution_asset")
        cutoff = self.clock() if as_of is None else as_of
        instant(cutoff)
        kernel = CanonicalKernel(self.ledger, self.clock)
        segments = []
        prefix = "tdx_index" if asset == "index-daily" else "tdx_etf"
        for version in self.ledger.versions_for_definition(DEFINITIONS[asset]):
            require(version.definition == DEFINITIONS[asset], "tdx_execution_asset")
            if not kernel.eligible(version, cutoff):
                continue
            content = self.ledger.get_content(version.key)
            require(
                content is not None and digest(content) == version.content_digest,
                prefix + "_content_missing",
            )
            data = json.loads(content)
            if data.get("provenance", {}).get("mode") == "live":
                continue
            rows = data["rows"]
            record = dict(
                request_id=version.run.identity,
                version=version.identity,
                created_at=version.frozen_at,
                rows=len(rows),
                sdk=data["sdk"],
                state="COMPLETE",
                origin="offline_retained_replay",
                provider_requests=0,
            )
            if asset == "index-daily":
                record.update(
                    raw_sha256=data["raw_sha256"],
                    market=rows[0]["market"],
                    instrument=rows[0]["instrument"],
                    first=rows[0]["trading_day"],
                    last=rows[-1]["trading_day"],
                )
                order = (version.identity,)
            else:
                # Match the retained ETF reader's original publication time;
                # RESTORE makes it eligible again without rewriting that time.
                publications = [
                    p.usable_at
                    for p in self.ledger.publications_for_version(version.key)
                    if p.usable_at <= cutoff and p.request.decision == Decision.PUBLISH
                ]
                require(bool(publications), "tdx_etf_publication_missing")
                available = min(publications)
                record.update(
                    available_at=available,
                    market=rows[0]["market"] if asset == "etf-daily" else None,
                    instrument=rows[0]["instrument"] if asset == "etf-daily" else None,
                    provenance=data["provenance"],
                )
                order = (available, version.identity)
            segments.append((order, record))
        return [record for _, record in sorted(segments, key=lambda item: item[0])]
