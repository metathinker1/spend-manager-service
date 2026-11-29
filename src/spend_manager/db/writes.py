"""Write SQL for the edit API (2026-11-03-transactions-inline-edit unit 1 FD §1, §2).

Thin, parameterized helpers. Every function runs inside the caller's
transaction (see ``write_transaction``); nothing here commits. Table and
column names are never taken from input: they come from the fixed whitelists
below. History values are stored as JSON text (FD §1.2).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any, Literal

from spend_manager.db.schema import utc_now_iso

logger = logging.getLogger(__name__)

ChangeSetKind = Literal["row_edit", "bulk_categorize", "undo", "category", "tag"]
HistoryEntity = Literal["transaction", "split", "transaction_tag", "split_tag", "category", "tag"]
IgnoredEntity = Literal["transaction_split", "category"]

TRANSACTION_COLUMNS = frozenset({"payee", "memo", "category_id", "is_split"})
SPLIT_COLUMNS = frozenset({"category_id", "memo", "amount_cents", "sequence"})
CATEGORY_COLUMNS = frozenset({"name", "is_hidden"})
SPLIT_SNAPSHOT_COLUMNS = (
    "id",
    "moneywell_uid",
    "spend_transaction_id",
    "category_id",
    "amount_cents",
    "memo",
    "sequence",
    "updated_at",
)
_TAG_LINK_TABLES = {
    "transaction_tag": ("transaction_tag", "spend_transaction_id"),
    "split_tag": ("transaction_split_tag", "transaction_split_id"),
}


# --- Transactions and change sets ---------------------------------------------


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """``BEGIN IMMEDIATE`` … ``COMMIT``; any exception rolls everything back."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error as exc:  # never hide the original error
            logger.warning("ROLLBACK failed after an edit error: %s", exc)
        raise
    conn.execute("COMMIT")


def new_change_set(conn: sqlite3.Connection, kind: ChangeSetKind, undoes: int | None = None) -> int:
    cursor = conn.execute(
        "INSERT INTO change_set (kind, created_at, undoes_change_set_id) VALUES (?, ?, ?)",
        (kind, utc_now_iso(), undoes),
    )
    return int(cursor.lastrowid)


def get_change_set(conn: sqlite3.Connection, change_set_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT id, kind, created_at, undoes_change_set_id, undone_by_change_set_id"
        " FROM change_set WHERE id = ?",
        (change_set_id,),
    ).fetchone()


def mark_undone(conn: sqlite3.Connection, change_set_id: int, undone_by: int) -> None:
    conn.execute(
        "UPDATE change_set SET undone_by_change_set_id = ? WHERE id = ?",
        (undone_by, change_set_id),
    )


def record(
    conn: sqlite3.Connection,
    change_set_id: int,
    *,
    transaction_id: int | None,
    entity: HistoryEntity,
    entity_id: int,
    action: Literal["update", "insert", "delete"],
    field: str | None = None,
    old: Any = None,
    new: Any = None,
) -> None:
    """One ``edit_history`` row; ``old`` / ``new`` are stored as JSON."""
    conn.execute(
        "INSERT INTO edit_history (change_set_id, spend_transaction_id, entity, entity_id,"
        " action, field, old_value, new_value) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            change_set_id,
            transaction_id,
            entity,
            entity_id,
            action,
            field,
            json.dumps(old),
            json.dumps(new),
        ),
    )


def change_set_history(conn: sqlite3.Connection, change_set_id: int) -> list[sqlite3.Row]:
    """History rows of one change set, in the order they were written."""
    return conn.execute(
        "SELECT id, spend_transaction_id, entity, entity_id, action, field, old_value, new_value"
        " FROM edit_history WHERE change_set_id = ? ORDER BY id",
        (change_set_id,),
    ).fetchall()


def history_for_transaction(
    conn: sqlite3.Connection, transaction_id: int, limit: int = 500
) -> list[sqlite3.Row]:
    """History of a transaction and its splits, newest first."""
    return conn.execute(
        "SELECT h.change_set_id, c.created_at AS at, c.kind, h.entity, h.entity_id, h.action,"
        " h.field, h.old_value, h.new_value"
        " FROM edit_history h JOIN change_set c ON c.id = h.change_set_id"
        " WHERE h.spend_transaction_id = ? ORDER BY h.id DESC LIMIT ?",
        (transaction_id, limit),
    ).fetchall()


# --- Transactions and splits ----------------------------------------------------


def get_transaction(conn: sqlite3.Connection, transaction_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT id, moneywell_uid, account_id, category_id, date, type, amount_cents, payee,"
        " memo, is_split, version, updated_at FROM spend_transaction WHERE id = ?",
        (transaction_id,),
    ).fetchone()


def get_transactions(conn: sqlite3.Connection, ids: Iterable[int]) -> dict[int, sqlite3.Row]:
    ids = list(ids)
    if not ids:
        return {}
    rows = conn.execute(
        "SELECT id, category_id, type, amount_cents, is_split, version FROM spend_transaction"
        f" WHERE id IN ({_placeholders(ids)})",
        ids,
    ).fetchall()
    return {row["id"]: row for row in rows}


def get_splits(conn: sqlite3.Connection, transaction_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        f"SELECT {', '.join(SPLIT_SNAPSHOT_COLUMNS)} FROM transaction_split"
        " WHERE spend_transaction_id = ? ORDER BY sequence, id",
        (transaction_id,),
    ).fetchall()


def get_splits_by_id(conn: sqlite3.Connection, ids: Iterable[int]) -> dict[int, sqlite3.Row]:
    ids = list(ids)
    if not ids:
        return {}
    rows = conn.execute(
        f"SELECT {', '.join(SPLIT_SNAPSHOT_COLUMNS)} FROM transaction_split"
        f" WHERE id IN ({_placeholders(ids)})",
        ids,
    ).fetchall()
    return {row["id"]: row for row in rows}


def bump_version(conn: sqlite3.Connection, transaction_id: int, now: str) -> tuple[int, int]:
    """Increment the transaction's version; return ``(old, new)``."""
    (old,) = conn.execute(
        "SELECT version FROM spend_transaction WHERE id = ?", (transaction_id,)
    ).fetchone()
    conn.execute(
        "UPDATE spend_transaction SET version = version + 1, updated_at = ? WHERE id = ?",
        (now, transaction_id),
    )
    return old, old + 1


def update_transaction(conn: sqlite3.Connection, transaction_id: int, fields: dict) -> None:
    """Set several columns in **one** statement (keeps the split-parent CHECK satisfied)."""
    if not fields:
        return
    _check_columns(fields, TRANSACTION_COLUMNS)
    assignments = ", ".join(f"{column} = ?" for column in fields)
    conn.execute(
        f"UPDATE spend_transaction SET {assignments} WHERE id = ?",
        [*fields.values(), transaction_id],
    )


def split_id_exists(conn: sqlite3.Connection, split_id: int) -> bool:
    row = conn.execute("SELECT 1 FROM transaction_split WHERE id = ?", (split_id,)).fetchone()
    return row is not None


def insert_split(conn: sqlite3.Connection, values: dict) -> int:
    """Insert a split; ``values`` may contain ``id`` and ``moneywell_uid`` (used by undo)."""
    _check_columns(values, set(SPLIT_SNAPSHOT_COLUMNS))
    columns = ", ".join(values)
    cursor = conn.execute(
        f"INSERT INTO transaction_split ({columns}) VALUES ({_placeholders(values)})",
        list(values.values()),
    )
    return int(cursor.lastrowid)


def update_split(conn: sqlite3.Connection, split_id: int, fields: dict, now: str) -> None:
    if not fields:
        return
    _check_columns(fields, SPLIT_COLUMNS)
    assignments = ", ".join(f"{column} = ?" for column in fields)
    conn.execute(
        f"UPDATE transaction_split SET {assignments}, updated_at = ? WHERE id = ?",
        [*fields.values(), now, split_id],
    )


def touch_split(conn: sqlite3.Connection, split_id: int, now: str) -> None:
    conn.execute("UPDATE transaction_split SET updated_at = ? WHERE id = ?", (now, split_id))


def delete_split(conn: sqlite3.Connection, split_id: int) -> None:
    """Delete a split; its tag links go with it (FK cascade)."""
    conn.execute("DELETE FROM transaction_split WHERE id = ?", (split_id,))


def split_snapshot(conn: sqlite3.Connection, split: sqlite3.Row) -> dict:
    """The full split row plus its tag ids, as stored in history (FD §1.2)."""
    snapshot = {column: split[column] for column in SPLIT_SNAPSHOT_COLUMNS}
    snapshot["tag_ids"] = sorted(tag_link_ids(conn, "split_tag", split["id"]))
    return snapshot


# --- Tags -----------------------------------------------------------------------


def tag_link_ids(
    conn: sqlite3.Connection, entity: Literal["transaction_tag", "split_tag"], owner_id: int
) -> set[int]:
    table, column = _TAG_LINK_TABLES[entity]
    rows = conn.execute(f"SELECT tag_id FROM {table} WHERE {column} = ?", (owner_id,))
    return {row[0] for row in rows}


def add_tag_links(
    conn: sqlite3.Connection,
    entity: Literal["transaction_tag", "split_tag"],
    owner_id: int,
    tag_ids: Iterable[int],
) -> None:
    table, column = _TAG_LINK_TABLES[entity]
    conn.executemany(
        f"INSERT OR IGNORE INTO {table} ({column}, tag_id) VALUES (?, ?)",
        [(owner_id, tag_id) for tag_id in tag_ids],
    )


def remove_tag_links(
    conn: sqlite3.Connection,
    entity: Literal["transaction_tag", "split_tag"],
    owner_id: int,
    tag_ids: Iterable[int],
) -> None:
    table, column = _TAG_LINK_TABLES[entity]
    conn.executemany(
        f"DELETE FROM {table} WHERE {column} = ? AND tag_id = ?",
        [(owner_id, tag_id) for tag_id in tag_ids],
    )


def tags_by_lower_name(conn: sqlite3.Connection) -> dict[str, int]:
    """``lower(name) -> id`` (first id wins if names differ only in case)."""
    result: dict[str, int] = {}
    for tag_id, name in conn.execute("SELECT id, name FROM tag ORDER BY id"):
        result.setdefault(name.lower(), tag_id)
    return result


def get_tag(conn: sqlite3.Connection, tag_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT id, name FROM tag WHERE id = ?", (tag_id,)).fetchone()


def insert_tag(conn: sqlite3.Connection, name: str) -> int:
    return int(conn.execute("INSERT INTO tag (name) VALUES (?)", (name,)).lastrowid)


def rename_tag(conn: sqlite3.Connection, tag_id: int, name: str) -> None:
    conn.execute("UPDATE tag SET name = ? WHERE id = ?", (name, tag_id))


def delete_tag(conn: sqlite3.Connection, tag_id: int) -> None:
    conn.execute("DELETE FROM tag WHERE id = ?", (tag_id,))


def tag_name_taken(conn: sqlite3.Connection, name: str, exclude_id: int | None = None) -> bool:
    row = conn.execute(
        "SELECT 1 FROM tag WHERE lower(name) = lower(?) AND id IS NOT ?", (name, exclude_id)
    ).fetchone()
    return row is not None


def tag_line_count(conn: sqlite3.Connection, tag_id: int) -> int:
    (count,) = conn.execute(
        "SELECT (SELECT COUNT(*) FROM transaction_tag WHERE tag_id = ?)"
        " + (SELECT COUNT(*) FROM transaction_split_tag WHERE tag_id = ?)",
        (tag_id, tag_id),
    ).fetchone()
    return count


# --- Categories -----------------------------------------------------------------


def get_category(conn: sqlite3.Connection, category_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT id, moneywell_uid, name, type, is_hidden, sequence FROM category WHERE id = ?",
        (category_id,),
    ).fetchone()


def existing_ids(
    conn: sqlite3.Connection, table: Literal["category", "tag"], ids: Iterable[int]
) -> set[int]:
    if table not in ("category", "tag"):
        raise ValueError(f"unsupported table: {table}")
    ids = list(set(ids))
    if not ids:
        return set()
    rows = conn.execute(f"SELECT id FROM {table} WHERE id IN ({_placeholders(ids)})", ids)
    return {row[0] for row in rows}


def insert_category(conn: sqlite3.Connection, name: str, type_: str) -> int:
    (sequence,) = conn.execute(
        "SELECT COALESCE(MAX(sequence), 0) + 1 FROM category WHERE type = ?", (type_,)
    ).fetchone()
    cursor = conn.execute(
        "INSERT INTO category (name, type, is_hidden, sequence) VALUES (?, ?, 0, ?)",
        (name, type_, sequence),
    )
    return int(cursor.lastrowid)


def update_category(conn: sqlite3.Connection, category_id: int, fields: dict) -> None:
    if not fields:
        return
    _check_columns(fields, CATEGORY_COLUMNS)
    assignments = ", ".join(f"{column} = ?" for column in fields)
    conn.execute(f"UPDATE category SET {assignments} WHERE id = ?", [*fields.values(), category_id])


def delete_category(conn: sqlite3.Connection, category_id: int) -> None:
    conn.execute("DELETE FROM category WHERE id = ?", (category_id,))


def category_name_taken(
    conn: sqlite3.Connection, name: str, type_: str, exclude_id: int | None = None
) -> bool:
    row = conn.execute(
        "SELECT 1 FROM category WHERE lower(name) = lower(?) AND type = ? AND id IS NOT ?",
        (name, type_, exclude_id),
    ).fetchone()
    return row is not None


def category_line_count(conn: sqlite3.Connection, category_id: int) -> int:
    """Lines (``category_line``) using the category, plus split parents (always 0)."""
    (count,) = conn.execute(
        "SELECT COUNT(*) FROM category_line WHERE category_id = ?", (category_id,)
    ).fetchone()
    return count


# --- Ignored MoneyWell ids ---------------------------------------------------------


def ignore_moneywell_uid(conn: sqlite3.Connection, entity: IgnoredEntity, uid: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO ignored_moneywell_id (entity, moneywell_uid, ignored_at)"
        " VALUES (?, ?, ?)",
        (entity, uid, utc_now_iso()),
    )


def unignore_moneywell_uid(conn: sqlite3.Connection, entity: IgnoredEntity, uid: str) -> None:
    conn.execute(
        "DELETE FROM ignored_moneywell_id WHERE entity = ? AND moneywell_uid = ?", (entity, uid)
    )


def ignored_uids(conn: sqlite3.Connection, entity: IgnoredEntity) -> set[str]:
    rows = conn.execute(
        "SELECT moneywell_uid FROM ignored_moneywell_id WHERE entity = ?", (entity,)
    )
    return {row[0] for row in rows}


# --- Helpers -------------------------------------------------------------------------


def _placeholders(values: Iterable[object]) -> str:
    return ", ".join("?" * len(list(values)))


def _check_columns(fields: dict, allowed: Iterable[str]) -> None:
    unknown = set(fields) - set(allowed)
    if unknown:
        raise ValueError(f"unsupported columns: {sorted(unknown)}")
