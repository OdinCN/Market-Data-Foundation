"""Certificate eligibility is scoped to effective weekly inputs, never just an ID."""

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from market_data_foundation.storage import tdx_stock_weekly_proof as proof

WEEK = date(2025, 3, 3)
DAYS = tuple(WEEK + timedelta(days=i) for i in range(5))
S = [day.isoformat() for day in DAYS]
AT = datetime(2025, 3, 7, 11, tzinfo=UTC)


def member(instrument="000001", listing="2020-07-01", through=S[-1], end=None):
    return dict(
        market=0,
        instrument=instrument,
        name="prior",
        evidence=dict(listing_date=listing, valid_through=through, delist_date=end),
    )


def snapshot(id_="source"):
    return dict(
        snapshot_id=id_,
        available_at=AT,
        details={"suspensions": []},
        members=[member(), member("000002")],
    )


def scope(data, *, elapsed=5):
    return dict(
        snapshot_id=data["snapshot_id"], sessions=S, pending_sessions=S[elapsed:]
    )


def digest(data, elapsed=5, at=AT):
    return proof._week_facts(data, scope(data, elapsed=elapsed), None, DAYS, at)


def test_identity_only_rename_and_changes_outside_week_do_not_affect_key():
    source = digest(snapshot())
    data = snapshot("next")
    data["members"][0]["name"] = "renamed"
    data["members"][1]["evidence"]["delist_date"] = "2025-03-10"
    data["members"].extend(
        [
            member("000003", listing="2025-03-10", through="2025-03-14"),
            member("000004", end=S[0]),
        ]
    )
    data["members"].reverse()
    assert source and digest(data) == source


@pytest.mark.parametrize("change", ["listed", "exit", "episode", "removed", "new"])
def test_member_changes_are_effective_only_where_applicable(change):
    data = snapshot("next")
    if change == "listed":
        data["members"][0] = member(listing=S[1])
    elif change == "exit":
        data["members"][0] = member(end=S[2])
    elif change == "episode":
        data["members"][0] = member(listing="2021-07-01")
    elif change == "removed":
        data["members"].pop()
    else:
        data["members"].append(member("000003", listing=S[-1]))
    changed = digest(data)
    assert changed and changed != digest(snapshot())


def test_future_unknown_kept_not_promoted_or_dropped():
    data = snapshot("next")
    data["members"][0] = member(through=S[0])
    assert digest(data, 1) and digest(data, 1) != digest(snapshot(), 1)
    assert digest(data, 2) is None
    change = deepcopy(data)
    change["members"][0]["evidence"]["delist_date"] = S[3]
    assert digest(change, 1) != digest(data, 1)
    assert digest(data, 0) is None


@pytest.mark.parametrize("invalid", ["duplicate", "inverted", "absent", "unknown"])
def test_invalid_members_cannot_make_a_key(invalid):
    data = snapshot()
    if invalid == "duplicate":
        data["members"].append(member())
    elif invalid == "inverted":
        data["members"][0] = member(listing=S[-1], end=S[0])
    elif invalid == "absent":
        data["members"][0] = member(listing=None)
    else:
        data["members"][0] = member(through=S[2])
    assert digest(data) is None


def test_halt_visibility_and_withdrawal_are_part_of_the_key():
    data = snapshot()
    original = digest(data)
    event = dict(market=0, instrument="000001", start=S[0], end=S[-1], available_at=AT)
    data["details"]["suspensions"].append(event)
    assert digest(data, at=AT - timedelta(microseconds=1)) == original
    full = digest(data)
    assert full != original
    event["end"] = S[1]
    assert digest(data) not in (full, original)
    data["details"]["suspensions"].clear()
    assert digest(data) == original


@pytest.fixture
def database(monkeypatch):
    """Model only proof storage. Product PG tests cover visibility and real rows."""
    cur = MagicMock()
    ns = ("temporary", True)
    monkeypatch.setattr(proof, "_FACTS", proof.OrderedDict())
    monkeypatch.setattr(proof, "_CACHE", proof.OrderedDict())
    monkeypatch.setattr(proof, "proof_namespace", lambda *a: ns)
    monkeypatch.setattr(proof, "_members", lambda _, snapshot_id, memo: snapshot_id)
    monkeypatch.setattr(proof, "proof_rosters", lambda *a: "visible-headers")
    return cur


def publish(cur, *, bind=True):
    snap = snapshot()
    cur.execute.return_value.fetchone.return_value = {"daily_key": "stable"}
    proof.publication_status(
        cur,
        "version",
        None,
        DAYS,
        snapshot=snap,
        cutoff=AT,
        scope=scope(snap),
        calendar="trade",
        bind_default=bind,
    )
    version, origin, token, stamp = cur.execute.call_args.args[1]
    assert version == "version" and origin
    assert stamp == (AT if bind else None)
    cur.execute.return_value.fetchone.return_value = dict(
        origin=origin, input_key=token
    )
    return token


def lookup(cur, target, *, daily="stable", published=AT):
    proposal = dict(
        version="version",
        scope=scope(snapshot()),
        daily_key=daily,
        source_cutoff=AT,
        published_at=published,
    )
    return proof.certificate(
        cur, WEEK, proposal, scope(target), None, AT, {}, "trade", DAYS, snapshot=target
    )


def test_only_verified_or_default_publication_can_authorize_reuse(database):
    cur = database
    assert not publish(cur, bind=False)
    assert not proof.proven(cur, lookup(cur, snapshot("new")), {}, AT)
    assert publish(cur)
    assert proof.proven(cur, lookup(cur, snapshot("next")), {}, AT)
    changed = snapshot("listing")
    changed["members"].append(member("000003", listing=S[-1]))
    assert not proof.proven(cur, lookup(cur, changed), {}, AT)
    assert not proof.proven(
        cur, lookup(cur, snapshot("next2"), daily="amended"), {}, AT
    )


def test_strict_legacy_replay_stays_bound_to_source_publication(database):
    cur = database
    token = lookup(cur, snapshot("first"))
    memo = {}
    assert proof.proven(cur, token, memo, AT, verified=True)
    stored, stamp = memo["proof_updates"]["version"]
    assert stamp == AT
    proof._CACHE.clear()
    cur.execute.return_value.fetchone.return_value = {"input_key": stored}
    assert proof.proven(cur, lookup(cur, snapshot("next")), {}, AT)
    later = lookup(cur, snapshot("other"), published=AT + timedelta(seconds=1))
    assert not proof.proven(cur, later, {}, AT)


def test_same_id_new_lifecycle_does_not_match_publisher(database, monkeypatch):
    cur = database
    publish(cur)
    data = snapshot()

    def check():
        return proof.matching_origin(
            cur, "version", None, DAYS, {}, snapshot=data, cutoff=AT, scope=scope(data)
        )

    assert check()
    monkeypatch.setattr(proof, "_members", lambda *a: "amended")
    data["members"][0] = member(end=S[3])
    assert not check()


def test_withdrawn_storage_proof_cannot_be_resurrected_from_process(database):
    cur = database
    publish(cur)
    identity = lookup(cur, snapshot("next"))
    assert proof.proven(cur, identity, None, AT)
    cur.execute.return_value.fetchone.return_value = None
    assert not proof.proven(cur, identity, None, AT)
    memo = {}
    assert not proof.proven(cur, identity, memo, AT)
    assert "proof_updates" not in memo


def test_without_storage_only_strict_process_proof_can_be_reused(database, monkeypatch):
    cur = database
    monkeypatch.setattr(proof, "proof_namespace", lambda *a: ("local", False))
    identity = lookup(cur, snapshot("next"))
    assert not proof.proven(cur, identity, {}, AT)
    assert proof.proven(cur, identity, {}, AT, verified=True)
    assert proof.proven(cur, identity, {}, AT)
    assert not proof.proven(cur, lookup(cur, snapshot(), daily="new"), {}, AT)
