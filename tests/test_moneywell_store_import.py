"""Tests for spend_manager.services.moneywell_store_import (FD §1.1, §1.4, §3.3, §3.4)."""

from __future__ import annotations

import hashlib
import sqlite3

import pytest
from moneywell_fixture import activity, add_transaction, default_store, write_store

from spend_manager.config import Settings
from spend_manager.db import repository
from spend_manager.exceptions import (
    BudgetMismatchError,
    SplitConflictError,
    StoreValidationError,
)
from spend_manager.services.moneywell_store_import import EntityCount, import_store

FIRST_IMPORT = {
    "accounts": EntityCount(2, 0),
    "categories": EntityCount(3, 0),
    "tags": EntityCount(2, 0),
    "transactions": EntityCount(7, 0),
    "transaction_splits": EntityCount(5, 0),
    "transaction_tags": EntityCount(2, 0),
    "transaction_split_tags": EntityCount(1, 0),
}


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "MoneyWell_Data"
    settings = Settings(
        moneywell_store_root=str(root), spend_manager_db_path=str(tmp_path / "db" / "sm.db")
    )
    return root, settings


def _query(settings: Settings, sql: str) -> list[tuple]:
    conn = sqlite3.connect(settings.db_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _table_counts(settings: Settings) -> dict[str, int]:
    tables = [
        "account",
        "category",
        "tag",
        "spend_transaction",
        "transaction_split",
        "transaction_tag",
        "transaction_split_tag",
        "import_metadata",
    ]
    return {t: _query(settings, f"SELECT COUNT(*) FROM {t}")[0][0] for t in tables}


def test_first_import(env):
    root, settings = env
    write_store(default_store(), root / "Budget", wal=True)

    summary = import_store("Budget", settings)

    assert summary.counts == FIRST_IMPORT
    assert summary.warnings == [
        "1 non-transaction activities (favorites/scheduled) ignored",
        "1 tag link(s) on non-transaction activities ignored",
    ]
    rows = _query(
        settings,
        "SELECT t.moneywell_uid, a.moneywell_uid, c.name, t.date, t.type, t.amount_cents,"
        " t.is_split FROM spend_transaction t JOIN account a ON a.id = t.account_id"
        " LEFT JOIN category c ON c.id = t.category_id ORDER BY t.moneywell_uid",
    )
    assert rows[1] == ("TXN-2", "ACC-1", "Groceries", "2026-01-05", "withdrawal", -3109, 0)
    assert rows[4] == ("TXN-5", "ACC-2", None, "2026-01-10", "withdrawal", -10000, 1)
    assert rows[5] == ("TXN-6", "ACC-2", "Groceries", "2026-01-05", "deposit", 4273, 0)

    splits = _query(
        settings,
        "SELECT s.moneywell_uid, t.moneywell_uid, s.amount_cents FROM transaction_split s"
        " JOIN spend_transaction t ON t.id = s.spend_transaction_id ORDER BY s.moneywell_uid",
    )
    assert splits[:3] == [
        ("SPL-1", "TXN-5", -6000),
        ("SPL-2", "TXN-5", -3000),
        ("SPL-3", "TXN-5", -1000),
    ]
    split_tags = _query(
        settings,
        "SELECT s.moneywell_uid, g.name FROM transaction_split_tag x"
        " JOIN transaction_split s ON s.id = x.transaction_split_id JOIN tag g ON g.id = x.tag_id",
    )
    assert split_tags == [("SPL-1", "Haircut")]


def test_reimport_of_unchanged_store_inserts_nothing(env):
    root, settings = env
    write_store(default_store(), root / "Budget")
    import_store("Budget", settings)

    summary = import_store("Budget", settings)

    assert all(c.inserted == 0 for c in summary.counts.values())
    assert summary.counts["transactions"] == EntityCount(0, 7)
    assert summary.counts["transaction_split_tags"] == EntityCount(0, 1)


def test_reimport_adds_only_new_records_and_never_updates(env):
    root, settings = env
    store = default_store()
    write_store(store, root / "V1")
    import_store("V1", settings)

    # MoneyWell later: a rename, an amount edit, a new tag on an old
    # transaction (all ignored), and a brand-new split transaction with a tag.
    store["accounts"][0]["ZNAME"] = "Renamed Checking"
    activity(store, "TXN-1")["ZAMOUNT"] = 9999
    store["tags"].append({"Z_PK": 4, "ZNAME": "Vacation"})
    store["tag_links"] += [(1, 4)]
    add_transaction(store, 60, "TXN-60", ZAMOUNT=-50, ZDATEYMD=20260201)
    add_transaction(
        store, 61, "SPL-61", ZAMOUNT=-50, ZBUCKET2=2, ZSPLITPARENT=60, ZDATEYMD=20260201
    )
    store["tag_links"] += [(61, 4)]
    write_store(store, root / "V2")

    summary = import_store("V2", settings)

    assert summary.counts["accounts"] == EntityCount(0, 2)
    assert summary.counts["tags"] == EntityCount(1, 2)
    assert summary.counts["transactions"] == EntityCount(1, 7)
    assert summary.counts["transaction_splits"] == EntityCount(1, 5)
    assert summary.counts["transaction_tags"] == EntityCount(0, 3)
    assert summary.counts["transaction_split_tags"] == EntityCount(1, 1)
    assert _query(settings, "SELECT name FROM account WHERE moneywell_uid = 'ACC-1'") == [
        ("Checking",)
    ]
    assert _query(
        settings, "SELECT amount_cents FROM spend_transaction WHERE moneywell_uid = 'TXN-1'"
    ) == [(250000,)]


def test_records_created_in_ui_are_left_alone(env):
    root, settings = env
    write_store(default_store(), root / "Budget")
    import_store("Budget", settings)
    conn = sqlite3.connect(settings.db_path)
    conn.execute("INSERT INTO account (name, type) VALUES ('Cash', 'cash')")
    conn.commit()
    conn.close()

    import_store("Budget", settings)

    assert _query(settings, "SELECT COUNT(*) FROM account")[0][0] == 3


def test_budget_mismatch_is_rejected_and_nothing_written(env):
    root, settings = env
    write_store(default_store(), root / "Mine")
    import_store("Mine", settings)
    before = _table_counts(settings)

    other = default_store()
    other["budget_ids"] = ["OTHER-BUDGET"]
    add_transaction(other, 70, "TXN-70", ZAMOUNT=-1)
    write_store(other, root / "Other")

    with pytest.raises(BudgetMismatchError, match="OTHER-BUDGET"):
        import_store("Other", settings)
    assert _table_counts(settings) == before


def test_split_conflict_is_rejected_and_nothing_written(env):
    root, settings = env
    store = default_store()
    write_store(store, root / "V1")
    import_store("V1", settings)
    before = _table_counts(settings)

    # TXN-3 (imported unsplit) is split in MoneyWell afterwards.
    activity(store, "TXN-3")["ZBUCKET2"] = None
    add_transaction(
        store, 80, "SPL-80", ZAMOUNT=-500, ZBUCKET2=2, ZSPLITPARENT=3, ZDATEYMD=20260107
    )
    add_transaction(store, 81, "TXN-81", ZAMOUNT=-1)  # an otherwise-new transaction
    write_store(store, root / "V2")

    with pytest.raises(SplitConflictError, match="SPL-80 -> already-imported transaction TXN-3"):
        import_store("V2", settings)
    assert _table_counts(settings) == before


def test_validation_failure_writes_nothing(env):
    root, settings = env
    store = default_store()
    activity(store, "TXN-1")["ZDATEYMD"] = 0
    write_store(store, root / "Bad")

    with pytest.raises(StoreValidationError):
        import_store("Bad", settings)
    assert not settings.db_path.exists()


def test_failure_mid_write_rolls_back(env, monkeypatch):
    root, settings = env
    write_store(default_store(), root / "Budget")

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(repository, "insert_splits", boom)
    with pytest.raises(sqlite3.OperationalError):
        import_store("Budget", settings)

    counts = _table_counts(settings)
    assert all(n == 0 for n in counts.values()), counts


def test_source_is_not_modified(env):
    root, settings = env
    folder = root / "Budget" / "data"
    write_store(default_store(), folder, wal=True)
    digest = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir()}

    import_store("Budget", settings)

    assert {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir()} == digest


def test_category_line_view_matches_imported_data(env):
    root, settings = env
    write_store(default_store(), root / "Budget")
    import_store("Budget", settings)

    # 7 transactions - 2 split parents + 5 split rows = 10 categorizable lines.
    assert _query(settings, "SELECT COUNT(*) FROM category_line") == [(10,)]
    totals = dict(
        _query(
            settings,
            "SELECT COALESCE(c.name, '(no bucket)'), printf('%.2f', SUM(l.amount_cents) / 100.0)"
            " FROM category_line l LEFT JOIN category c ON c.id = l.category_id GROUP BY 1",
        )
    )
    assert totals == {
        "Salary": "2500.00",
        # -31.09 - 120 (check) - 60 (split) + 42.73 (refund) - 25 + 5 (split refund)
        "Groceries": "-188.36",
        "Auto: Fuel": "-30.00",
        "(no bucket)": "-510.00",  # card payment + uncategorized split row
    }
    assert _query(
        settings, "SELECT printf('%.2f', SUM(amount_cents) / 100.0) FROM category_line"
    ) == [("1771.64",)]


# --- Environments and backups (2026-10-17-sqlite-cloud-production-db) ---------


def _prod_settings(root, tmp_path, *, backups=True):
    values = {
        "moneywell_store_root": str(root),
        "spend_manager_env": "production",
        "spend_manager_db_path": str(tmp_path / "prod" / "sm.db"),
    }
    if backups:
        values["spend_manager_backup_dir"] = str(tmp_path / "backups")
    return Settings(**values)


def _migrate(settings):
    from spend_manager.db.schema import ensure_schema, open_db

    conn = open_db(settings.db_path)
    try:
        ensure_schema(conn)
    finally:
        conn.close()


def test_production_import_requires_migrated_schema(env, tmp_path):
    from spend_manager.exceptions import SchemaOutdatedError

    root, _ = env
    write_store(default_store(), root / "Budget")
    settings = _prod_settings(root, tmp_path)

    with pytest.raises(SchemaOutdatedError, match="spend-manager-db migrate --env production"):
        import_store("Budget", settings)

    # The production service ran no DDL: the database has no tables at all.
    assert _query(settings, "SELECT COUNT(*) FROM sqlite_master") == [(0,)]
    assert not settings.backup_dir.exists()


def test_production_import_after_migrate_creates_backup(env, tmp_path):
    root, _ = env
    write_store(default_store(), root / "Budget")
    settings = _prod_settings(root, tmp_path)
    _migrate(settings)

    summary = import_store("Budget", settings)

    assert summary.counts == FIRST_IMPORT
    assert summary.backup.status == "created"
    assert summary.backup.file.startswith("spend_manager_production_")
    assert (settings.backup_dir / summary.backup.file).is_file()

    again = import_store("Budget", settings)
    assert again.backup.status == "skipped_unchanged"
    assert again.backup.file == summary.backup.file


def test_development_without_backup_dir_reports_disabled(env):
    root, settings = env
    write_store(default_store(), root / "Budget")
    assert import_store("Budget", settings).backup.status == "disabled"


def test_backup_failure_never_fails_a_committed_import(env, tmp_path, monkeypatch, caplog):
    from spend_manager.exceptions import BackupError
    from spend_manager.services import moneywell_store_import as service

    root, _ = env
    write_store(default_store(), root / "Budget")
    settings = _prod_settings(root, tmp_path)
    _migrate(settings)

    def failing(*args, **kwargs):
        raise BackupError("cannot write backup: No space left on device")

    monkeypatch.setattr(service, "create_backup", failing)
    summary = import_store("Budget", settings)

    assert summary.backup.status == "failed"
    assert summary.counts == FIRST_IMPORT  # committed
    assert "backup failed: cannot write backup: No space left on device" in summary.warnings
    assert _query(settings, "SELECT COUNT(*) FROM spend_transaction") == [(7,)]
    assert "Backup after import failed" in caplog.text


def test_failing_rollback_does_not_mask_the_original_error(env, monkeypatch, caplog):
    from spend_manager.services import moneywell_store_import as service

    root, settings = env
    write_store(default_store(), root / "Budget")

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    real_rollback = service._rollback_quietly

    def rollback_that_fails(conn):
        class _Broken:
            def execute(self, sql):
                raise sqlite3.OperationalError("cannot rollback - no transaction is active")

        real_rollback(_Broken())

    monkeypatch.setattr(repository, "insert_splits", boom)
    monkeypatch.setattr(service, "_rollback_quietly", rollback_that_fails)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        import_store("Budget", settings)
    assert "ROLLBACK failed after an import error: cannot rollback" in caplog.text


# --- Re-import after edits in Spend Manager (2026-11-03-transactions-inline-edit FD §2.8) ---


def _edit_conn(settings: Settings) -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, isolation_level=None)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.row_factory = sqlite3.Row
    return conn


def _id(conn: sqlite3.Connection, table: str, uid: str) -> int:
    return conn.execute(f"SELECT id FROM {table} WHERE moneywell_uid = ?", (uid,)).fetchone()[0]


def _full_edit(conn: sqlite3.Connection, transaction_id: int, **changes):
    from spend_manager.api.models import TransactionEdit
    from spend_manager.services.transactions_query import load_row

    row = load_row(conn, transaction_id)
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


def test_reimport_after_deleting_imported_split(env):
    from spend_manager.services import edits

    root, settings = env
    write_store(default_store(), root / "Budget")
    import_store("Budget", settings)
    conn = _edit_conn(settings)
    try:
        txn = _id(conn, "spend_transaction", "TXN-5")
        spl2, spl3 = (
            _id(conn, "transaction_split", "SPL-2"),
            _id(conn, "transaction_split", "SPL-3"),
        )
        edit = _full_edit(
            conn,
            txn,
            splits=[
                {"id": spl2, "category_id": None, "memo": "fuel", "amount_cents": -90_00},
                {"id": spl3, "category_id": None, "memo": None, "amount_cents": -10_00},
            ],
        )
        edits.save_transaction(conn, txn, edit)  # deletes SPL-1
    finally:
        conn.close()

    summary = import_store("Budget", settings)  # would raise SplitConflictError without FD §2.8

    assert summary.counts["transaction_splits"] == EntityCount(0, 5)
    assert summary.counts["transaction_split_tags"] == EntityCount(0, 0)
    assert _query(settings, "SELECT COUNT(*) FROM transaction_split WHERE moneywell_uid = 'SPL-1'")[
        0
    ] == (0,)


def test_reimport_after_deleting_imported_category(env):
    from spend_manager.api.models import BulkCategorize
    from spend_manager.services import catalog, edits

    root, settings = env
    store = default_store()
    write_store(store, root / "Budget")
    import_store("Budget", settings)
    conn = _edit_conn(settings)
    try:
        fuel = _id(conn, "category", "BKT-3")
        spl2 = _id(conn, "transaction_split", "SPL-2")
        txn = _id(conn, "spend_transaction", "TXN-5")
        edits.bulk_categorize(
            conn,
            BulkCategorize.model_validate(
                {
                    "category_id": None,
                    "lines": [{"transaction_id": txn, "split_id": spl2, "expected_version": 1}],
                }
            ),
        )
        catalog.delete_category(conn, fuel)
    finally:
        conn.close()
    add_transaction(store, 20, "TXN-8", ZAMOUNT=-15, ZBUCKET2=3, ZPAYEE="Gas station")
    add_transaction(store, 21, "TXN-9", ZAMOUNT=-25, ZBUCKET2=3, ZPAYEE="Gas station 2")
    write_store(store, root / "Budget2")

    summary = import_store("Budget2", settings)

    assert summary.counts["categories"] == EntityCount(0, 3)
    assert _query(settings, "SELECT COUNT(*) FROM category WHERE moneywell_uid = 'BKT-3'")[0] == (
        0,
    )
    assert _query(
        settings, "SELECT category_id FROM spend_transaction WHERE moneywell_uid = 'TXN-8'"
    ) == [(None,)]
    assert (
        "category 'Auto: Fuel' was deleted in Spend Manager; 2 new lines imported uncategorized"
        in (summary.warnings)
    )


def test_reimport_after_tag_rename_and_field_edits(env):
    from spend_manager.api.models import TagUpdate
    from spend_manager.services import catalog, edits

    root, settings = env
    write_store(default_store(), root / "Budget")
    import_store("Budget", settings)
    conn = _edit_conn(settings)
    try:
        christmas = conn.execute("SELECT id FROM tag WHERE name = 'Christmas'").fetchone()[0]
        catalog.update_tag(conn, christmas, TagUpdate(name="Holidays"))
        txn = _id(conn, "spend_transaction", "TXN-2")
        edits.save_transaction(conn, txn, _full_edit(conn, txn, payee="Edited", memo="mine"))
    finally:
        conn.close()

    summary = import_store("Budget", settings)

    # CR-1: the old name comes back as an (empty) tag; nothing fails.
    assert summary.counts["tags"] == EntityCount(1, 1)
    assert _query(settings, "SELECT name FROM tag ORDER BY name") == [
        ("Christmas",),
        ("Haircut",),
        ("Holidays",),
    ]
    assert _query(
        settings, "SELECT payee, memo FROM spend_transaction WHERE moneywell_uid = 'TXN-2'"
    ) == [("Edited", "mine")]


# --- Payee defaults (2026-12-24-payee-default-categories unit 1 FD IM-1..IM-5) -----------


def _category_of(settings: Settings, uid: str) -> str | None:
    rows = _query(
        settings,
        "SELECT c.name FROM spend_transaction t LEFT JOIN category c ON c.id = t.category_id"
        f" WHERE t.moneywell_uid = '{uid}'",
    )
    return rows[0][0]


def _add_defaults(settings: Settings, defaults: dict[str, list[str]]) -> None:
    from spend_manager.api.models import PayeeDefaultCreate
    from spend_manager.services import payee_defaults

    conn = _edit_conn(settings)
    try:
        for name, bucket_uids in defaults.items():
            ids = [_id(conn, "category", uid) for uid in bucket_uids]
            payee_defaults.create_default(
                conn, PayeeDefaultCreate(display_name=name, category_ids=ids)
            )
    finally:
        conn.close()


def test_import_applies_single_payee_defaults(env):
    root, settings = env
    store = default_store()
    write_store(store, root / "V1")
    first = import_store("V1", settings)
    assert first.payee_defaults_applied == 0
    _add_defaults(
        settings,
        {
            "Gas Station": ["BKT-3"],
            "Big Box": ["BKT-2", "BKT-3"],
            "No Default": [],
            "Card payment": ["BKT-2"],
        },
    )
    add_transaction(store, 20, "TXN-20", ZAMOUNT=-40, ZPAYEE="GAS STATION #12")
    add_transaction(store, 21, "TXN-21", ZAMOUNT=-41, ZBUCKET2=2, ZPAYEE="Gas Station 99")
    add_transaction(store, 22, "TXN-22", ZAMOUNT=-42, ZPAYEE="Big Box")
    add_transaction(store, 23, "TXN-23", ZAMOUNT=-43, ZPAYEE="No Default")
    add_transaction(store, 24, "TXN-24", ZAMOUNT=-44, ZPAYEE="Gas Station")
    add_transaction(store, 25, "SPL-25", ZAMOUNT=-44, ZSPLITPARENT=24, ZPAYEE="Gas Station")
    add_transaction(store, 26, "TXN-26", ZAMOUNT=-46, ZPAYEE="Unknown Shop")
    add_transaction(store, 27, "TXN-27", ZAMOUNT=-47, ZPAYEE=None)
    write_store(store, root / "V2")

    summary = import_store("V2", settings)

    assert summary.payee_defaults_applied == 1
    assert _category_of(settings, "TXN-20") == "Auto: Fuel"  # single default applied
    assert _category_of(settings, "TXN-21") == "Groceries"  # MoneyWell's category kept
    assert _category_of(settings, "TXN-22") is None  # several defaults: stored only
    assert _category_of(settings, "TXN-23") is None  # no default
    assert _category_of(settings, "TXN-24") is None  # split parent untouched
    assert _query(
        settings, "SELECT category_id FROM transaction_split WHERE moneywell_uid = 'SPL-25'"
    ) == [(None,)]
    assert _category_of(settings, "TXN-26") is None
    assert _category_of(settings, "TXN-27") is None
    assert _category_of(settings, "TXN-3") is None  # existing lines are never changed
    assert _query(settings, "SELECT COUNT(*) FROM payee_default")[0] == (4,)  # no new entries


def test_payee_default_rescues_line_of_deleted_category(env):
    from spend_manager.services import catalog

    root, settings = env
    store = default_store()
    store["buckets"].append(
        {"Z_PK": 4, "ZUNIQUEID": "BKT-4", "ZNAME": "Dining", "ZTYPE": 2, "ZSEQUENCE": 3}
    )
    write_store(store, root / "V1")
    import_store("V1", settings)
    conn = _edit_conn(settings)
    try:
        catalog.delete_category(conn, _id(conn, "category", "BKT-4"))
    finally:
        conn.close()
    _add_defaults(settings, {"Diner": ["BKT-2"]})
    add_transaction(store, 30, "TXN-30", ZAMOUNT=-30, ZBUCKET2=4, ZPAYEE="DINER #5")
    add_transaction(store, 31, "TXN-31", ZAMOUNT=-31, ZBUCKET2=4, ZPAYEE="Cafe")
    write_store(store, root / "V2")

    summary = import_store("V2", settings)

    assert summary.payee_defaults_applied == 1
    assert _category_of(settings, "TXN-30") == "Groceries"
    assert _category_of(settings, "TXN-31") is None
    assert (
        "category 'Dining' was deleted in Spend Manager; 1 new line imported uncategorized"
        in summary.warnings
    )


def test_failure_while_applying_defaults_rolls_back_the_import(env, monkeypatch):
    from spend_manager.services import moneywell_store_import as module

    root, settings = env
    store = default_store()
    write_store(store, root / "V1")
    import_store("V1", settings)
    _add_defaults(settings, {"Gas Station": ["BKT-3"]})
    add_transaction(store, 20, "TXN-20", ZAMOUNT=-40, ZPAYEE="Gas Station")
    write_store(store, root / "V2")
    before = _table_counts(settings)

    def boom(_payee):
        raise RuntimeError("normalization failed")

    monkeypatch.setattr(module, "payee_key", boom)
    with pytest.raises(RuntimeError):
        import_store("V2", settings)

    assert _table_counts(settings) == before
