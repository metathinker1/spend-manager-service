"""SQL for payee default categories (2026-12-24-payee-default-categories unit 1 FD §3.1).

Thin, parameterized helpers; callers own the transaction (see
``writes.write_transaction``). Rows are ``sqlite3.Row`` on API connections.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class Entry:
    id: int
    payee_key: str
    display_name: str
    category_ids: tuple[int, ...]  # ascending
    updated_at: str


def _entries(conn: sqlite3.Connection, where: str = "", params: tuple = ()) -> list[Entry]:
    rows = conn.execute(
        f"""
        SELECT p.id, p.payee_key, p.display_name, p.updated_at,
               (SELECT group_concat(category_id) FROM payee_default_category
                WHERE payee_default_id = p.id) AS category_ids
        FROM payee_default p
        {where}
        ORDER BY p.display_name COLLATE NOCASE, p.id
        """,
        params,
    ).fetchall()
    return [
        Entry(
            id=row[0],
            payee_key=row[1],
            display_name=row[2],
            category_ids=tuple(sorted(int(c) for c in row[4].split(","))) if row[4] else (),
            updated_at=row[3],
        )
        for row in rows
    ]


def list_entries(conn: sqlite3.Connection) -> list[Entry]:
    """Every entry with its categories, by display name (case-insensitive), then id."""
    return _entries(conn)


def get_entry(conn: sqlite3.Connection, entry_id: int) -> Entry | None:
    found = _entries(conn, "WHERE p.id = ?", (entry_id,))
    return found[0] if found else None


def get_entry_by_key(conn: sqlite3.Connection, payee_key: str) -> Entry | None:
    found = _entries(conn, "WHERE p.payee_key = ?", (payee_key,))
    return found[0] if found else None


def insert_entry(conn: sqlite3.Connection, payee_key: str, display_name: str, now: str) -> int:
    cursor = conn.execute(
        "INSERT INTO payee_default (payee_key, display_name, created_at, updated_at)"
        " VALUES (?, ?, ?, ?)",
        (payee_key, display_name, now, now),
    )
    return int(cursor.lastrowid)


def set_categories(conn: sqlite3.Connection, entry_id: int, category_ids: Iterable[int]) -> None:
    """Replace the entry's categories with ``category_ids``."""
    conn.execute("DELETE FROM payee_default_category WHERE payee_default_id = ?", (entry_id,))
    conn.executemany(
        "INSERT INTO payee_default_category (payee_default_id, category_id) VALUES (?, ?)",
        [(entry_id, c) for c in sorted(set(category_ids))],
    )


def update_entry(
    conn: sqlite3.Connection, entry_id: int, now: str, display_name: str | None = None
) -> None:
    """Set ``updated_at`` (and ``display_name`` when given)."""
    if display_name is None:
        conn.execute("UPDATE payee_default SET updated_at = ? WHERE id = ?", (now, entry_id))
    else:
        conn.execute(
            "UPDATE payee_default SET display_name = ?, updated_at = ? WHERE id = ?",
            (display_name, now, entry_id),
        )


def delete_entry(conn: sqlite3.Connection, entry_id: int) -> None:
    conn.execute("DELETE FROM payee_default WHERE id = ?", (entry_id,))  # links cascade


def category_flags(conn: sqlite3.Connection, ids: Iterable[int]) -> dict[int, tuple[str, bool]]:
    """``id -> (name, is_hidden)`` for the ids that exist."""
    ids = sorted(set(ids))
    if not ids:
        return {}
    placeholders = ", ".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT id, name, is_hidden FROM category WHERE id IN ({placeholders})", ids
    ).fetchall()
    return {row[0]: (row[1], bool(row[2])) for row in rows}


def initialization_rows(conn: sqlite3.Connection) -> list[tuple]:
    """Every line with a payee (FD §3.2).

    Tuples: (payee, category_id, is_hidden, date, spend_transaction_id,
    transaction_split_id). ``is_hidden`` is NULL for uncategorized lines.
    """
    return [
        tuple(row)
        for row in conn.execute(
            """
            SELECT l.payee, l.category_id, c.is_hidden, l.date,
                   l.spend_transaction_id, l.transaction_split_id
            FROM category_line l
            LEFT JOIN category c ON c.id = l.category_id
            WHERE l.payee IS NOT NULL
            """
        ).fetchall()
    ]


def single_default_map(conn: sqlite3.Connection) -> dict[str, int]:
    """``payee_key -> category_id`` for entries with exactly one category (IM-1)."""
    rows = conn.execute(
        """
        SELECT p.payee_key, MIN(pc.category_id)
        FROM payee_default p
        JOIN payee_default_category pc ON pc.payee_default_id = p.id
        GROUP BY p.id
        HAVING COUNT(*) = 1
        """
    ).fetchall()
    return {row[0]: row[1] for row in rows}
