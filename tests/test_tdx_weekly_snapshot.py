"""Weekly context reads share the exact data transaction and retain ownership."""

from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock

from market_data_foundation.storage.tdx_p0 import PgStore
from market_data_foundation.storage.tdx_stock_weekly_derived import StockWeeklyProjector


def test_directory_and_calendar_use_the_builders_connection_without_closing_it():
    monday = date(2026, 11, 16)
    sunday = monday + timedelta(days=6)
    cutoff = datetime(2026, 11, 21, tzinfo=UTC)
    schema = "mdf_tdx_p0_test_0123456789ab"
    connection = Mock()
    connection.transaction.return_value = nullcontext()
    connection.execute.return_value.fetchall.return_value = [
        (2026, [monday], {"source": "sse_annual_notice"})
    ]

    def forbidden():
        raise AssertionError("a second connection escaped the builder snapshot")

    class ContextStore(PgStore):
        def universe(self, *, snapshot_id, as_of, day, with_members):
            with self.connector() as conn:
                assert conn is connection
                assert (snapshot_id, as_of, day, with_members) == (
                    None,
                    cutoff,
                    sunday - timedelta(days=2),
                    True,
                )
                return dict(snapshot_id="isolated-snapshot", details={})

    store = ContextStore(forbidden, calendar_schema=schema)
    context = StockWeeklyProjector(store)._context(
        monday, cutoff, None, with_members=True, connection=connection
    )
    assert context[0]["snapshot_id"] == "isolated-snapshot"
    assert context[0]["sessions"] == [
        "2026-11-17",
        "2026-11-18",
        "2026-11-19",
        "2026-11-20",
    ]
    (query, params), _ = connection.execute.call_args
    assert f"FROM {schema}.p0_trading_calendar" in query
    assert params == (monday.year, sunday.year + 1, cutoff)
    connection.execute.assert_called_once()
    connection.close.assert_not_called()
    assert store.connector is forbidden
