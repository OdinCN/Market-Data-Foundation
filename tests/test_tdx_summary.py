"""Default holdings reuse an exact published head; historical cutoffs bypass it."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import Event

import pytest

from market_data_foundation.storage.tdx_p0 import PgStore


class Store(PgStore):
    def __init__(self):
        self.head = (1, datetime(2026, 1, 1, tzinfo=UTC))
        self.snapshot = "roster-1"
        self.computations = 0
        self.started = Event()
        self.release = Event()
        self.release.set()
        super().__init__(self.connection)

    @contextmanager
    def connection(self):
        yield self

    def execute(self, *_):
        return self

    def fetchone(self):
        return self.head

    def universe(self, **_):
        return dict(snapshot_id=self.snapshot)

    def _summary(self, as_of, *, snapshot=None):
        self.computations += 1
        self.started.set()
        assert self.release.wait(5)
        return dict(as_of=as_of, markets=[dict(rows=self.head[0])])


def test_summary_retains_cutoff_and_refreshes_for_publication_or_roster():
    store = Store()
    first = store.summary()
    assert store.summary() == first
    assert store.computations == 1
    store.head = (2, store.head[1])  # another writer can share a publication clock
    second = store.summary()
    assert second["markets"][0]["rows"] == 2
    assert store.computations == 2
    store.snapshot = "roster-2"
    store.summary()
    assert store.computations == 3
    historic = datetime(2020, 1, 1, tzinfo=UTC)
    assert store.summary(as_of=historic)["as_of"] == historic
    assert store.computations == 4
    assert store.summary()["as_of"] != historic
    assert store.computations == 4


def test_parallel_summary_requests_share_one_computation():
    store = Store()
    store.release.clear()
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(store.summary)
        assert store.started.wait(5)
        second = executor.submit(store.summary)
        store.release.set()
        assert first.result() == second.result()
    assert store.computations == 1


def test_a_failed_head_check_never_reuses_previously_verified_summary():
    store = Store()
    store.summary()

    def unavailable(*_):
        raise TimeoutError("isolated_head_read_failure")

    store.execute = unavailable
    with pytest.raises(TimeoutError):
        store.summary()
    assert store.computations == 1


def test_scoped_summary_keeps_publication_revision_and_lifecycle_guards():
    from market_data_foundation.storage.tdx_p0 import summary_statement

    query = summary_statement()
    assert query.count("m.snapshot_id=%(snapshot)s") == 2
    assert query.count("p.available_at<=%(cutoff)s") >= 2
    assert "successor.available_at<=%(cutoff)s" in query
    assert "cp.available_at<=%(cutoff)s" in query
    assert "b.old_value_changed_at DESC" in query
    assert "DISTINCT ON (b.trading_day,b.market,b.instrument)" in query
    assert "COUNT(DISTINCT" not in query.upper()
    for bound in ("listing_date", "delist_date"):
        assert query.count(f"m.evidence->>'{bound}'") == 2
    # This is the regression: no materialized member CTE / per-bar OR test.
    assert "members AS MATERIALIZED" not in query
    assert "IS NULL OR" not in query
    domain = __import__("pathlib").Path("db/tdx_daily/001_current.sql").read_text()
    assert "BETWEEN DATE '1990-01-01' AND DATE '2100-12-31'" in domain


def test_scoped_summary_filters_batches_after_per_member_reduction():
    from market_data_foundation.storage.tdx_p0 import summary_statement

    current = summary_statement().split("), archived AS (")[0]
    assert "b.market=m.market AND b.instrument=m.instrument" in current
    reduced, publication = current.split("GROUP BY b.value_source,b.batch_id")
    assert "min(b.trading_day)" in reduced and "max(b.trading_day)" in reduced
    assert "max(b.source_observed_at)" in reduced
    assert "(p.source,p.batch_id)=(g.value_source,g.batch_id)" in publication
    assert "p.available_at<=%(cutoff)s" in publication


@pytest.mark.postgres_integration
def test_scoped_summary_resolves_visible_batches_and_revisions_by_day():
    """A batch may span ineligible dates or share its ID with a later source."""
    import os

    import psycopg

    from market_data_foundation.storage.tdx_p0 import summary_statement

    dsn = os.getenv("MDF_TDX_SUMMARY_TEST_DSN")
    if not dsn:
        pytest.skip("requires a disposable local PostgreSQL cluster")
    with psycopg.connect(dsn) as db:
        assert db.execute("SELECT inet_server_addr() IS NULL").fetchone() == (True,)
        db.execute("""
            CREATE TEMP TABLE p0_members (
                market int, instrument text, snapshot_id text, evidence jsonb
            );
            CREATE TEMP TABLE p0_visible_batch_publications (
                source text, batch_id text, available_at date
            );
            CREATE TEMP TABLE bars_daily_current (
                market int, instrument text, trading_day date, value_source text,
                batch_id text, source_observed_at date
            );
            CREATE TEMP TABLE bars_daily_corrections (
                market int, instrument text, trading_day date, old_source text,
                old_batch_id text, source text, batch_id text,
                old_source_observed_at date, old_value_changed_at date
            );
            INSERT INTO p0_members VALUES
                (0,'000001','r','{"listing_date":"2026-01-05","delist_date":"2026-01-09"}'),
                (0,'000002','r','{}'), (0,'000003','other','{}');
            INSERT INTO p0_visible_batch_publications VALUES
                ('first','shared','2026-01-10'),('second','shared','2026-01-12');
            INSERT INTO bars_daily_current VALUES
                (0,'000001','2026-01-02','first','shared','2026-01-20'),
                (0,'000001','2026-01-05','first','shared','2026-01-05'),
                (0,'000001','2026-01-06','first','shared','2026-01-06'),
                (0,'000001','2026-01-07','second','shared','2026-01-11'),
                (0,'000001','2026-01-08','second','shared','2026-01-12'),
                (0,'000001','2026-01-09','first','shared','2026-01-20'),
                (0,'000002','2026-01-06','first','shared','2026-01-06'),
                (0,'000003','2026-01-01','first','shared','2026-01-20');
            INSERT INTO bars_daily_corrections VALUES
                (0,'000001','2026-01-07','first','shared','second','shared',
                 '2026-01-07','2026-01-10');
            """)
        sql = summary_statement().replace("mdf_tdx_daily.", "pg_temp.")

        def run(day):
            return db.execute(
                sql, dict(snapshot="r", cutoff=datetime(2026, 1, day).date())
            ).fetchall()

        def jan(day):
            return datetime(2026, 1, day).date()

        assert run(9) == []
        assert run(10) == run(11) == [(0, 4, 2, jan(5), jan(7), jan(10), jan(7))]
        assert run(12) == [(0, 5, 2, jan(5), jan(8), jan(10), jan(12))]
