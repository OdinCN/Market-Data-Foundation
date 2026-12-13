from datetime import UTC, date, datetime, timedelta

from market_data_foundation.storage.tdx_stock_weekly_derived import _stock_rows


def test_known_zero_trade_placeholders_shrink_605255_ohlc_only():
    start = date(2026, 11, 16)
    sessions = tuple(start + timedelta(days=n) for n in range(5))
    cutoff = datetime(2026, 11, 21, tzinfo=UTC)
    snapshot = {
        "members": [
            {
                "market": 1,
                "instrument": "605255",
                "evidence": {"listing_date": "2020-01-01"},
            }
        ],
        "details": {
            "suspensions": [
                {
                    "market": 1,
                    "instrument": "605255",
                    "start": "2026-11-16",
                    "end": "2026-11-18",
                    "available_at": "2026-11-18T08:00:00+00:00",
                }
            ]
        },
    }
    values = [(73820,) * 4 + (0, 0)] * 3 + [
        (66440, 69980, 66440, 66440, 11950, 79793368000),
        (59800, 59800, 59800, 59800, 1412, 8443760000),
    ]
    fields = ("open", "high", "low", "close", "volume", "amount")
    rows = [
        dict(market=1, instrument="605255", trading_day=day, **dict(zip(fields, point)))
        for day, point in zip(sessions, values, strict=True)
    ]
    expected = (66440, 69980, 59800, 59800, 13362, 88237128000)

    (result,) = _stock_rows(
        snapshot,
        rows,
        week_start=start,
        sessions=sessions,
        pending=set(),
        cutoff=cutoff,
    )
    assert tuple(result[k] for k in fields) == expected
    assert result["observed_sessions"] == [day.isoformat() for day in sessions]
    assert result["priced_sessions"] == ["2026-11-19", "2026-11-20"]
    assert result["no_trade_sessions"] == ["2026-11-16", "2026-11-17", "2026-11-18"]
    assert result["missing_sessions"] == []
    assert result["is_complete"] is True
    assert result["membership_verified"] is False

    # A missing observation before the independent event is published is not a halt.
    (unresolved,) = _stock_rows(
        snapshot,
        rows[1:3],
        week_start=start,
        sessions=sessions,
        pending=set(sessions[3:]),
        cutoff=datetime(2026, 11, 18, 6, tzinfo=UTC),
    )
    assert unresolved["missing_sessions"] == ["2026-11-16"]
    assert unresolved["is_complete"] is False

    snapshot["members"][0]["evidence"] = {
        "listing_date": "2026-11-19",
        "valid_through": "2026-11-20",
    }
    (listed,) = _stock_rows(
        snapshot,
        rows[3:],
        week_start=start,
        sessions=sessions,
        pending=set(),
        cutoff=cutoff,
    )
    assert listed["missing_sessions"] == []
    assert listed["membership_verified"] is True
    assert listed["is_complete"] is True
