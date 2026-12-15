"""Actual MVCC boundaries for warm weekly notifications and reads (local PG18)."""

from datetime import UTC, date, datetime

import pytest

from market_data_foundation.storage.tdx_daily_pg import SQL_DIR
from market_data_foundation.storage.tdx_p0 import PgStore
from market_data_foundation.storage.tdx_stock_weekly_derived import StockWeeklyProjector
from tests.test_mdf_dot_weekly_refresh_postgres import (
    CORRECTED,
    SYMBOLS,
    TICK,
    WEEKS,
    publish,
    roster,
)
from tests.test_mdf_dot_weekly_refresh_postgres import isolated_store as isolated_store

pytestmark = pytest.mark.postgres_integration


def _proof(store, version):
    with store.connector() as conn:
        return conn.execute(
            """SELECT input_key FROM mdf_tdx_daily.stock_derived_weekly_proof
               WHERE version=%s""",
            (version,),
        ).fetchone()


def _drained(store):
    # The notifier always gets a new store, but the process is still warm.
    return PgStore(store.connector).refresh_derived_weeks()


def test_late_member_commit_calendar_and_withdrawal(isolated_store, monkeypatch):
    store = isolated_store
    weeks = WEEKS[:-1]  # five full weeks, one with a later simulated delisting
    with store.connector() as conn:
        for filename in (
            "015_stock_weekly_proof.sql",
            "017_stock_weekly_publication_basis.sql",
        ):
            conn.execute((SQL_DIR / filename).read_text())
        conn.execute("CREATE TABLE unrelated_business_write (n integer)")
    roster(store, "original")
    publish(store, weeks)
    assert len(_drained(store)) == len(weeks)
    project = StockWeeklyProjector(store)
    original_at = datetime.now(UTC)
    original = {w: project.read(w, original_at) for w in weeks}
    assert all(page["total"] == len(SYMBOLS) for page in original.values())
    roster(store, "current")
    assert _drained(store) == _drained(store) == []

    # A new PgStore in the same process must not reinspect the entire history
    # because an unrelated table changed. Record all real selector calls.
    checked = []
    select = StockWeeklyProjector._selected_generation

    def track(self, conn, cur, week_start, *args, **kwargs):
        checked.append(week_start)
        return select(self, conn, cur, week_start, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(StockWeeklyProjector, "_selected_generation", track)
        with store.connector() as other:
            other.execute("INSERT INTO unrelated_business_write VALUES (1)")
        assert _drained(store) == []
    unrelated = checked.copy()

    # Withdraw only a replaceable comparison. GET may replay but cannot write
    # it back. A notifier must still repair it even if all hints were warm.
    version = original[weeks[0]]["version"]
    assert _proof(store, version)[0]
    with store.connector() as conn:
        assert (
            conn.execute(
                "DELETE FROM mdf_tdx_daily.stock_derived_weekly_proof WHERE version=%s",
                (version,),
            ).rowcount
            == 1
        )
    assert project.read(weeks[0], datetime.now(UTC)) == original[weeks[0]]
    assert _proof(store, version) is None
    assert _drained(store) == []
    assert _proof(store, version)[0]
    assert _drained(store) == []

    # Simulated repair of a visible roster row, without touching its header.
    # The older xid is still open while a larger xid commits on the SAME roster.
    # Neither count, max(xmin) nor directory ID witnesses the second commit.
    with store.connector() as late, late.transaction():
        earlier = late.execute(
            """UPDATE mdf_tdx_daily.p0_members
               SET evidence=evidence || jsonb_build_object('delist_date',%s::text)
               WHERE snapshot_id='current' AND instrument=%s
               RETURNING xmin::text""",
            (str(CORRECTED), SYMBOLS[-1]),
        ).fetchone()[0]
        with store.connector() as fast:
            later = fast.execute(
                """UPDATE mdf_tdx_daily.p0_members SET name='renamed'
                   WHERE snapshot_id='current' AND instrument=%s
               RETURNING xmin::text""",
                (SYMBOLS[0],),
            ).fetchone()[0]
        assert int(earlier) < int(later)
        assert _drained(store) == []
        held = datetime.now(UTC)
        assert project.read(CORRECTED, held) == original[CORRECTED]

    # The cutoff did not change; the reader's next MVCC snapshot did.
    assert project.read(CORRECTED, held) is None
    assert project.read(CORRECTED, datetime.now(UTC)) is None
    [change] = _drained(store)
    assert change["week_start"] == str(CORRECTED)
    published = change["projection"]["published_at"]
    assert project.read(CORRECTED, published - TICK) is None
    revised = project.read(CORRECTED, published)
    assert revised["version"] != original[CORRECTED]["version"]
    assert revised["total"] == len(SYMBOLS) - 1
    assert revised["rows"] == original[CORRECTED]["rows"][:-1]
    assert _drained(store) == []

    # A genuine calendar revision also invalidates just its own week.
    holiday = weeks[1]
    clock, changed = store.save_trading_calendar(
        2025, {date(2025, 1, 1), holiday}, {"source": "sse_annual_notice"}
    )
    assert changed and project.read(holiday, clock) is None
    assert project.read(CORRECTED, clock) == revised
    [change] = _drained(store)
    assert change["week_start"] == str(holiday)
    adjusted = project.read(holiday, change["projection"]["published_at"])
    assert adjusted["scope"]["sessions"] == original[holiday]["scope"]["sessions"][1:]
    assert {row["volume"] for row in adjusted["rows"]} == {40}
    assert _drained(store) == []
    assert {w: project.read(w, original_at) for w in weeks} == original
    with store.connector() as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM mdf_tdx_daily.stock_derived_weekly_generation"
            ).fetchone()[0]
            == len(weeks) + 2
        )
    assert not unrelated, "unrelated commit triggered historical weekly selection"
