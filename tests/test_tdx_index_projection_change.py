"""Projection tokens separate physical commits from declared availability."""

from datetime import UTC, datetime, timedelta

import pytest

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.storage.tdx_index_projection_change import snapshot
from tests.test_tdx_daily_publication_change import Connection

AT = datetime(2026, 12, 13, tzinfo=UTC)
SCHEMA = "mdf_p3_canonical_kernel_r1_index_projection_token"


def event(identity, when, action="publish"):
    return dict(
        event_id="publication:" + identity,
        publication_id=identity,
        source_version="same-version",
        route="canonical",
        decision=action,
        visible_at=when,
        commit_at=when,
    )


def test_delayed_projection_commit_and_same_version_lifecycle_keep_old_tokens():
    conn = Connection([event("original", AT)])
    original = snapshot(conn, SCHEMA, AT)
    conn.rows.append(event("withdraw", AT + timedelta(seconds=2), "withdraw"))
    assert snapshot(conn, SCHEMA, AT + timedelta(seconds=1)) == original
    changed = snapshot(conn, SCHEMA, AT + timedelta(seconds=2))
    assert changed["change_token"] != original["change_token"]
    conn.rows.append(event("restore", AT + timedelta(seconds=3), "restore"))
    restored = snapshot(conn, SCHEMA, AT + timedelta(seconds=3))
    assert restored["change_token"] != changed["change_token"]
    assert not restored["complete"]
    assert {row["source_version"] for row in restored["events"]} == {"same-version"}


def test_unknown_physical_projection_commit_never_becomes_a_usable_token():
    row = event("unknown", AT)
    row["commit_at"] = None
    with pytest.raises(ContractError, match="index_projection_commit_unknown"):
        snapshot(Connection([row]), SCHEMA, AT)
