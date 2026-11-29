"""Tests for spend_manager.services.edits (transactions-inline-edit unit 1 FD §2.1–2.4)."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from read_fixture import DINING, GROCERIES, HOUSEHOLD, SALARY, TRANSFER
from write_fixture import CHRISTMAS, HAIRCUT, UNUSED, build_write_db, connect

from spend_manager.api.models import BulkCategorize, TransactionEdit
from spend_manager.exceptions import EditValidationError, NotFoundError, VersionConflictError
from spend_manager.services import edits
from spend_manager.services.edits import format_cents


@pytest.fixture
def conn(tmp_path):
    connection = connect(build_write_db(tmp_path / "sm.db"))
    try:
        yield connection
    finally:
        connection.close()


def edit_of(conn, transaction_id: int, **changes) -> TransactionEdit:
    """The unchanged editable state of a transaction, with ``changes`` applied."""
    row = edits.load_row(conn, transaction_id)
    body = {
        "expected_version": row.version,
        "payee": row.payee,
        "memo": row.memo,
        "category_id": row.category_id,
        "tag_ids": [t.id for t in row.tags],
        "is_split": row.is_split,
        "splits": [
            {
                "id": s.id,
                "category_id": s.category_id,
                "memo": s.memo,
                "amount_cents": s.amount_cents,
                "tag_ids": [t.id for t in s.tags],
            }
            for s in row.splits
        ],
    }
    body.update(changes)
    return TransactionEdit.model_validate(body)


def history(conn, change_set_id: int) -> list[tuple]:
    return [
        (
            r["entity"],
            r["entity_id"],
            r["action"],
            r["field"],
            json.loads(r["old_value"]),
            json.loads(r["new_value"]),
        )
        for r in conn.execute(
            "SELECT * FROM edit_history WHERE change_set_id = ? ORDER BY id", (change_set_id,)
        )
    ]


def scalar(conn, sql: str, *params):
    return conn.execute(sql, params).fetchone()[0]


# --- Row save: fields, history, version ------------------------------------------------


def test_edit_fields_records_history_and_bumps_version(conn):
    result = edits.save_transaction(
        conn, 102, edit_of(conn, 102, payee="  Cafe Rio Downtown ", memo="", category_id=GROCERIES)
    )

    row = result.transaction
    assert (row.payee, row.memo, row.category_id, row.category_name) == (
        "Cafe Rio Downtown",
        None,
        GROCERIES,
        "Groceries",
    )
    assert row.version == 2 and row.updated_at is not None
    assert history(conn, result.change_set_id) == [
        ("transaction", 102, "update", "payee", "Cafe Rio", "Cafe Rio Downtown"),
        ("transaction", 102, "update", "memo", "lunch with team", None),
        ("transaction", 102, "update", "category_id", DINING, GROCERIES),
        ("transaction", 102, "update", "version", 1, 2),
    ]
    assert scalar(conn, "SELECT kind FROM change_set WHERE id = ?", result.change_set_id) == (
        "row_edit"
    )


def test_no_change_creates_nothing(conn):
    result = edits.save_transaction(conn, 106, edit_of(conn, 106))

    assert result.change_set_id is None
    assert result.transaction.version == 1
    assert scalar(conn, "SELECT COUNT(*) FROM change_set") == 0


def test_hidden_category_can_be_assigned(conn):
    result = edits.save_transaction(conn, 101, edit_of(conn, 101, category_id=DINING))
    assert result.transaction.category_name == "Dining"  # Dining is hidden in the fixture


def test_uncategorize(conn):
    result = edits.save_transaction(conn, 101, edit_of(conn, 101, category_id=None))
    assert result.transaction.category_id is None


@pytest.mark.parametrize("missing", [999, 0])
def test_unknown_transaction(conn, missing):
    with pytest.raises(NotFoundError, match=f"Transaction {missing} not found"):
        edits.save_transaction(conn, missing, edit_of(conn, 101))


def test_stale_version_is_a_conflict(conn):
    edits.save_transaction(conn, 101, edit_of(conn, 101, memo="first"))
    stale = edit_of(conn, 101, memo="second", expected_version=1)

    with pytest.raises(VersionConflictError, match="changed elsewhere \\(version 2\\)") as exc:
        edits.save_transaction(conn, 101, stale)
    assert exc.value.transaction_ids == [101]
    assert edits.load_row(conn, 101).memo == "first"


def test_unknown_category_and_tag(conn):
    with pytest.raises(EditValidationError, match="Unknown category 999"):
        edits.save_transaction(conn, 101, edit_of(conn, 101, category_id=999))
    with pytest.raises(EditValidationError, match="Unknown tag 999"):
        edits.save_transaction(conn, 101, edit_of(conn, 101, tag_ids=[999]))


def test_failed_save_writes_nothing(conn):
    with pytest.raises(EditValidationError):
        edits.save_transaction(conn, 101, edit_of(conn, 101, payee="x", category_id=999))
    assert edits.load_row(conn, 101).payee == "Safeway"
    assert scalar(conn, "SELECT COUNT(*) FROM change_set") == 0


# --- Field limits (Pydantic, R10) -----------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"payee": "x" * 201},
        {"memo": "x" * 501},
        {"expected_version": 0},
        {"new_tag_names": [" "]},
        {"new_tag_names": ["x" * 51]},
        {"tag_ids": list(range(21))},
    ],
)
def test_field_limits(conn, changes):
    with pytest.raises(ValidationError):
        edit_of(conn, 101, **changes)


@pytest.mark.parametrize("amount", [0, 10_000_000_001, -10_000_000_001])
def test_split_amount_limits(conn, amount):
    with pytest.raises(ValidationError):
        edit_of(conn, 106, splits=[{"category_id": None, "memo": None, "amount_cents": amount}])


def test_full_state_fields_are_required():
    with pytest.raises(ValidationError):
        TransactionEdit.model_validate({"expected_version": 1, "is_split": False})


# --- Splits -------------------------------------------------------------------------------


def test_convert_to_split(conn):
    edit = edit_of(
        conn,
        101,
        is_split=True,
        category_id=None,
        splits=[
            {"category_id": GROCERIES, "memo": None, "amount_cents": -3000},
            {"category_id": HOUSEHOLD, "memo": "soap", "amount_cents": -2000},
        ],
    )

    result = edits.save_transaction(conn, 101, edit)

    row = result.transaction
    assert row.is_split and row.category_id is None
    assert [(s.category_id, s.memo, s.amount_cents) for s in row.splits] == [
        (GROCERIES, None, -3000),
        (HOUSEHOLD, "soap", -2000),
    ]
    assert scalar(conn, "SELECT is_split FROM spend_transaction WHERE id = 101") == 1
    actions = [(e, a, f) for e, _, a, f, _, _ in history(conn, result.change_set_id)]
    assert actions[:2] == [
        ("transaction", "update", "is_split"),
        ("transaction", "update", "category_id"),
    ]
    assert actions.count(("split", "insert", None)) == 2


def test_one_split_line_is_allowed(conn):
    edit = edit_of(
        conn,
        101,
        is_split=True,
        category_id=None,
        splits=[{"category_id": GROCERIES, "memo": None, "amount_cents": -5000}],
    )
    assert len(edits.save_transaction(conn, 101, edit).transaction.splits) == 1


def test_add_update_reorder_splits(conn):
    edit = edit_of(
        conn,
        106,
        splits=[
            {"id": 202, "category_id": HOUSEHOLD, "memo": "towels", "amount_cents": -3000},
            {"id": 201, "category_id": GROCERIES, "memo": None, "amount_cents": -8000},
            {"category_id": None, "memo": "new", "amount_cents": -1000},
        ],
    )

    row = edits.save_transaction(conn, 106, edit).transaction

    assert [(s.id, s.memo, s.amount_cents) for s in row.splits][:2] == [
        (202, "towels", -3000),
        (201, None, -8000),
    ]
    assert row.splits[2].memo == "new" and row.splits[2].id not in (201, 202)
    sequences = conn.execute(
        "SELECT id, sequence FROM transaction_split WHERE spend_transaction_id = 106"
        " ORDER BY sequence"
    ).fetchall()
    assert [tuple(r) for r in sequences][:2] == [(202, 1), (201, 2)]


def test_delete_imported_split_is_ignored_on_import(conn):
    edit = edit_of(
        conn,
        106,
        splits=[{"id": 202, "category_id": HOUSEHOLD, "memo": None, "amount_cents": -12000}],
    )

    result = edits.save_transaction(conn, 106, edit)

    assert [s.id for s in result.transaction.splits] == [202]
    ignored = conn.execute("SELECT entity, moneywell_uid FROM ignored_moneywell_id").fetchall()
    assert [tuple(r) for r in ignored] == [("transaction_split", "SPL-A")]
    deleted = next(h for h in history(conn, result.change_set_id) if h[2] == "delete")
    assert deleted[4]["moneywell_uid"] == "SPL-A" and deleted[4]["tag_ids"] == [HAIRCUT]


def test_delete_split_created_in_spend_manager_is_not_ignored(conn):
    edit = edit_of(
        conn,
        106,
        splits=[{"id": 201, "category_id": GROCERIES, "memo": None, "amount_cents": -12000}],
    )
    edits.save_transaction(conn, 106, edit)
    assert scalar(conn, "SELECT COUNT(*) FROM ignored_moneywell_id") == 0


@pytest.mark.parametrize(
    ("transaction_id", "changes", "message"),
    [
        (106, {"is_split": False, "splits": []}, "back into an ordinary one"),
        (
            101,
            {"splits": [{"category_id": None, "memo": None, "amount_cents": -5000}]},
            "ordinary transaction can't have splits",
        ),
        (106, {"category_id": GROCERIES}, "no category of its own"),
        (101, {"is_split": True, "category_id": None, "splits": []}, "at least one split"),
        (
            106,
            {
                "splits": [
                    {"id": 201, "category_id": None, "memo": None, "amount_cents": -6000},
                    {"id": 201, "category_id": None, "memo": None, "amount_cents": -6000},
                ]
            },
            "listed twice",
        ),
        (
            106,
            {"splits": [{"id": 203, "category_id": None, "memo": None, "amount_cents": -12000}]},
            "doesn't belong to transaction 106",
        ),
        (
            106,
            {
                "splits": [
                    {"id": 201, "category_id": None, "memo": None, "amount_cents": -8000},
                    {"category_id": None, "memo": None, "amount_cents": 4000},
                ]
            },
            "Split 2: amount must be negative for a withdrawal",
        ),
        (
            112,
            {
                "splits": [
                    {"id": 205, "category_id": SALARY, "memo": None, "amount_cents": 25000},
                    {"category_id": None, "memo": None, "amount_cents": -5000},
                ]
            },
            "Split 2: amount must be positive for a deposit",
        ),
        (
            113,
            {
                "splits": [
                    {"id": 207, "category_id": None, "memo": None, "amount_cents": -1500},
                    {"id": 208, "category_id": None, "memo": None, "amount_cents": -500},
                ]
            },
            "Split 2: amount must be positive like the saved split",
        ),
        (
            106,
            {"splits": [{"id": 201, "category_id": None, "memo": None, "amount_cents": -9750}]},
            r"Splits total -\$97.50 but the transaction is -\$120.00 \(remaining -\$22.50\)",
        ),
        (
            106,
            {"splits": [{"id": 201, "category_id": 999, "memo": None, "amount_cents": -12000}]},
            "Unknown category 999",
        ),
    ],
)
def test_split_rules(conn, transaction_id, changes, message):
    with pytest.raises(EditValidationError, match=message):
        edits.save_transaction(conn, transaction_id, edit_of(conn, transaction_id, **changes))


def test_refund_line_keeps_its_sign_on_unrelated_edit(conn):
    result = edits.save_transaction(conn, 113, edit_of(conn, 113, payee="Store #2"))
    assert [s.amount_cents for s in result.transaction.splits] == [-2500, 500]


def test_deposit_split_edit(conn):
    edit = edit_of(
        conn,
        112,
        splits=[
            {"id": 205, "category_id": SALARY, "memo": None, "amount_cents": 12000},
            {"id": 206, "category_id": SALARY, "memo": None, "amount_cents": 8000},
        ],
    )
    row = edits.save_transaction(conn, 112, edit).transaction
    assert [s.amount_cents for s in row.splits] == [12000, 8000]


def test_format_cents():
    assert format_cents(-250) == "-$2.50"
    assert format_cents(123456789) == "$1,234,567.89"
    assert format_cents(0) == "$0.00"


# --- Tags -----------------------------------------------------------------------------------


def test_tags_on_transaction_and_splits(conn):
    edit = edit_of(
        conn,
        106,
        tag_ids=[CHRISTMAS],
        new_tag_names=["Gifts", "gifts", "HAIRCUT"],
        splits=[
            {
                "id": 201,
                "category_id": GROCERIES,
                "memo": None,
                "amount_cents": -8000,
                "tag_ids": [],
            },
            {
                "id": 202,
                "category_id": HOUSEHOLD,
                "memo": "paper towels",
                "amount_cents": -4000,
                "new_tag_names": ["Gifts"],
            },
        ],
    )

    result = edits.save_transaction(conn, 106, edit)

    row = result.transaction
    assert [t.name for t in row.tags] == ["Christmas", "Gifts", "Haircut"]
    assert [[t.name for t in s.tags] for s in row.splits] == [[], ["Gifts"]]
    assert scalar(conn, "SELECT COUNT(*) FROM tag WHERE lower(name) = 'gifts'") == 1
    changes = {(h[0], h[2]) for h in history(conn, result.change_set_id)}
    assert {("tag", "insert"), ("transaction_tag", "insert"), ("split_tag", "delete")} <= changes
    updated = scalar(conn, "SELECT updated_at FROM transaction_split WHERE id = 201")
    assert updated is not None  # tag-only change touches the split


def test_remove_transaction_tag(conn):
    row = edits.save_transaction(conn, 101, edit_of(conn, 101, tag_ids=[])).transaction
    assert row.tags == []


def test_new_tag_names_only_is_a_change(conn):
    result = edits.save_transaction(conn, 104, edit_of(conn, 104, new_tag_names=["Fresh"]))
    assert result.change_set_id is not None
    assert [t.name for t in result.transaction.tags] == ["Fresh"]


# --- Bulk categorize ------------------------------------------------------------------------


def bulk(conn, category_id, *lines):
    return edits.bulk_categorize(
        conn,
        BulkCategorize.model_validate(
            {
                "category_id": category_id,
                "lines": [
                    {"transaction_id": t, "split_id": s, "expected_version": v} for t, s, v in lines
                ],
            }
        ),
    )


def test_bulk_categorize_lines_and_splits(conn):
    result = bulk(
        conn,
        HOUSEHOLD,
        (101, None, 1),
        (106, 201, 1),
        (106, 202, 1),
        (104, None, 1),
        (101, None, 1),
    )

    assert result.updated_lines == 3  # 202 is already Household; duplicate ignored
    assert edits.load_row(conn, 101).category_id == HOUSEHOLD
    assert edits.load_row(conn, 106).splits[0].category_id == HOUSEHOLD
    versions = dict(
        conn.execute(
            "SELECT id, version FROM spend_transaction WHERE id IN (101, 104, 106)"
        ).fetchall()
    )
    assert versions == {101: 2, 104: 2, 106: 2}
    assert scalar(conn, "SELECT kind FROM change_set WHERE id = ?", result.change_set_id) == (
        "bulk_categorize"
    )


def test_bulk_no_change(conn):
    result = bulk(conn, GROCERIES, (101, None, 1))
    assert (result.change_set_id, result.updated_lines) == (None, 0)


def test_bulk_uncategorize(conn):
    bulk(conn, None, (101, None, 1))
    assert edits.load_row(conn, 101).category_id is None


@pytest.mark.parametrize(
    ("lines", "error", "message"),
    [
        ([(999, None, 1)], NotFoundError, "Transaction 999 not found"),
        ([(106, 999, 1)], NotFoundError, "Split 999 not found"),
        ([(106, 203, 1)], EditValidationError, "doesn't belong to transaction 106"),
        ([(106, None, 1)], EditValidationError, "is split; categorize its split lines"),
        ([(106, 201, 1), (106, 202, 2)], EditValidationError, "different versions"),
        ([(101, None, 7), (102, None, 1)], VersionConflictError, "1 of the selected"),
    ],
)
def test_bulk_rules(conn, lines, error, message):
    with pytest.raises(error, match=message):
        bulk(conn, GROCERIES, *lines)


def test_bulk_unknown_category(conn):
    with pytest.raises(EditValidationError, match="Unknown category 999"):
        bulk(conn, 999, (101, None, 1))


# --- Undo -------------------------------------------------------------------------------------


def test_undo_field_edit(conn):
    saved = edits.save_transaction(
        conn, 102, edit_of(conn, 102, payee="X", memo=None, category_id=None)
    )

    result = edits.undo_change_set(conn, saved.change_set_id)

    row = edits.load_row(conn, 102)
    assert (row.payee, row.memo, row.category_id) == ("Cafe Rio", "lunch with team", DINING)
    assert row.version == 3
    assert result.transaction_ids == [102]
    original = conn.execute(
        "SELECT undone_by_change_set_id FROM change_set WHERE id = ?", (saved.change_set_id,)
    ).fetchone()[0]
    assert original == result.change_set_id


def test_undo_split_structure_restores_deleted_imported_split(conn):
    before = edits.load_row(conn, 106)
    saved = edits.save_transaction(
        conn,
        106,
        edit_of(
            conn,
            106,
            splits=[
                {"id": 202, "category_id": TRANSFER, "memo": None, "amount_cents": -10000},
                {"category_id": None, "memo": "new", "amount_cents": -2000},
            ],
        ),
    )

    edits.undo_change_set(conn, saved.change_set_id)

    after = edits.load_row(conn, 106)
    assert [
        (s.id, s.category_id, s.memo, s.amount_cents, [t.id for t in s.tags]) for s in after.splits
    ] == [
        (s.id, s.category_id, s.memo, s.amount_cents, [t.id for t in s.tags]) for s in before.splits
    ]
    assert scalar(conn, "SELECT moneywell_uid FROM transaction_split WHERE id = 201") == "SPL-A"
    assert scalar(conn, "SELECT COUNT(*) FROM ignored_moneywell_id") == 0


def test_undo_reuses_new_id_when_old_id_was_taken(conn):
    saved = edits.save_transaction(
        conn,
        106,
        edit_of(
            conn,
            106,
            splits=[{"id": 202, "category_id": None, "memo": None, "amount_cents": -12000}],
        ),
    )
    # Simulate SQLite reusing id 201 for another row before the undo.
    conn.execute(
        "INSERT INTO transaction_split (id, spend_transaction_id, amount_cents, sequence)"
        " VALUES (201, 107, -1, 9)"
    )

    edits.undo_change_set(conn, saved.change_set_id)

    restored = conn.execute(
        "SELECT id FROM transaction_split WHERE moneywell_uid = 'SPL-A'"
    ).fetchone()[0]
    assert restored != 201
    tags = scalar(
        conn, "SELECT tag_id FROM transaction_split_tag WHERE transaction_split_id = ?", restored
    )
    assert tags == HAIRCUT


def test_undo_convert_to_split(conn):
    saved = edits.save_transaction(
        conn,
        101,
        edit_of(
            conn,
            101,
            is_split=True,
            category_id=None,
            splits=[{"category_id": HOUSEHOLD, "memo": None, "amount_cents": -5000}],
        ),
    )

    edits.undo_change_set(conn, saved.change_set_id)

    row = edits.load_row(conn, 101)
    assert (row.is_split, row.category_id, row.splits) == (False, GROCERIES, [])


def test_undo_tags(conn):
    saved = edits.save_transaction(
        conn, 101, edit_of(conn, 101, tag_ids=[HAIRCUT], new_tag_names=["Fresh"])
    )
    edits.undo_change_set(conn, saved.change_set_id)

    assert [t.name for t in edits.load_row(conn, 101).tags] == ["Christmas"]
    assert scalar(conn, "SELECT COUNT(*) FROM tag WHERE name = 'Fresh'") == 1  # kept


def test_undo_bulk(conn):
    result = bulk(conn, HOUSEHOLD, (101, None, 1), (106, 201, 1))
    edits.undo_change_set(conn, result.change_set_id)

    assert edits.load_row(conn, 101).category_id == GROCERIES
    assert edits.load_row(conn, 106).splits[0].category_id == GROCERIES


def test_undo_errors(conn):
    with pytest.raises(NotFoundError):
        edits.undo_change_set(conn, 999)

    saved = edits.save_transaction(conn, 101, edit_of(conn, 101, memo="a"))
    edits.save_transaction(conn, 101, edit_of(conn, 101, memo="b"))
    with pytest.raises(VersionConflictError, match="changed since") as exc:
        edits.undo_change_set(conn, saved.change_set_id)
    assert exc.value.transaction_ids == [101]

    last = edits.save_transaction(conn, 102, edit_of(conn, 102, memo="x"))
    undo = edits.undo_change_set(conn, last.change_set_id)
    with pytest.raises(VersionConflictError, match="already undone"):
        edits.undo_change_set(conn, last.change_set_id)
    with pytest.raises(EditValidationError, match="Only transaction edits"):
        edits.undo_change_set(conn, undo.change_set_id)


def test_undo_refused_when_category_was_deleted(conn):
    saved = edits.save_transaction(conn, 101, edit_of(conn, 101, category_id=None))
    conn.execute(
        "UPDATE spend_transaction SET category_id = NULL WHERE category_id = ?", (GROCERIES,)
    )
    conn.execute(
        "UPDATE transaction_split SET category_id = NULL WHERE category_id = ?", (GROCERIES,)
    )
    conn.execute("DELETE FROM category WHERE id = ?", (GROCERIES,))

    with pytest.raises(VersionConflictError, match="category it would restore"):
        edits.undo_change_set(conn, saved.change_set_id)


def test_undo_refused_when_tag_was_deleted(conn):
    saved = edits.save_transaction(conn, 101, edit_of(conn, 101, tag_ids=[]))
    conn.execute("DELETE FROM tag WHERE id = ?", (CHRISTMAS,))

    with pytest.raises(VersionConflictError, match="tag it would restore"):
        edits.undo_change_set(conn, saved.change_set_id)


def test_undo_refused_for_deleted_split_category(conn):
    saved = edits.save_transaction(
        conn,
        106,
        edit_of(
            conn,
            106,
            splits=[{"id": 201, "category_id": None, "memo": None, "amount_cents": -12000}],
        ),
    )
    conn.execute(
        "UPDATE transaction_split SET category_id = NULL WHERE category_id = ?", (HOUSEHOLD,)
    )
    conn.execute(
        "UPDATE spend_transaction SET category_id = NULL WHERE category_id = ?", (HOUSEHOLD,)
    )
    conn.execute("DELETE FROM category WHERE id = ?", (HOUSEHOLD,))

    with pytest.raises(VersionConflictError, match=f"id {HOUSEHOLD}"):
        edits.undo_change_set(conn, saved.change_set_id)


# --- History ---------------------------------------------------------------------------------


def test_history_newest_first(conn):
    first = edits.save_transaction(conn, 101, edit_of(conn, 101, memo="a"))
    edits.save_transaction(conn, 101, edit_of(conn, 101, memo="b"))
    bulk(conn, UNUSED, (102, None, 1))

    entries = edits.transaction_history(conn, 101)

    assert [(e.field, e.old_value, e.new_value) for e in entries] == [
        ("version", 2, 3),
        ("memo", "a", "b"),
        ("version", 1, 2),
        ("memo", None, "a"),
    ]
    assert entries[-1].change_set_id == first.change_set_id and entries[-1].kind == "row_edit"


def test_history_unknown_transaction(conn):
    with pytest.raises(NotFoundError):
        edits.transaction_history(conn, 999)
