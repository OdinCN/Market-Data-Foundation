"""Synthetic funds and temporal publications; no retained business data."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

from market_data_foundation.historical.fund_roster import FundRosterReader

FIRST = datetime(2026, 5, 11, 9, tzinfo=UTC)
REVISED = FIRST + timedelta(hours=1)
TICK = timedelta(microseconds=1)
ID = "series:csi:009999"
SOURCE = {
    "source_url": "https://fixture.invalid/disclosure",
    "announced_on": "2026-05-01",
}


def member(code, kind="ETF", **extra):
    return dict(
        market=1,
        instrument=code,
        security_id="synthetic-quote:" + code,
        name="样本基金" + code,
        fund_type=kind,
        category=kind,
        access_scope="listed",
        **extra,
    )


def target(code="009999", identity=ID):
    return dict(target_type="指数", code=code, name="样本跟踪指数", index_id=identity)


class Store:
    def __init__(self):
        self.calls = []
        self.rows = [
            member(
                "519990",
                management_style=["被动"],
                limit_20pct=True,
                tracking_method="direct",
                tracking_target=target(),
                subtype_available_at=REVISED,
                subtype_evidence=[SOURCE],
            ),
            member(
                "519991",
                management_style=["主动"],
                tracking_target=None,
                performance_benchmark="样本指数收益率 × 80%",
                classification_available_at=REVISED,
                strategy_disclosures=[SOURCE],
            ),
            member(
                "519992",
                "LOF",
                management_style=["指数增强"],
                tracking_method="direct",
                tracking_target=target(),
                subtype_available_at=REVISED,
                subtype_evidence=[SOURCE],
            ),
            member("519993", "不动产基金（REITs）"),
            member("519994", None),
            # Explicitly synthetic: this does not establish a real closed fund.
            member("519995", "封闭式基金"),
        ]
        self.members = [
            dict(
                official_id=ID,
                official_code="009999",
                official_name="样本官方指数",
                codes=["999999"],
                source_official_ids=["series:sse:009999"],
            )
        ]

    def funds(self, cutoff, fixed):
        self.calls.append(("funds", cutoff, fixed))
        if (
            cutoff < FIRST
            or fixed not in (None, "fund-a", "fund-b")
            or fixed == "fund-b"
            and cutoff < REVISED
        ):
            return None, [], "members_at"
        rows = deepcopy(self.rows)
        if cutoff < REVISED or fixed == "fund-a":
            for row in rows:
                for key in (
                    "management_style",
                    "tracking_target",
                    "performance_benchmark",
                    "subtype_available_at",
                    "classification_available_at",
                    "subtype_evidence",
                    "strategy_disclosures",
                ):
                    row.pop(key, None)
        version = fixed or ("fund-b" if cutoff >= REVISED else "fund-a")
        return (
            dict(
                version=version, available_at=FIRST if version == "fund-a" else REVISED
            ),
            rows,
            "classified_members_at",
        )

    def indices(self, cutoff, fixed):
        self.calls.append(("indices", cutoff, fixed))
        if fixed == "none" or cutoff < REVISED:
            return None, []
        return fixed or "index-b", deepcopy(self.members)

    def detail(self, cutoff, fixed, row):
        self.calls.append(("detail", cutoff, fixed, row["fund_id"]))
        return dict(
            tdx_reference_evidence=[
                dict(provider="tdx", source_url=SOURCE["source_url"])
            ],
            turnaround_evidence=dict(status="yes", available_at=REVISED.isoformat())
            if cutoff >= REVISED
            else None,
        )


def reader(store=None):
    return FundRosterReader(store or Store(), clock=lambda: REVISED)
