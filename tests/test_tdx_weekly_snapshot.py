"""Weekly context reads share the exact data transaction and retain ownership."""

from datetime import UTC, date, datetime, timedelta

from market_data_foundation.storage.tdx_p0 import PgStore
from market_data_foundation.storage.tdx_stock_weekly_derived import StockWeeklyProjector


def test_directory_and_calendar_use_the_builders_connection_without_closing_it():
    monday = date(2026, 11, 16)
    connection = object()
    calls = []

    def forbidden():
        raise AssertionError("a second connection escaped the builder snapshot")

    class ContextStore(PgStore):
        def trading_calendar(self, *, as_of, start, end):
            with self.connector() as conn:
                assert conn is connection
                calls.append("calendar")
                return {
                    start + timedelta(days=i): i < 5
                    for i in range((end - start).days + 1)
                }

        def universe(self, **_params):
            with self.connector() as conn:
                assert conn is connection
                calls.append("directory")
                return dict(snapshot_id="isolated-snapshot", details={})

    store = ContextStore(forbidden)
    context = StockWeeklyProjector(store)._context(
        monday,
        datetime(2026, 11, 21, tzinfo=UTC),
        None,
        with_members=True,
        connection=connection,
    )
    assert context[0]["snapshot_id"] == "isolated-snapshot"
    assert calls == ["calendar", "directory"]
    assert store.connector is forbidden
