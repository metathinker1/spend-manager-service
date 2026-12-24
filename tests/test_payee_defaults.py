"""Tests for spend_manager.services.payee_defaults (payee-default-categories unit 1 FD §2, §3).

Each test builds its own small database so every initialization rule can be
seen in isolation. All data is invented.
"""

from __future__ import annotations

import sqlite3
from itertools import count

import pytest
from pydantic import ValidationError

from spend_manager.api.models import (
    InitializeApply,
    PayeeDefaultCreate,
    PayeeDefaultUpdate,
)
from spend_manager.db import payee_defaults as db
from spend_manager.db.schema import ensure_schema, open_db
from spend_manager.exceptions import EditValidationError, NotFoundError
from spend_manager.services import catalog
from spend_manager.services import payee_defaults as svc

FOOD, FUEL, HOME, OLD, PAY = 1, 2, 3, 4, 5


class Ledger:
    """A tiny Spend Manager database with helpers to add lines."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._ids = count(1)

    def txn(self, payee: str | None, category: int | None, date: str = "2026-01-01") -> int:
        txn_id = next(self._ids)
        self.conn.execute(
            "INSERT INTO spend_transaction (id, account_id, category_id, date, type,"
            " amount_cents, payee, is_split) VALUES (?, 1, ?, ?, 'withdrawal', -100, ?, 0)",
            (txn_id, category, date, payee),
        )
        return txn_id

    def split(self, payee: str, categories: list[int | None], date: str = "2026-01-01") -> int:
        txn_id = next(self._ids)
        self.conn.execute(
            "INSERT INTO spend_transaction (id, account_id, category_id, date, type,"
            " amount_cents, payee, is_split) VALUES (?, 1, NULL, ?, 'withdrawal', ?, ?, 1)",
            (txn_id, date, -100 * len(categories), payee),
        )
        for category in categories:
            self.conn.execute(
                "INSERT INTO transaction_split (spend_transaction_id, category_id, amount_cents)"
                " VALUES (?, ?, -100)",
                (txn_id, category),
            )
        return txn_id

    def lines(self, payee: str, category: int, n: int, date: str = "2026-01-01") -> None:
        for _ in range(n):
            self.txn(payee, category, date)


@pytest.fixture
def conn(tmp_path):
    connection = open_db(tmp_path / "sm.db")
    ensure_schema(connection)
    connection.row_factory = sqlite3.Row
    connection.execute("INSERT INTO account (id, name, type) VALUES (1, 'Checking', 'checking')")
    connection.executemany(
        "INSERT INTO category (id, name, type, is_hidden) VALUES (?, ?, ?, ?)",
        [
            (FOOD, "Food", "expense", 0),
            (FUEL, "Fuel", "expense", 0),
            (HOME, "Home", "expense", 0),
            (OLD, "Old", "expense", 1),
            (PAY, "Pay", "income", 0),
        ],
    )
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def ledger(conn):
    return Ledger(conn)


def proposals(conn) -> dict:
    return svc.compute_proposals(db.initialization_rows(conn))


def add_entry(conn, name: str, categories: list[int]) -> int:
    return svc.create_default(
        conn, PayeeDefaultCreate(display_name=name, category_ids=categories)
    ).id


# --- Initialization rules ------------------------------------------------------------


def test_most_common_category_for_payee_without_splits(conn, ledger):
    ledger.lines("COSTCO #12", FOOD, 3)
    ledger.lines("Costco #99", HOME, 1)

    p = proposals(conn)["costco"]

    assert p.category_ids == (FOOD,)
    assert p.categorized_line_count == 4
    assert p.has_splits is False


def test_minimum_three_categorized_lines(conn, ledger):
    ledger.lines("Two Times", FOOD, 2)
    ledger.txn("Two Times", None)  # uncategorized lines don't count
    ledger.lines("Three Times", FOOD, 3)

    assert set(proposals(conn)) == {"three times"}


def test_hidden_categories_are_ignored(conn, ledger):
    ledger.lines("Hardware", OLD, 5)
    ledger.lines("Hardware", HOME, 2)
    ledger.lines("Only Hidden", OLD, 4)

    p = proposals(conn)
    assert "hardware" not in p  # only 2 non-hidden lines
    ledger.txn("Hardware", HOME)
    p = proposals(conn)
    assert p["hardware"].category_ids == (HOME,)
    assert "only hidden" not in p


def test_tie_goes_to_most_recent(conn, ledger):
    ledger.lines("Mixed", FOOD, 2, date="2026-03-01")
    ledger.lines("Mixed", FUEL, 2, date="2026-02-01")
    assert proposals(conn)["mixed"].category_ids == (FOOD,)

    ledger.txn("Mixed", FUEL, date="2026-03-01")  # now Fuel leads 3:2
    assert proposals(conn)["mixed"].category_ids == (FUEL,)


def test_tie_on_same_date_goes_to_latest_line(conn, ledger):
    ledger.txn("Same Day", FUEL, "2026-01-01")
    ledger.txn("Same Day", FOOD, "2026-01-01")
    ledger.txn("Same Day", FOOD, "2025-01-01")
    ledger.txn("Same Day", FUEL, "2025-01-01")
    # Both have a line on 2026-01-01; Food's has the higher transaction id.
    assert proposals(conn)["same day"].category_ids == (FOOD,)


def test_union_for_payee_with_splits(conn, ledger):
    ledger.split("Target", [FOOD, HOME])
    ledger.split("Target", [FOOD, None])
    ledger.txn("Target", FUEL)  # non-split lines join the union (Q3 = A)
    ledger.txn("Target", OLD)  # hidden: left out

    p = proposals(conn)["target"]

    assert p.category_ids == (FOOD, FUEL, HOME)
    assert p.has_splits is True
    assert p.categorized_line_count == 4


def test_union_can_be_a_single_category(conn, ledger):
    ledger.split("Grocer", [FOOD, FOOD, FOOD])
    assert proposals(conn)["grocer"].category_ids == (FOOD,)


def test_split_payee_also_needs_three_lines(conn, ledger):
    ledger.split("Small Split", [FOOD, HOME])
    assert "small split" not in proposals(conn)


def test_income_and_transfer_categories_are_allowed(conn, ledger):
    ledger.lines("ACME Payroll", PAY, 3)
    assert proposals(conn)["acme payroll"].category_ids == (PAY,)


def test_display_name_is_most_used_spelling(conn, ledger):
    ledger.lines("AMAZON PRIME*A1", FOOD, 1, date="2026-01-01")
    ledger.lines("AMAZON PRIME*B2", FOOD, 1, date="2026-02-01")
    ledger.txn("Amazon Prime", None)
    ledger.txn("Amazon Prime", None)
    ledger.txn("AMAZON PRIME*C3", FOOD, date="2026-03-01")

    p = proposals(conn)["amazon prime"]

    assert p.display_name == "Amazon Prime"  # 2 transactions, uncategorized ones count
    assert p.categorized_line_count == 3


def test_display_name_tie_goes_to_most_recent(conn, ledger):
    ledger.txn("SHELL 1", FUEL, "2026-01-01")
    ledger.txn("Shell 2", FUEL, "2026-05-01")
    ledger.txn("SHELL 3", FUEL, "2026-02-01")
    assert proposals(conn)["shell"].display_name == "Shell 2"


def test_split_transaction_counts_once_for_display_name(conn, ledger):
    ledger.split("Big Store", [FOOD, HOME, FUEL])
    ledger.txn("BIG STORE", FOOD, "2025-01-01")
    ledger.txn("BIG STORE", FOOD, "2025-01-02")
    assert proposals(conn)["big store"].display_name == "BIG STORE"


def test_empty_keys_and_null_payees_are_ignored(conn, ledger):
    ledger.lines("12345", FOOD, 3)
    ledger.lines(None, FOOD, 3)
    assert proposals(conn) == {}


# --- Preview and apply -----------------------------------------------------------------


def test_preview_new_changed_unchanged(conn, ledger):
    ledger.lines("Alpha", FOOD, 3)
    ledger.lines("Beta", FUEL, 3)
    ledger.lines("Gamma", HOME, 3)
    add_entry(conn, "Beta", [FOOD])  # changed
    add_entry(conn, "Gamma", [HOME])  # unchanged
    manual = add_entry(conn, "Manual Payee", [FOOD])  # no proposal: never listed

    preview = svc.preview(conn)

    assert (preview.new_count, preview.changed_count, preview.unchanged_count) == (1, 1, 1)
    alpha, beta = preview.proposals
    assert (alpha.payee_key, alpha.status, alpha.entry_id) == ("alpha", "new", None)
    assert alpha.current_category_ids == []
    assert alpha.proposed_category_ids == [FOOD]
    assert (beta.payee_key, beta.status) == ("beta", "changed")
    assert beta.current_category_ids == [FOOD]
    assert beta.proposed_category_ids == [FUEL]
    assert manual not in {p.entry_id for p in preview.proposals}


def test_preview_orders_new_before_changed_then_by_name(conn, ledger):
    for name in ("zed", "Apple", "mango"):
        ledger.lines(name, FOOD, 3)
    add_entry(conn, "Apple", [FUEL])

    keys = [p.payee_key for p in svc.preview(conn).proposals]

    assert keys == ["mango", "zed", "apple"]


def test_apply_selected_keys_only(conn, ledger):
    ledger.lines("Alpha", FOOD, 3)
    ledger.lines("Beta", FUEL, 3)
    ledger.lines("Gamma", HOME, 3)
    beta = add_entry(conn, "beta", [FOOD])

    result = svc.apply(conn, InitializeApply(payee_keys=["alpha", "beta", "unknown", "alpha"]))

    assert (result.added, result.replaced, result.skipped) == (1, 1, 2)
    stored = {e.payee_key: e for e in svc.list_defaults(conn)}
    assert set(stored) == {"alpha", "beta"}  # gamma was not selected
    assert stored["alpha"].category_ids == [FOOD]
    assert stored["alpha"].display_name == "Alpha"
    assert stored["beta"].category_ids == [FUEL]
    assert stored["beta"].id == beta
    assert stored["beta"].display_name == "Beta"  # proposed display name


def test_apply_skips_unchanged_and_recomputes(conn, ledger):
    ledger.lines("Alpha", FOOD, 3)
    preview = svc.preview(conn)
    add_entry(conn, "Alpha", [FOOD])  # someone saved the same categories meanwhile

    result = svc.apply(conn, InitializeApply(payee_keys=[p.payee_key for p in preview.proposals]))

    assert (result.added, result.replaced, result.skipped) == (0, 0, 1)


def test_apply_is_atomic(conn, ledger, monkeypatch):
    ledger.lines("Alpha", FOOD, 3)
    ledger.lines("Beta", FUEL, 3)
    original = db.set_categories
    calls = []

    def failing(conn_, entry_id, ids):
        calls.append(entry_id)
        if len(calls) == 2:
            raise sqlite3.OperationalError("disk I/O error")
        original(conn_, entry_id, ids)

    monkeypatch.setattr(db, "set_categories", failing)
    with pytest.raises(sqlite3.OperationalError):
        svc.apply(conn, InitializeApply(payee_keys=["alpha", "beta"]))

    assert svc.list_defaults(conn) == []


def test_apply_needs_at_least_one_key():
    with pytest.raises(ValidationError):
        InitializeApply(payee_keys=[])


# --- Manual entries ---------------------------------------------------------------------


def test_create_list_update_delete(conn):
    created = svc.create_default(
        conn, PayeeDefaultCreate(display_name="  SHELL OIL 123  ", category_ids=[FUEL, FUEL])
    )
    assert created.payee_key == "shell oil"
    assert created.display_name == "SHELL OIL 123"
    assert created.category_ids == [FUEL]

    updated = svc.update_default(conn, created.id, PayeeDefaultUpdate(category_ids=[HOME, FOOD]))
    assert updated.category_ids == [FOOD, HOME]
    assert updated.payee_key == "shell oil"

    cleared = svc.update_default(conn, created.id, PayeeDefaultUpdate(category_ids=[]))
    assert cleared.category_ids == []

    svc.delete_default(conn, created.id)
    assert svc.list_defaults(conn) == []


def test_list_is_sorted_by_display_name_ignoring_case(conn):
    for name in ("banana", "Apple", "cherry"):
        add_entry(conn, name, [])
    assert [e.display_name for e in svc.list_defaults(conn)] == ["Apple", "banana", "cherry"]


def test_create_refuses_empty_key(conn):
    with pytest.raises(EditValidationError, match="no letters to match on"):
        add_entry(conn, "#1234", [FOOD])


def test_create_refuses_duplicate_key(conn):
    add_entry(conn, "COSTCO #1", [FOOD])
    with pytest.raises(
        EditValidationError, match=r"Payee 'COSTCO #1' already has defaults \(key 'costco'\)"
    ):
        add_entry(conn, "Costco", [HOME])


def test_unknown_and_hidden_categories_are_refused(conn):
    with pytest.raises(EditValidationError, match="Unknown category id"):
        add_entry(conn, "Shop", [FOOD, 99])
    with pytest.raises(EditValidationError, match="Hidden categories cannot be defaults: Old"):
        add_entry(conn, "Shop", [OLD])
    assert svc.list_defaults(conn) == []


def test_update_may_keep_a_hidden_category_already_stored(conn):
    entry = add_entry(conn, "Shop", [HOME])
    conn.execute("UPDATE category SET is_hidden = 1 WHERE id = ?", (HOME,))

    kept = svc.update_default(conn, entry, PayeeDefaultUpdate(category_ids=[HOME, FOOD]))
    assert kept.category_ids == [FOOD, HOME]

    with pytest.raises(EditValidationError, match="Hidden categories"):
        svc.update_default(conn, entry, PayeeDefaultUpdate(category_ids=[OLD]))


@pytest.mark.parametrize("call", ["update", "delete"])
def test_unknown_entry_is_404(conn, call):
    with pytest.raises(NotFoundError, match="Payee default 42 not found"):
        if call == "update":
            svc.update_default(conn, 42, PayeeDefaultUpdate(category_ids=[]))
        else:
            svc.delete_default(conn, 42)


def test_key_info(conn):
    entry = add_entry(conn, "COSTCO", [FOOD])

    assert svc.key_info(conn, "Costco #77").model_dump() == {
        "payee": "Costco #77",
        "payee_key": "costco",
        "existing_id": entry,
    }
    assert svc.key_info(conn, "Sams Club").existing_id is None
    assert svc.key_info(conn, "1234").payee_key == ""


@pytest.mark.parametrize("name", ["", "   ", "x" * 201])
def test_display_name_limits(name):
    with pytest.raises(ValidationError):
        PayeeDefaultCreate(display_name=name)


def test_too_many_categories():
    with pytest.raises(ValidationError):
        PayeeDefaultUpdate(category_ids=list(range(51)))


# --- Category lifecycle (FR-5.1) ----------------------------------------------------


def test_deleting_a_category_removes_it_from_defaults(conn):
    only = add_entry(conn, "Only Fuel", [FUEL])
    both = add_entry(conn, "Both", [FUEL, FOOD])

    catalog.delete_category(conn, FUEL)

    stored = {e.id: e for e in svc.list_defaults(conn)}
    assert stored[only].category_ids == []  # the entry stays: no default
    assert stored[both].category_ids == [FOOD]


def test_single_default_map(conn):
    add_entry(conn, "Single", [FOOD])
    add_entry(conn, "Several", [FOOD, HOME])
    add_entry(conn, "None", [])
    assert db.single_default_map(conn) == {"single": FOOD}
