"""Deterministic delivery/consumer contract. The PG read path is tested separately."""

import json
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical import after_close as api
from market_data_foundation.historical import after_close_delivery as packets
from market_data_foundation.historical.after_close_pg import BENCHMARK, Reader

TH = date(2026, 12, 10)
FR = date(2026, 12, 11)
WED = date(2026, 12, 9)
PRIOR = date(2026, 12, 4)
CUTOFF = datetime(2026, 12, 14, 3, tzinfo=UTC)


class Fixture:
    # Deliberately a simple fixture, not a competing business or database reader.
    source_snapshot = "snapshot-1"
    status_binding = None

    def __init__(self):
        self.calls, self.calendar_exceptions, self.changes = [], {}, {}

    def calendar(self, start, end):
        return {
            d: self.calendar_exceptions.get(d, d.weekday() < 5)
            for k in range((end - start).days + 1)
            for d in [start + timedelta(k)]
        }

    def venue_days(self, dates):
        return {d: ({m: self.calendar(d, d)[d] for m in (0, 1, 2)}, {}) for d in dates}

    def segment(self, day):
        self.calls.append(day)
        return deepcopy(
            self.changes.get(
                day,
                dict(
                    header={"benchmark": {"close": str(day.day + 4)}},
                    rows={
                        "0:000001": {"close": day.day, "eligible": True},
                        "1:689000": {"close": None, "eligible": True, "expected": True},
                    },
                ),
            )
        )

    def check_binding(self):
        pass


@pytest.fixture
def inputs(monkeypatch):
    reader = Fixture()
    monkeypatch.setattr(api, "Reader", lambda *args: reader)
    monkeypatch.setattr(api, "snapshot", lambda conn: nullcontext())
    return reader


def test_one_cutoff_full_then_one_new_segment(inputs):
    parent = api.full(None, days=[TH], as_of=CUTOFF)
    assert inputs.calls == [PRIOR, WED, TH]
    assert parent["meta"]["anchors"][str(TH)]["previous_week"] == str(PRIOR)
    frozen = json.dumps(parent, sort_keys=True)
    inputs.calls.clear()
    delta = api.increment(None, parent, day=FR, as_of=CUTOFF)
    assert inputs.calls == [FR]
    assert delta["read_window"] == dict(
        reused=[str(PRIOR), str(WED), str(TH)], rechecked=[]
    )
    assert list(delta["segments"]) == [str(FR)]
    rebuilt = api.apply(json.loads(frozen), json.loads(json.dumps(delta)))
    full = api.full(None, days=[TH, FR], as_of=CUTOFF)
    assert rebuilt["id"] == full["id"]
    assert rebuilt["meta"] == full["meta"] and rebuilt["segments"] == full["segments"]
    assert api.apply(rebuilt, delta) == rebuilt
    assert json.dumps(parent, sort_keys=True) == frozen
    # The independently fetched target has no receipt for someone else's parent.
    with pytest.raises(ContractError, match="wrong_parent"):
        api.apply(full, delta)


def test_changed_cutoff_sparse_correction_withdrawal_and_eligibility(inputs):
    first = api.full(None, days=[TH], as_of=CUTOFF)
    # The price withdrawal keeps expected evidence. A changed qualification on a
    # different identity is not inferred from one disappeared observation.
    changed = deepcopy(first["segments"][str(TH)])
    changed["rows"]["0:000001"] = {
        "close": None,
        "eligible": True,
        "reason": "withdrawn",
    }
    changed["rows"]["1:689000"] = {"close": None, "eligible": None, "expected": None}
    inputs.changes[TH] = changed
    gone = deepcopy(first["segments"][str(WED)])
    del gone["rows"]["0:000001"]
    inputs.changes[WED] = gone
    corrected = deepcopy(first["segments"][str(PRIOR)])
    corrected["header"]["benchmark"]["close"] = "123.45"
    inputs.changes[PRIOR] = corrected
    inputs.calls.clear()
    cutoff = CUTOFF + timedelta(hours=1)
    delta = api.increment(None, first, day=FR, as_of=cutoff)
    assert inputs.calls == [PRIOR, WED, TH, FR]
    assert delta["read_window"]["rechecked"] == [str(PRIOR), str(WED), str(TH)]
    assert delta["segments"][str(WED)] == {"remove": ["0:000001"]}
    assert delta["segments"][str(PRIOR)] == {"header": corrected["header"]}
    assert "header" not in delta["segments"][str(TH)]
    new = api.apply(first, delta)
    assert new["id"] == api.full(None, days=[TH, FR], as_of=cutoff)["id"]
    assert first["segments"][str(TH)]["rows"]["0:000001"]["close"] == 10


@pytest.mark.parametrize("proof", ["different_source", "no_proof", "changed_status"])
def test_same_cutoff_alone_is_not_a_reuse_certificate(inputs, proof):
    first = api.full(None, days=[TH], as_of=CUTOFF)
    if proof == "changed_status":
        inputs.status_binding = "revised"
    else:
        inputs.source_snapshot = None if proof == "no_proof" else "snapshot-2"
    inputs.calls.clear()
    delta = api.increment(None, first, day=FR, as_of=CUTOFF)
    assert inputs.calls == [PRIOR, WED, TH, FR]
    assert list(delta["segments"]) == [str(FR)]


def test_wrong_base_missing_or_corrupt_fragment_is_atomic(inputs):
    first = api.full(None, days=[TH], as_of=CUTOFF)
    saved = deepcopy(first)
    delta = api.increment(None, first, day=FR, as_of=CUTOFF)
    other = api.full(None, days=[WED], as_of=CUTOFF)
    with pytest.raises(ContractError, match="wrong_parent"):
        api.apply(other, delta)
    broken = deepcopy(delta)
    del broken["segments"][str(FR)]
    with pytest.raises(ContractError, match="damaged"):
        api.apply(first, broken)
    # Even if transport reseals its incomplete operation list, target must match.
    broken["id"] = packets.digest({k: v for k, v in broken.items() if k != "id"})
    with pytest.raises(ContractError, match="missing_or_extra_endpoint"):
        api.apply(first, broken)
    part = deepcopy(delta)
    part["segments"][str(FR)]["upsert"]["0:000001"]["close"] = 0
    part["id"] = packets.digest({k: v for k, v in part.items() if k != "id"})
    with pytest.raises(ContractError, match="target_mismatch"):
        api.apply(first, part)
    damaged_parent = deepcopy(first)
    damaged_parent["segments"][str(TH)]["rows"].clear()
    with pytest.raises(ContractError, match="damaged"):
        api.apply(damaged_parent, delta)
    assert first == saved
    assert api.apply(first, delta)["id"] == delta["target"]


def test_closed_known_and_unknown_anchor_never_skipped(inputs):
    inputs.calendar_exceptions[WED] = None
    value = api.full(None, days=[TH], as_of=CUTOFF)
    an = value["meta"]["anchors"][str(TH)]
    assert an["previous"] is None
    assert an["previous_reason"] == "CALENDAR_UNKNOWN:2026-12-09"
    assert an["previous_week"] == "2026-12-04"
    # A known closed session is different from unknown.
    inputs.calendar_exceptions[WED] = False
    value = api.full(None, days=[TH], as_of=CUTOFF)
    assert value["meta"]["anchors"][str(TH)]["previous"] == "2026-12-08"


def test_same_day_refresh_and_gap_rejected(inputs):
    value = api.full(None, days=[WED], as_of=CUTOFF)
    changed = api.increment(None, value, day=WED, as_of=CUTOFF + timedelta(seconds=1))
    assert api.apply(value, changed)["meta"]["days"] == [str(WED)]
    with pytest.raises(ContractError, match="increment_gap"):
        api.increment(None, value, day=FR, as_of=CUTOFF)
    with pytest.raises(ContractError, match="older_cutoff"):
        api.increment(None, value, day=TH, as_of=CUTOFF - timedelta(seconds=1))
    with pytest.raises(ContractError, match="changed_scope"):
        api.increment(None, value, day=TH, as_of=CUTOFF, index_schema="other")


def test_datetime_range_is_not_publication_time(inputs):
    with pytest.raises(ContractError, match="not_after_session"):
        api.full(None, days=[TH], as_of=datetime(2026, 12, 10, 6, 59, 59, tzinfo=UTC))
    assert api.full(None, days=[TH], as_of=datetime(2026, 12, 10, 7, tzinfo=UTC))
    with pytest.raises(ContractError, match="cutoff"):
        api.full(None, days=[TH], as_of=datetime(2026, 12, 10, 7))


def benchmark_reader():
    r = Reader.__new__(Reader)
    r.conn, r.as_of, r.catalog_issue = None, CUTOFF, None
    r.selection = SimpleNamespace(
        routes=[dict(official_id="series:szse:399006", security_id=BENCHMARK)],
        snapshot="directory",
        coverage="cover",
        official_catalog=False,
        read_filters=lambda: {"cutoff": CUTOFF},
    )
    bar = dict(
        security_id=BENCHMARK,
        official_id="series:szse:399006",
        is_complete=None,
        slot=TH,
        source_date=TH,
        close=Decimal("2345.671"),
        units="TDX_STANDARD_INDEX_POINTS_LOTS_CNY",
        source_version="v",
        release_id="r",
        source_run="run",
        evidence_sha256="a" * 64,
        identity_snapshot="proof",
        identity_verified_at=CUTOFF,
        observed_at=CUTOFF,
        source_available_at=CUTOFF,
        available_at=CUTOFF,
    )

    def read(conn, args):
        assert args["start"] == args["end"] == TH
        assert args["security_ids"] == [BENCHMARK] and args["cutoff"] == CUTOFF
        return SimpleNamespace(total=1, rows=[bar])

    r.index = SimpleNamespace(store=SimpleNamespace(read=read))
    return r, bar


@pytest.mark.parametrize(
    "field,value,state",
    [
        ("units", "opaque", "UNVERIFIED_UNITS"),
        ("observed_at", None, "UNCONFIRMED_CLOSE"),
        ("observed_at", datetime(2026, 12, 10, 6, 15, tzinfo=UTC), "UNCONFIRMED_CLOSE"),
        ("identity_verified_at", None, "IDENTITY_UNVERIFIED"),
        ("is_complete", False, "UNCONFIRMED_CLOSE"),
    ],
)
def test_benchmark_missing_is_not_zero(field, value, state):
    r, bar = benchmark_reader()
    assert r.benchmark(TH)["close"] == "2345.671"
    bar[field] = value
    result = r.benchmark(TH)
    assert result["close"] is None and result["state"] == state


def test_shared_benchmark_route_is_not_a_guess():
    r, _ = benchmark_reader()
    r.selection.routes.append(dict(official_id="other", security_id=BENCHMARK))
    assert r.benchmark(TH)["state"] == "IDENTITY_UNVERIFIED"


def test_venue_disagreement_inside_anchor_path_is_not_a_common_endpoint(inputs):
    original = inputs.venue_days
    missed = date(2026, 12, 5)  # Saturday between Friday and the new week.

    def overridden(dates):
        states = original(dates)
        if missed in states:
            states[missed][0][2] = True
        return states

    inputs.venue_days = overridden
    result = api.full(None, days=[TH], as_of=CUTOFF)
    links = result["meta"]["anchors"][str(TH)]
    assert links["previous_week"] == str(PRIOR)  # Common schedule only.
    assert links["markets"]["0"]["previous_week"] == str(PRIOR)
    assert links["markets"]["2"]["previous_week"] is None
    assert (
        links["markets"]["2"]["previous_week_reason"]
        == "VENUE_CALENDAR_DISAGREES:2026-12-05"
    )
    assert links["markets"]["2"]["previous"] == str(WED)
