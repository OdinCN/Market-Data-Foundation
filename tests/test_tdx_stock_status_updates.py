"""Offline, digest-bound deltas through the existing stock week consumers."""

import json
from datetime import date, datetime, timedelta
from hashlib import sha256

import pytest

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.historical.tdx_stock_exchange_status import (
    FORMAT,
    load_exchange_status,
)
from market_data_foundation.historical.tdx_stock_status_updates import (
    active_events,
    apply_status_batch,
)
from market_data_foundation.historical.tdx_stock_weekly_daily import (
    confirmed_no_trade,
    stock_expected_sessions,
)
from market_data_foundation.storage.tdx_stock_weekly_proof import PublishedStatus

KEY = (0, "000999")
FIRST = date(2020, 1, 6)
DAY = FIRST + timedelta(days=7)
SESSIONS = [FIRST + timedelta(days=i) for i in (*range(5), *range(7, 12))]
AT = datetime.fromisoformat("2020-01-20T17:00:00+08:00")
TICK = timedelta(microseconds=1)
BASE = json.dumps(
    dict(
        format=FORMAT,
        available_at=(AT - timedelta(days=1)).isoformat(),
        suspensions=[],
        delisted=[],
    ),
    indent=2,
).encode()
SOURCES = {"notice": b"synthetic observation"}
PROOF = dict(
    path="notice",
    url="https://exchange.example/event",
    received_at=(AT - 3 * TICK).isoformat(),
    sha256=sha256(SOURCES["notice"]).hexdigest(),
)


def change(**fields):
    return (
        dict(
            action="add",
            kind="full_day",
            market=KEY[0],
            instrument=KEY[1],
            day=str(DAY),
            reason="synthetic disclosure",
            evidence=PROOF,
            available_at=(AT - 2 * TICK).isoformat(),
        )
        | fields
    )


def apply(raw=BASE, **opts):
    return apply_status_batch(
        raw,
        **(
            dict(
                expected_sha256=sha256(raw).hexdigest(),
                batch_id="one",
                published_at=AT,
                changes=[change()],
                sessions=SESSIONS,
                sources=SOURCES,
            )
            | opts
        ),
    )


def read(raw, when=AT):
    return active_events(raw, expected_sha256=sha256(raw).hexdigest(), as_of=when)


@pytest.fixture
def bind(tmp_path, monkeypatch):
    def attach(raw):
        path = tmp_path / "published"
        path.write_bytes(raw)
        monkeypatch.setenv("MDF_TDX_STOCK_STATUS_FILE", str(path))
        monkeypatch.setenv("MDF_TDX_STOCK_STATUS_SHA256", sha256(raw).hexdigest())

    return attach


def test_history_visibility_provenance_and_replay(bind):
    one = apply()
    assert one.affected_weeks == ((*KEY, DAY),)
    assert one.differences == (
        dict(
            market=0,
            instrument=KEY[1],
            day=str(DAY),
            before="unconfirmed",
            after="full_day",
        ),
    )
    assert json.loads(one.raw)["base"].encode() == BASE
    assert not read(one.raw, AT - TICK)
    (event,) = read(one.raw)
    assert event["evidence"] == PROOF
    assert event["available_at"] == (AT - 2 * TICK).isoformat()
    assert event["visible_at"] == AT.isoformat()
    again = apply(one.raw)
    assert again.raw == one.raw and not again.differences and not again.affected_weeks
    assert apply(one.raw, batch_id="empty", changes=[]).raw == one.raw
    assert apply().raw == one.raw
    correction = change(
        action="correct", previous=event["event_id"], day=str(DAY + timedelta(days=1))
    )
    two = apply(one.raw, batch_id="two", published_at=AT + TICK, changes=[correction])
    assert two.affected_weeks == one.affected_weeks
    assert [r["day"] for r in two.differences] == ["2020-01-13", "2020-01-14"]
    (revised,) = read(two.raw, AT + TICK)
    withdrawal = change(
        action="withdraw", previous=revised["event_id"], day=revised["day"]
    )
    three = apply(
        two.raw, batch_id="three", published_at=AT + 2 * TICK, changes=[withdrawal]
    )
    assert three.affected_weeks == one.affected_weeks
    assert not read(three.raw, AT + 2 * TICK)
    assert apply(three.raw).raw == three.raw
    bind(three.raw)
    for when, raw, days in (
        (AT + 2 * TICK, three.raw, []),
        (AT - TICK, BASE, []),
        (AT + TICK, two.raw, ["2020-01-14"]),
        (AT, one.raw, [str(DAY)]),
    ):
        status = load_exchange_status(when)
        assert status.sha256 == sha256(raw).hexdigest()
        assert [e["start"] for e in status.suspensions(KEY, DAY, SESSIONS[-1])] == days
    bind(one.raw)
    assert load_exchange_status(AT + 2 * TICK).suspensions(KEY, DAY, DAY)


@pytest.mark.parametrize("kind", ["partial", "resume"])
def test_intraday_or_resumption_never_implies_full_day(bind, kind):
    version = apply(changes=[change(kind=kind)])
    assert not version.affected_weeks
    assert read(version.raw)[0]["kind"] == kind
    bind(version.raw)
    assert not load_exchange_status(AT).suspensions(KEY, DAY, DAY)


def test_trades_and_prior_week_publication_untouched(bind):
    bind(BASE)
    status = load_exchange_status(AT - TICK)
    sessions = SESSIONS[:5]
    prior = PublishedStatus.bind(
        dict(snapshot_id="test", members=[], details={}),
        dict(
            snapshot_id="test", sessions=list(map(str, sessions)), pending_sessions=[]
        ),
        status,
        sessions,
        AT - TICK,
    )
    version = apply()
    bind(version.raw)
    assert prior.current(sessions, AT)
    halts = load_exchange_status(AT).suspensions(KEY, DAY, DAY)
    assert confirmed_no_trade([DAY], [], halts, cutoff=AT) == {DAY}
    for field in ("volume", "amount"):
        assert not confirmed_no_trade(
            [DAY], [{"trading_day": DAY, field: 1}], halts, cutoff=AT
        )


def test_delisting_boundary_and_correction_use_actual_sessions_only(bind):
    ending = change(kind="delisted", day="2020-01-10")
    one = apply(changes=[ending])
    assert one.affected_weeks == ((*KEY, FIRST), (*KEY, DAY))
    assert len(one.differences) == 6
    (record,) = read(one.raw)
    next_session = dict(
        ending, action="correct", day="2020-01-13", previous=record["event_id"]
    )
    two = apply(one.raw, batch_id="two", published_at=AT + TICK, changes=[next_session])
    assert two.affected_weeks == ((*KEY, FIRST),)
    assert [row["day"] for row in two.differences] == ["2020-01-10"]
    bind(two.raw)
    evidence = dict(listing_date="2019-01-01", valid_through="2020-01-17")
    for when, n in ((AT - TICK, 10), (AT, 4), (AT + TICK, 5)):
        facts = load_exchange_status(when)
        listing = facts.lifecycle(KEY, evidence)
        assert stock_expected_sessions(SESSIONS, listing) == tuple(SESSIONS[:n])
    assert facts.lifecycle(KEY, evidence, [dict(trading_day=DAY, amount=1)]) is evidence


@pytest.mark.parametrize(
    "opts",
    [
        dict(sources={"notice": b"wrong"}),
        dict(sources={}),
        dict(expected_sha256="0" * 64),
        dict(changes=[change(extras=[dict(PROOF, received_at=AT.isoformat())])]),
        dict(changes=[change(available_at=(AT + TICK).isoformat())]),
        dict(changes=[change(evidence=dict(PROOF, received_at=AT.isoformat()))]),
        dict(changes=[change(evidence=dict(PROOF, url="file:///not-a-source"))]),
        dict(changes=[change(kind="unknown")]),
        dict(changes=[change(action="withdraw", previous="0" * 64)]),
        dict(changes=[change(action="correct")]),
        dict(changes=[change(), change(kind="resume")]),
        dict(changes=[change(day="2020-01-11")]),
        dict(changes=[change(day="2020-01-23")]),
        dict(changes=[change(instrument="other")]),
        dict(changes=[change(reason=" ")]),
        dict(changes=[change(market=False)]),
        dict(published_at=AT.replace(tzinfo=None)),
    ],
)
def test_invalid_updates_fail_closed(opts):
    with pytest.raises(ContractError):
        apply(**opts)


def test_stale_revisions_and_ambiguous_replays_are_rejected(bind):
    one = apply()
    (event,) = read(one.raw)
    for opts in (
        dict(changes=[change(kind="partial")]),
        dict(
            batch_id="two",
            published_at=AT + TICK,
            changes=[
                change(
                    action="correct", instrument="000998", previous=event["event_id"]
                )
            ],
        ),
        dict(batch_id="two", published_at=AT + TICK, changes=[change()]),
        dict(
            batch_id="two",
            published_at=AT + TICK,
            changes=[
                change(action="withdraw", day="2020-01-14", previous=event["event_id"])
            ],
        ),
    ):
        with pytest.raises(ContractError):
            apply(one.raw, **opts)
    tampered = json.loads(one.raw)
    tampered["batches"][0]["parent"] = "f" * 64
    bind(json.dumps(tampered).encode())
    with pytest.raises(ContractError):
        load_exchange_status(AT)


def test_only_material_week_needs_rechecking_at_the_publication_edge(bind):
    def receipt(status, sessions, when):
        return PublishedStatus.bind(
            dict(snapshot_id="test", members=[], details={}),
            dict(
                snapshot_id="test",
                sessions=list(map(str, sessions)),
                pending_sessions=[],
            ),
            status,
            sessions,
            when,
        )

    one = apply()
    bind(one.raw)
    before = load_exchange_status(AT - TICK)
    assert before.sha256 == sha256(BASE).hexdigest()
    assert not before.suspensions(KEY, DAY, DAY)
    here, other = SESSIONS[5:], SESSIONS[:5]
    old = receipt(before, here, AT - TICK)
    assert old.current(here, AT - TICK) and not old.current(here, AT)
    assert receipt(before, other, AT - TICK).current(other, AT)
    published = receipt(load_exchange_status(AT), here, AT)
    (record,) = read(one.raw)
    later = apply(
        one.raw,
        batch_id="withdraw",
        published_at=AT + TICK,
        changes=[change(action="withdraw", previous=record["event_id"])],
    )
    bind(later.raw)
    assert published.current(here, AT) and not published.current(here, AT + TICK)
    assert old.current(here, AT + TICK)


def test_replay_checks_original_bytes_and_observations_are_not_mutable():
    one = apply()
    with pytest.raises(ContractError):
        apply(one.raw, sources={"notice": b"changed"})
    (external,) = read(one.raw)
    external["evidence"]["sha256"] = "0" * 64
    assert read(one.raw)[0]["evidence"] == PROOF
    with pytest.raises(ContractError):
        read(b"{}")
    assert read(one.raw, AT - timedelta(days=3)) == ()


def test_evidence_only_correction_keeps_affected_scope_empty(bind):
    one = apply()
    (record,) = read(one.raw)
    amendment = change(
        action="correct",
        previous=record["event_id"],
        evidence=dict(PROOF, url="https://exchange.example/replacement"),
    )
    two = apply(one.raw, batch_id="second", published_at=AT + TICK, changes=[amendment])
    assert one.sha256 != two.sha256 and not two.differences and not two.affected_weeks
    bind(two.raw)
    assert load_exchange_status(AT).visibility_key(SESSIONS) == load_exchange_status(
        AT + TICK
    ).visibility_key(SESSIONS)


def _shifted_week(bind, monkeypatch, week, listing, bars=(), *, more=()):
    """One retained publication and a visible correction, no database."""
    from unittest.mock import MagicMock

    from market_data_foundation.storage import tdx_stock_weekly_derived as derived

    ending = change(kind="delisted", day="2020-01-10")
    first = apply(changes=[ending])
    (record,) = read(first.raw)
    corrected = dict(
        ending, action="correct", day="2020-01-13", previous=record["event_id"]
    )
    revised = apply(
        first.raw,
        batch_id="two",
        published_at=AT + TICK,
        changes=[corrected, *more],
    )
    bind(revised.raw)
    days = [d for d in SESSIONS if week <= d < week + timedelta(days=7)]
    scope = dict(snapshot_id="same", sessions=list(map(str, days)), pending_sessions=[])
    members = [
        dict(
            market=0,
            instrument=code,
            evidence=dict(listing_date=listed, valid_through="2020-01-17"),
        )
        for code, listed in ((KEY[1], listing), ("000998", "2019-01-01"))
    ]
    snapshot = dict(snapshot_id="same", details={}, members=members)
    previous = load_exchange_status(AT)
    binding = PublishedStatus.bind(snapshot, scope, previous, days, AT)
    assert binding.facts and not binding.current(days, AT + TICK)
    prior = dict(
        version="original",
        scope=scope,
        source_cutoff=AT,
        exchange_binding=binding._asdict(),
    )
    projector = derived.StockWeeklyProjector(MagicMock())
    monkeypatch.setattr(projector, "_generation", lambda *a, **kw: prior)
    monkeypatch.setattr(projector, "_daily_inputs", lambda *a: bars)
    cur = MagicMock()

    def select(when, *, pinned):
        return projector._selected_generation(
            cur.connection,
            cur,
            week,
            when,
            (scope, snapshot, days, set()),
            allow_roster_reuse=not pinned,
            memo={},
        )

    return prior, snapshot, select


@pytest.mark.parametrize(
    "listing,affected",
    [
        ("2019-01-01", FIRST),
        ("2020-01-10", DAY),
        ("2020-01-13", None),
    ],
)
@pytest.mark.parametrize("week", [FIRST, DAY])
@pytest.mark.parametrize("trade", [None, "volume", "amount"])
def test_endpoint_correction_only_invalidates_changed_eligibility(
    bind, monkeypatch, week, listing, affected, trade
):
    bars = []
    if trade:
        bars.append(
            dict(
                market=0,
                instrument=KEY[1],
                trading_day=max(d for d in SESSIONS if d < week + timedelta(days=7)),
                volume=int(trade == "volume"),
                amount=int(trade == "amount"),
            )
        )
    prior, _, select = _shifted_week(bind, monkeypatch, week, listing, bars)
    for pinned in (True, False):
        assert select(AT, pinned=pinned) is prior
        expected = None if not trade and week == affected else prior
        assert select(AT + TICK, pinned=pinned) is expected
        assert select(AT, pinned=pinned) is prior


@pytest.mark.parametrize(
    "unsafe", ["sha256", "facts", "roster", "listing", "ambiguous", "incomplete"]
)
def test_endpoint_reuse_rejects_uncertain_inputs(bind, monkeypatch, unsafe):
    bars = []
    prior, snapshot, select = _shifted_week(bind, monkeypatch, DAY, "2019-01-01", bars)
    assert select(AT + TICK, pinned=True) is prior
    if unsafe == "listing":
        snapshot["members"][0]["evidence"]["listing_date"] = "2020-01-10"
    elif unsafe in ("ambiguous", "incomplete"):
        row = dict(market=0, instrument=KEY[1], trading_day=DAY, volume=0, amount=0)
        if unsafe == "ambiguous":
            bars.extend([row, row])
        else:
            bars.append(dict(row, amount=None))
    else:
        prior["exchange_binding"][unsafe] = "0" * 64
    for pinned in (True, False):
        assert select(AT + TICK, pinned=pinned) is None


def test_endpoint_reuse_cannot_disguise_halt_revision_or_lost_origin(bind, monkeypatch):
    from market_data_foundation.storage import tdx_stock_weekly_proof as proof

    _, _, select = _shifted_week(
        bind, monkeypatch, DAY, "2019-01-01", more=[change(instrument="000998")]
    )
    assert select(AT + TICK, pinned=True) is None
    prior, _, select = _shifted_week(bind, monkeypatch, DAY, "2019-01-01")
    assert select(AT + TICK, pinned=False) is prior
    monkeypatch.setattr(proof, "matching_origin", lambda *a, **kw: False)
    assert select(AT + TICK, pinned=False) is None


def test_bound_publication_is_local_and_preserves_file_binding(bind, monkeypatch):
    from market_data_foundation.storage.tdx_stock_status_ingest import bind_stock_status

    bind(BASE)
    original = sha256(BASE).hexdigest()
    monkeypatch.setenv("MDF_TDX_STOCK_STATUS_SHA256", original.upper())
    update = apply()
    with bind_stock_status(update.raw, expected_sha256=update.sha256.upper()):
        assert load_exchange_status(AT - TICK).sha256 == original
        assert load_exchange_status(AT).suspensions(KEY, DAY, DAY)
        with bind_stock_status(BASE, expected_sha256=original):
            assert not load_exchange_status(AT).suspensions(KEY, DAY, DAY)
        assert load_exchange_status(AT).sha256 == update.sha256
    assert load_exchange_status(AT).sha256 == original
    with pytest.raises(ContractError, match="digest"):
        with bind_stock_status(update.raw, expected_sha256=original):
            pytest.fail("bad binding accepted")


def test_product_reconnect_resumes_exact_receipt_without_republishing(
    tmp_path, monkeypatch
):
    """Simulate lost week two reply after COMMIT; no real database used."""
    from unittest.mock import MagicMock

    from market_data_foundation.storage import tdx_stock_status_ingest as ingest
    from market_data_foundation.storage.tdx_p0 import PgStore

    store = PgStore(connector=MagicMock())
    conn = store.connector.return_value.__enter__.return_value
    cur = conn.cursor.return_value.__enter__.return_value
    cur.execute.return_value.fetchone.return_value = {"now": AT}
    cur.execute.return_value.fetchall.return_value = [
        {"week_start": day} for day in (FIRST - timedelta(days=7), FIRST, DAY)
    ]
    monkeypatch.setattr(ingest, "persistent_namespace", lambda *_: ("private",))
    projector = ingest.StockWeeklyProjector
    touched = []
    scope = {"snapshot_id": "one"}

    def context(self, week, *args, **kwargs):
        return scope, None, (week,), ()

    def selected(self, conn, cur, week, stamp, context, *, memo, **kwargs):
        if load_exchange_status(stamp).suspensions(KEY, week, week):
            memo["status_change"] = True
            return None
        return dict(scope=scope, version="old", exchange_binding={"original": True})

    def refresh(self, week, *, source_cutoff):
        touched.append(week)
        version = ingest._version(
            [ingest.FAMILY, str(week), scope, source_cutoff.isoformat()]
        )
        if week == DAY:
            conn.execute.return_value.fetchone.return_value = (
                scope,
                source_cutoff,
                load_exchange_status(source_cutoff).sha256,
            )
            raise ConnectionError("reply lost")
        return dict(
            version=version,
            scope=scope,
            source_cutoff=source_cutoff,
            published_at=source_cutoff + TICK,
        )

    seal = MagicMock(return_value=(AT + 2 * TICK, AT + 3 * TICK))
    monkeypatch.setattr(projector, "_context", context)
    monkeypatch.setattr(projector, "_selected_generation", selected)
    monkeypatch.setattr(projector, "refresh", refresh)
    monkeypatch.setattr(ingest.tdx_kline_visibility, "seal", seal)
    batch = dict(
        directory=tmp_path,
        raw=BASE,
        expected_sha256=sha256(BASE).hexdigest(),
        batch_id="reconnect",
        changes=[change(day=str(FIRST)), change()],
        sources=SOURCES,
        sessions=SESSIONS,
    )
    with pytest.raises(ConnectionError):
        store.publish_stock_status(**batch)
    pending = json.loads((tmp_path / "journal.json").read_bytes())
    assert pending["pending"] == "reconnect"
    assert pending["head"] == batch["expected_sha256"]
    assert set(pending["batches"]["reconnect"]["results"]) == {str(FIRST)}
    with pytest.raises(ContractError):
        store.publish_stock_status(**(batch | {"batch_id": "skip"}))
    with pytest.raises(ContractError):
        store.publish_stock_status(**(batch | {"changes": [change()]}))
    result = store.publish_stock_status(**batch)
    assert result["replayed"] and list(result["weeks"]) == [str(FIRST), str(DAY)]
    assert result["weeks"][str(DAY)]["published_at"] == AT + 2 * TICK
    assert result["published_at"] == AT
    assert (tmp_path / (PROOF["sha256"] + ".source")).read_bytes() == SOURCES["notice"]
    assert store.publish_stock_status(**batch) == result
    assert touched == [FIRST, DAY]
    seal.assert_called_once()
    with pytest.raises(ContractError):
        store.publish_stock_status(**(batch | {"sources": {"notice": b"changed"}}))


@pytest.fixture
def publish(tmp_path, monkeypatch):
    """New store per call; real journal and files, synthetic clock and no weeks."""
    from unittest.mock import MagicMock

    from market_data_foundation.storage import tdx_stock_status_ingest as ingest
    from market_data_foundation.storage.tdx_p0 import PgStore

    monkeypatch.setattr(ingest, "persistent_namespace", lambda *_: ("private",))

    def call(now=AT, raw=BASE, **kwargs):
        store = PgStore(connector=MagicMock())
        conn = store.connector.return_value.__enter__.return_value
        cur = conn.cursor.return_value.__enter__.return_value
        cur.execute.return_value.fetchone.return_value = {"now": now}
        cur.execute.return_value.fetchall.return_value = []
        args = dict(
            directory=tmp_path,
            raw=raw,
            expected_sha256=sha256(raw).hexdigest(),
            batch_id="one",
            changes=[change()],
            sources=SOURCES,
            sessions=SESSIONS,
        )
        return store.publish_stock_status(**(args | kwargs))

    return call


@pytest.mark.parametrize("suffix", [".source", ".json"])
@pytest.mark.parametrize("fault", ["short", "corrupt"])
def test_incomplete_bytes_never_published(
    tmp_path, publish, monkeypatch, suffix, fault
):
    from market_data_foundation.storage import tdx_stock_status_ingest as ingest

    create = ingest.NamedTemporaryFile

    def stage(**kwargs):
        file = create(**kwargs)
        write = file.write

        def broken(raw):
            if (raw == SOURCES["notice"]) == (suffix == ".source"):
                raw = raw[:-1] if fault == "short" else raw[:-1] + b"!"
            return write(raw)

        file.write = broken
        return file

    journal = tmp_path / "journal.json"
    with monkeypatch.context() as patch:
        patch.setattr(ingest, "NamedTemporaryFile", stage)
        with pytest.raises(ContractError, match="stream_conflict"):
            publish()
    pending = json.loads(journal.read_bytes())
    entry = pending["batches"]["one"]
    assert pending["pending"] == "one" and pending["head"] == sha256(BASE).hexdigest()
    name = entry["sha256"] if suffix == ".json" else PROOF["sha256"]
    assert not (tmp_path / (name + suffix)).exists()
    with pytest.raises(ContractError):
        publish(AT + TICK, batch_id="two")
    receipt = publish(AT + TICK)
    assert receipt["replayed"] and receipt["published_at"] == AT
    assert receipt["sha256"] == entry["sha256"]
    done = json.loads(journal.read_bytes())
    assert done["pending"] is None and done["batches"]["one"] == entry
    assert publish(AT + 2 * TICK) == receipt


@pytest.mark.parametrize("suffix", [".source", ".json"])
def test_conflicting_retained_file_is_never_replaced(
    tmp_path, publish, monkeypatch, suffix
):
    from market_data_foundation.storage import tdx_stock_status_ingest as ingest

    link = ingest.os.link
    conflicts = []

    def compete(stage, target):
        if target.suffix == suffix:
            target.write_bytes(b"legacy fragment")
            conflicts.append(target)
        link(stage, target)

    with monkeypatch.context() as patch:
        patch.setattr(ingest.os, "link", compete)
        with pytest.raises(ContractError, match="stream_conflict"):
            publish()
    (path,) = conflicts
    with pytest.raises(ContractError, match="stream_conflict"):
        publish(AT + TICK)
    assert path.read_bytes() == b"legacy fragment"
    assert json.loads((tmp_path / "journal.json").read_bytes())["pending"] == "one"


@pytest.mark.parametrize("kind", ["notice", "annex", "history"])
@pytest.mark.parametrize("missing", [False, True])
def test_completed_replay_requires_retained_files(tmp_path, publish, kind, missing):
    sources = dict(SOURCES, annex=b"supplement")
    annex = dict(PROOF, path="annex", sha256=sha256(sources["annex"]).hexdigest())
    args = dict(sources=sources, changes=[change(extras=[annex])])
    receipt = publish(**args)
    assert publish(AT + TICK, **args) == dict(receipt, replayed=True)
    with pytest.raises(ContractError):
        publish(AT + TICK, changes=args["changes"], sources=dict(sources, annex=b"x"))

    path = receipt["path"]
    if kind != "history":
        path = tmp_path / (sha256(sources[kind]).hexdigest() + ".source")
    if missing:
        path.unlink()
    else:
        path.write_bytes(b"corrupt")
    journal = (tmp_path / "journal.json").read_bytes()
    with pytest.raises(ContractError, match="stream_conflict"):
        publish(AT + TICK, **args)
    assert (tmp_path / "journal.json").read_bytes() == journal
    assert not path.exists() if missing else path.read_bytes() == b"corrupt"


def test_replay_checks_local_prefix_only(publish):
    one = publish()
    args = dict(
        batch_id="two",
        raw=one["path"].read_bytes(),
        changes=[change(instrument="000998")],
    )
    two = publish(AT + TICK, **args)
    original = two["path"].read_bytes()
    two["path"].unlink()
    assert publish(AT + TICK) == dict(one, replayed=True)
    two["path"].write_bytes(original)
    one["path"].unlink()
    with pytest.raises(ContractError, match="stream_conflict"):
        publish(AT + 2 * TICK, **args)


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("proof", ["history", "shared", "annex"])
def test_next_batch_requires_complete_local_prefix(
    tmp_path, publish, monkeypatch, pending, proof
):
    from market_data_foundation.storage import tdx_stock_status_ingest as ingest

    sources = dict(SOURCES, annex=b"attachment")
    annex = dict(PROOF, path="annex", sha256=sha256(sources["annex"]).hexdigest())
    one = publish(sources=sources, changes=[change(extras=[annex])])
    two = publish(
        AT + TICK,
        raw=one["path"].read_bytes(),
        batch_id="two",
        changes=[change(instrument="000998", evidence=annex)],
        sources=sources,
    )
    # The child supplies the first batch's notice again. It must not repair
    # or mask its ancestor, even if interrupted before its own first write.
    args = dict(
        raw=two["path"].read_bytes(),
        batch_id="three",
        changes=[change(instrument="000997")],
    )
    if pending:

        def interrupt(*args):
            raise InterruptedError

        with monkeypatch.context() as patch:
            patch.setattr(ingest, "_retain", interrupt)
            with pytest.raises(InterruptedError):
                publish(AT + 2 * TICK, **args)

    target = {
        "history": one["path"],
        "shared": tmp_path / (PROOF["sha256"] + ".source"),
        "annex": tmp_path / (annex["sha256"] + ".source"),
    }[proof]
    original = target.read_bytes()
    if proof == "annex":
        target.write_bytes(original[:-1] + b"!")
    else:
        target.unlink()

    def snapshot():
        return {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    before = snapshot()
    with monkeypatch.context() as patch:
        patch.setattr(
            ingest, "_plan", lambda *_: pytest.fail("planned on broken prefix")
        )
        with pytest.raises(ContractError, match="stream_conflict"):
            publish(AT + 3 * TICK, **args)
    assert snapshot() == before

    target.write_bytes(original)
    result = publish(AT + 4 * TICK, **args)
    assert result["published_at"] == AT + (2 if pending else 4) * TICK
    assert publish(AT + 5 * TICK, **args) == dict(result, replayed=True)


def test_local_stream_accepts_external_history(publish):
    external = apply()
    notice = b"local notice"
    proof = dict(PROOF, sha256=sha256(notice).hexdigest())
    args = dict(
        raw=external.raw,
        batch_id="local",
        changes=[change(instrument="000998", evidence=proof)],
        sources={"notice": notice},
    )
    first = publish(AT + TICK, **args)
    assert publish(AT + 2 * TICK, **args) == dict(first, replayed=True)
    second = publish(
        AT + 3 * TICK,
        raw=first["path"].read_bytes(),
        batch_id="next",
        changes=[change(instrument="000997", evidence=proof)],
        sources={"notice": notice},
    )
    assert not second["replayed"]


def test_local_journal_gap_is_not_an_external_base(tmp_path, publish):
    first = publish()
    second = publish(
        AT + TICK,
        raw=first["path"].read_bytes(),
        batch_id="two",
        changes=[change(instrument="000998")],
    )
    third = dict(
        raw=second["path"].read_bytes(),
        batch_id="three",
        changes=[change(instrument="000997")],
    )
    receipt = publish(AT + 2 * TICK, **third)
    child = dict(
        raw=receipt["path"].read_bytes(),
        batch_id="four",
        changes=[change(instrument="000996")],
    )

    journal = tmp_path / "journal.json"
    original = journal.read_bytes()
    incomplete = json.loads(original)
    del incomplete["batches"]["two"]
    journal.write_text(json.dumps(incomplete))
    broken = journal.read_bytes()
    # A later gap cannot invalidate a sound, earlier receipt. But the first
    # registration proves the missing middle batch is local, not external.
    assert publish(AT + 3 * TICK) == dict(first, replayed=True)
    for args in (third, child):
        with pytest.raises(ContractError, match="stream_conflict"):
            publish(AT + 3 * TICK, **args)
        assert journal.read_bytes() == broken

    journal.write_bytes(original)
    assert publish(AT + 4 * TICK, **third) == dict(receipt, replayed=True)
    assert not publish(AT + 5 * TICK, **child)["replayed"]
