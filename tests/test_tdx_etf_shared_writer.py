"""The shared adapter requires existing ownership rather than acquiring it."""

from types import SimpleNamespace

import pytest

from market_data_foundation.canonical.model import ContractError
from market_data_foundation.storage.tdx_daily_publication_change import (
    DEFINITIONS,
    DailyPublicationTracker,
)
from market_data_foundation.web.tdx_etf_shared_writer import SharedEtfOwnership

SCHEMA = "mdf_p3_canonical_kernel_r1_tdx_live_existing"


class Owner:
    closed = False
    autocommit = True

    def __init__(self, owned):
        self.owned = owned
        self.statements = []

    def execute(self, statement, params):
        self.statements.append((statement, params))
        return SimpleNamespace(fetchone=lambda: (self.owned,))


def test_shared_owner_fences_after_lock_loss_without_acquiring_a_lock():
    owner = Owner(True)
    ownership = SharedEtfOwnership(owner, lambda: None, SCHEMA)
    assert ownership.eligible()
    owner.owned = False
    assert ownership.eligible() is False
    with pytest.raises(ContractError, match="shared_owner_required"):
        with ownership.scope():
            pytest.fail("a lost owner cannot open a ledger")
    assert all("pg_try_advisory_lock" not in text for text, _ in owner.statements)


@pytest.mark.parametrize("failure", ["unowned", "closed", "transactional"])
def test_shared_binding_rejects_unqualified_owner(failure):
    owner = Owner(failure != "unowned")
    if failure == "closed":
        owner.closed = True
    elif failure == "transactional":
        owner.autocommit = False
    with pytest.raises(ContractError, match="shared_owner_required"):
        SharedEtfOwnership(owner, lambda: None, SCHEMA)


def test_etf_only_tracker_keeps_unbound_index_branch_unchanged():
    tracker = DailyPublicationTracker(families=("etf",))
    publication = SimpleNamespace(request=SimpleNamespace(version="original"))
    for family, definition in DEFINITIONS.items():
        ledger = SimpleNamespace(
            get=lambda _key, definition=definition: SimpleNamespace(
                definition=definition
            )
        )
        assert tracker.family(ledger, publication) == (
            "etf" if family == "etf" else None
        )
