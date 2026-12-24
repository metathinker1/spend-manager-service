"""Import a MoneyWell ``persistentStore`` into the Spend Manager database.

Orchestrates Functional Design §1.1: resolve source → read → validate →
open DB → one transaction { budget guard → insert-only plan → writes } →
commit. Any error rolls the whole import back (NFR-2).

Re-imports are insert-only (FR-9): rows already present (by MoneyWell unique
id, or name for tags) are skipped, never updated or deleted, because the
Spend Manager database is the system of record after the first import.

Rows deleted in Spend Manager (2026-11-03-transactions-inline-edit FD §2.8):
MoneyWell splits and categories whose uid is in ``ignored_moneywell_id`` are
skipped — never inserted and never treated as a split conflict. New lines that
reference an ignored category import uncategorized, with a warning.

Payee defaults (2026-12-24-payee-default-categories unit 1 FD §2 IM-1..IM-5):
a new, non-split transaction that would import uncategorized gets its payee's
default category when the payee has exactly one default.

Environments (2026-10-17-sqlite-cloud-production-db FD v2 §1.7): in
production the service never runs DDL — it only checks the schema version;
after every successful import a backup is taken (§1.3). A backup failure
never undoes or fails the committed import.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from typing import Literal

from spend_manager.config import Settings
from spend_manager.db import payee_defaults as payee_db
from spend_manager.db import repository as repo
from spend_manager.db import writes
from spend_manager.db.backup import create_backup
from spend_manager.db.schema import (
    ensure_schema,
    open_db,
    require_current_schema,
    utc_now_iso,
)
from spend_manager.exceptions import BackupError, BudgetMismatchError, SplitConflictError
from spend_manager.moneywell_store.convert import (
    ConvertedSnapshot,
    NewTransaction,
    validate_snapshot,
)
from spend_manager.moneywell_store.reader import read_store
from spend_manager.moneywell_store.source import resolve_store
from spend_manager.services.payee_keys import payee_key

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EntityCount:
    inserted: int
    skipped_existing: int


@dataclass(frozen=True)
class BackupOutcome:
    status: Literal["created", "skipped_unchanged", "failed", "disabled"]
    file: str | None = None


@dataclass(frozen=True)
class ImportSummary:
    moneywell_budget_id: str
    counts: dict[str, EntityCount]
    warnings: list[str]
    backup: BackupOutcome = field(default_factory=lambda: BackupOutcome("disabled"))
    payee_defaults_applied: int = 0


def import_store(budget_folder: str, settings: Settings) -> ImportSummary:
    """Import the MoneyWell store named by ``budget_folder``.

    Raises:
        SourceNotFoundError: the store could not be found (404).
        ImportRejectedError: invalid source, unsupported layout, validation
            anomalies, budget mismatch, or split conflict (400). Nothing is
            written.
    """
    with resolve_store(settings.store_root, budget_folder) as store_path:
        snapshot = read_store(store_path)
    converted = validate_snapshot(snapshot)

    warnings = list(converted.warnings)
    conn = open_db(settings.db_path)
    try:
        if settings.is_production:
            require_current_schema(conn, settings.environment.value)
        else:
            ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            _check_budget(conn, converted.budget_id)
            counts, applied = _write(conn, converted, warnings)
            repo.record_import(conn, converted.budget_id, utc_now_iso())
            conn.execute("COMMIT")
        except BaseException:
            _rollback_quietly(conn)
            raise
    finally:
        conn.close()

    backup = _backup_after_import(settings, warnings)

    logger.info(
        "Imported MoneyWell budget %s from %r: %s; %d line(s) categorized by payee defaults",
        converted.budget_id,
        budget_folder,
        ", ".join(f"{k} +{v.inserted}/={v.skipped_existing}" for k, v in counts.items()),
        applied,
    )
    for warning in warnings:
        if warning.startswith("backup failed"):
            continue  # already logged with its traceback
        logger.warning("MoneyWell import: %s", warning)
    return ImportSummary(converted.budget_id, counts, warnings, backup, applied)


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    # A failing ROLLBACK (e.g. the transaction was already aborted) must never
    # replace the exception that caused it.
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error as exc:
        logger.warning("ROLLBACK failed after an import error: %s", exc)


def _backup_after_import(settings: Settings, warnings: list[str]) -> BackupOutcome:
    """Back up after a committed import (FD §1.3). Never raises."""
    if settings.backup_dir is None:
        return BackupOutcome("disabled")
    try:
        result = create_backup(
            settings.db_path,
            settings.backup_dir,
            settings.environment.value,
            keep=settings.spend_manager_backup_keep,
        )
    except (BackupError, OSError) as exc:
        logger.error("Backup after import failed: %s", exc, exc_info=exc)
        warnings.append(f"backup failed: {exc}")
        return BackupOutcome("failed")
    return BackupOutcome(result.status, result.file)


def _check_budget(conn: sqlite3.Connection, budget_id: str) -> None:
    bound = repo.get_bound_budget_id(conn)
    if bound is not None and bound != budget_id:
        raise BudgetMismatchError(budget_id, bound)


def _count(inserted: int, total: int) -> EntityCount:
    return EntityCount(inserted=inserted, skipped_existing=total - inserted)


def _write(
    conn: sqlite3.Connection, data: ConvertedSnapshot, warnings: list[str]
) -> tuple[dict[str, EntityCount], int]:
    """Insert new rows in FK order (FD §1.4 / §1.5).

    Returns per-entity counts and the number of new lines categorized by a
    payee default (IM-1). Appends a warning per ignored category that new
    lines still reference and that stay uncategorized (IM-4).
    """
    existing_txns = repo.existing_uids(conn, "spend_transaction")
    ignored_splits = writes.ignored_uids(conn, "transaction_split")
    ignored_categories = writes.ignored_uids(conn, "category")
    # Splits deleted in Spend Manager count as existing: skipped, never a conflict.
    existing_splits: dict[str, int | None] = dict(repo.existing_uids(conn, "transaction_split"))
    existing_splits.update(dict.fromkeys(ignored_splits - existing_splits.keys()))

    # FR-10: a new split cannot be attached to a transaction imported earlier.
    conflicts = [
        (s.transaction_uid, s.uid)
        for s in data.splits
        if s.uid not in existing_splits and s.transaction_uid in existing_txns
    ]
    if conflicts:
        raise SplitConflictError(conflicts)

    counts: dict[str, EntityCount] = {}

    existing = repo.existing_uids(conn, "account")
    new_accounts = [a for a in data.accounts if a.uid not in existing]
    repo.insert_accounts(conn, new_accounts)
    counts["accounts"] = _count(len(new_accounts), len(data.accounts))
    account_ids = repo.existing_uids(conn, "account")

    existing = repo.existing_uids(conn, "category")
    new_categories = [
        c for c in data.categories if c.uid not in existing and c.uid not in ignored_categories
    ]
    repo.insert_categories(conn, new_categories)
    counts["categories"] = _count(len(new_categories), len(data.categories))
    category_ids = repo.existing_uids(conn, "category")

    existing_tag_names = repo.existing_tags(conn)
    new_tags = [n for n in data.tag_names if n not in existing_tag_names]
    repo.insert_tags(conn, new_tags)
    counts["tags"] = _count(len(new_tags), len(data.tag_names))
    tag_ids = repo.existing_tags(conn)

    ignored_names = {c.uid: c.name for c in data.categories if c.uid in ignored_categories}
    ignored_use: dict[str, int] = {}

    def category_id(uid: str | None) -> int | None:
        if uid is None:
            return None
        if uid in ignored_names:
            ignored_use[uid] = ignored_use.get(uid, 0) + 1
            return None
        return category_ids[uid]

    # IM-1..IM-3: single payee defaults, read inside the import transaction.
    single_defaults = payee_db.single_default_map(conn)
    applied = 0

    def transaction_category_id(t: NewTransaction) -> int | None:
        nonlocal applied
        if t.category_uid is not None and t.category_uid not in ignored_names:
            return category_ids[t.category_uid]
        if not t.is_split and t.payee:
            default = single_defaults.get(payee_key(t.payee))
            if default is not None:
                applied += 1
                return default
        return category_id(t.category_uid)  # None; counts an ignored category (IM-4)

    new_txns = [t for t in data.transactions if t.uid not in existing_txns]
    repo.insert_transactions(
        conn,
        [
            (
                t.uid,
                account_ids[t.account_uid],
                transaction_category_id(t),
                t.date,
                t.type,
                t.amount_cents,
                t.payee,
                t.memo,
                t.is_split,
            )
            for t in new_txns
        ],
    )
    counts["transactions"] = _count(len(new_txns), len(data.transactions))
    txn_ids = repo.existing_uids(conn, "spend_transaction")

    new_splits = [s for s in data.splits if s.uid not in existing_splits]
    repo.insert_splits(
        conn,
        [
            (
                s.uid,
                txn_ids[s.transaction_uid],
                category_id(s.category_uid),
                s.amount_cents,
                s.memo,
                s.sequence,
            )
            for s in new_splits
        ],
    )
    counts["transaction_splits"] = _count(len(new_splits), len(data.splits))
    split_ids = repo.existing_uids(conn, "transaction_split")
    for uid, n in ignored_use.items():
        warnings.append(
            f"category '{ignored_names[uid]}' was deleted in Spend Manager; "
            f"{n} new line{'' if n == 1 else 's'} imported uncategorized"
        )

    # C2: tag links only for rows inserted in this run.
    new_txn_uids = {t.uid for t in new_txns}
    txn_links = {
        (txn_ids[uid], tag_ids[name]) for uid, name in data.transaction_tags if uid in new_txn_uids
    }
    repo.insert_transaction_tags(conn, sorted(txn_links))
    all_txn_links = {(txn_ids[uid], tag_ids[name]) for uid, name in data.transaction_tags}
    counts["transaction_tags"] = _count(len(txn_links), len(all_txn_links))

    new_split_uids = {s.uid for s in new_splits}
    split_links = {
        (split_ids[uid], tag_ids[name]) for uid, name in data.split_tags if uid in new_split_uids
    }
    repo.insert_split_tags(conn, sorted(split_links))
    all_split_links = {
        (split_ids[uid], tag_ids[name]) for uid, name in data.split_tags if uid in split_ids
    }
    counts["transaction_split_tags"] = _count(len(split_links), len(all_split_links))

    return counts, applied
