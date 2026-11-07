"""Tests for spend_manager.services.catalog (2026-11-03-transactions-inline-edit FD §2.5, §2.6)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from read_fixture import GROCERIES, HOUSEHOLD
from write_fixture import CHRISTMAS, HAIRCUT, UNUSED, UNUSED_TAG, build_write_db, connect

from spend_manager.api.models import CategoryCreate, CategoryUpdate, TagCreate, TagUpdate
from spend_manager.db import queries
from spend_manager.exceptions import EditValidationError, NotFoundError
from spend_manager.services import catalog


@pytest.fixture
def conn(tmp_path):
    connection = connect(build_write_db(tmp_path / "sm.db"))
    try:
        yield connection
    finally:
        connection.close()


def scalar(conn, sql, *params):
    return conn.execute(sql, params).fetchone()[0]


def kinds(conn):
    return [r[0] for r in conn.execute("SELECT kind FROM change_set ORDER BY id")]


# --- Categories --------------------------------------------------------------------------


def test_line_counts(conn):
    counts = {r["id"]: r["line_count"] for r in queries.list_categories(conn)}
    # Groceries: T101, T108, T110, S201, S207, S208; Household: T109, S202; Unused: none
    assert counts[GROCERIES] == 6 and counts[HOUSEHOLD] == 2 and counts[UNUSED] == 0


def test_create_category(conn):
    created = catalog.create_category(conn, CategoryCreate(name="  Pets ", type="expense"))

    assert (created.name, created.type, created.is_hidden, created.line_count) == (
        "Pets",
        "expense",
        False,
        0,
    )
    row = conn.execute(
        "SELECT moneywell_uid, sequence FROM category WHERE id = ?", (created.id,)
    ).fetchone()
    assert row["moneywell_uid"] is None and row["sequence"] == 6  # after Unused (5)
    assert kinds(conn) == ["category"]


def test_duplicate_name_same_type_refused_other_type_allowed(conn):
    with pytest.raises(EditValidationError, match="An expense category named 'groceries'"):
        catalog.create_category(conn, CategoryCreate(name="groceries", type="expense"))
    created = catalog.create_category(conn, CategoryCreate(name="Groceries", type="income"))
    assert created.type == "income"


def test_existing_duplicates_stay_but_rename_into_one_is_refused(conn):
    conn.execute(
        "INSERT INTO category (id, name, type, sequence) VALUES (64, 'GROCERIES', 'expense', 9)"
    )
    # The duplicate can be renamed away, or kept, but nothing new may collide.
    kept = catalog.update_category(conn, 64, CategoryUpdate(is_hidden=True))
    assert kept.is_hidden
    with pytest.raises(EditValidationError):
        catalog.update_category(conn, UNUSED, CategoryUpdate(name="Groceries"))


def test_rename_and_hide(conn):
    updated = catalog.update_category(conn, HOUSEHOLD, CategoryUpdate(name="Home", is_hidden=True))

    assert (updated.name, updated.is_hidden, updated.line_count) == ("Home", True, 2)
    history = conn.execute("SELECT field, old_value, new_value FROM edit_history").fetchall()
    assert [tuple(r) for r in history] == [
        ("name", '"Household"', '"Home"'),
        ("is_hidden", "0", "1"),
    ]


def test_rename_case_only_and_noop(conn):
    assert catalog.update_category(conn, HOUSEHOLD, CategoryUpdate(name="HOUSEHOLD")).name == (
        "HOUSEHOLD"
    )
    catalog.update_category(conn, HOUSEHOLD, CategoryUpdate(name="HOUSEHOLD", is_hidden=False))
    assert kinds(conn) == ["category"]  # the second call changed nothing


def test_delete_unused_imported_category_is_ignored(conn):
    catalog.delete_category(conn, UNUSED)

    assert scalar(conn, "SELECT COUNT(*) FROM category WHERE id = ?", UNUSED) == 0
    row = conn.execute("SELECT entity, moneywell_uid FROM ignored_moneywell_id").fetchone()
    assert tuple(row) == ("category", "CAT-U")


def test_delete_new_category_is_not_ignored(conn):
    created = catalog.create_category(conn, CategoryCreate(name="Temp", type="income"))
    catalog.delete_category(conn, created.id)
    assert scalar(conn, "SELECT COUNT(*) FROM ignored_moneywell_id") == 0


def test_delete_used_category_refused(conn):
    with pytest.raises(EditValidationError, match="'Household' is used by 2 lines"):
        catalog.delete_category(conn, HOUSEHOLD)
    with pytest.raises(EditValidationError, match="used by 1 line;"):
        catalog.delete_category(conn, _one_line(conn))


def _one_line(conn) -> int:
    created = catalog.create_category(conn, CategoryCreate(name="Once", type="expense"))
    conn.execute("UPDATE spend_transaction SET category_id = ? WHERE id = 104", (created.id,))
    return created.id


@pytest.mark.parametrize("call", ["update", "delete"])
def test_unknown_category(conn, call):
    with pytest.raises(NotFoundError, match="Category 999 not found"):
        if call == "update":
            catalog.update_category(conn, 999, CategoryUpdate(name="x"))
        else:
            catalog.delete_category(conn, 999)


@pytest.mark.parametrize("name", ["", "   ", "x" * 101])
def test_category_name_limits(name):
    with pytest.raises(ValidationError):
        CategoryCreate(name=name, type="expense")


# --- Tags ------------------------------------------------------------------------------------


def test_list_tags_with_counts(conn):
    tags = catalog.list_tags(conn)
    assert [(t.name, t.line_count) for t in tags] == [
        ("Christmas", 1),
        ("Haircut", 1),
        ("Unused", 0),
    ]


def test_create_rename_delete_tag(conn):
    created = catalog.create_tag(conn, TagCreate(name=" Gifts "))
    assert (created.name, created.line_count) == ("Gifts", 0)

    renamed = catalog.update_tag(conn, CHRISTMAS, TagUpdate(name="Holidays"))
    assert (renamed.name, renamed.line_count) == ("Holidays", 1)

    catalog.delete_tag(conn, HAIRCUT)
    assert scalar(conn, "SELECT COUNT(*) FROM transaction_split_tag") == 0
    assert scalar(conn, "SELECT COUNT(*) FROM ignored_moneywell_id") == 0  # CR-1
    assert kinds(conn) == ["tag", "tag", "tag"]


def test_tag_name_rules(conn):
    with pytest.raises(EditValidationError, match="A tag named 'christmas' already exists"):
        catalog.create_tag(conn, TagCreate(name="christmas"))
    with pytest.raises(EditValidationError):
        catalog.update_tag(conn, UNUSED_TAG, TagUpdate(name="HAIRCUT"))
    assert catalog.update_tag(conn, HAIRCUT, TagUpdate(name="haircut")).name == "haircut"
    catalog.update_tag(conn, HAIRCUT, TagUpdate(name="haircut"))  # no-op
    assert kinds(conn) == ["tag"]


def test_unknown_tag(conn):
    with pytest.raises(NotFoundError, match="Tag 999 not found"):
        catalog.update_tag(conn, 999, TagUpdate(name="x"))
    with pytest.raises(NotFoundError):
        catalog.delete_tag(conn, 999)


@pytest.mark.parametrize("name", ["", "x" * 51])
def test_tag_name_limits(name):
    with pytest.raises(ValidationError):
        TagCreate(name=name)
