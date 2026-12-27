"""Read-only SQL for the read API (2026-10-31-spend-manager-ui Functional Design §2, §3).

Every query reads ``category_line`` (one row per non-split transaction or
split, never a split parent) through ``LINE_FROM`` and filters it with
``line_predicate`` — the single definition of which lines match a filter
(BR-1). The transaction page, its summary, the CSV export and the reports all
use it, so a report cell always equals the total of its drill-down list.

All values are bound as ``?`` parameters; WHERE clauses are assembled only
from the fixed fragments below. Functions return ``sqlite3.Row`` objects
(see ``open_read_db``) whose column names match the API model fields.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

LINE_FROM = """
FROM category_line l
JOIN spend_transaction t ON t.id = l.spend_transaction_id
LEFT JOIN category c ON c.id = l.category_id
"""

# A line is a transfer when its own category is named "Transfer" (CR-2).
IS_TRANSFER = "(CASE WHEN lower(c.name) = 'transfer' THEN 1 ELSE 0 END)"

_CSV_FETCH_SIZE = 500


@dataclass(frozen=True)
class LineFilter:
    """Which lines match (BR-1). Empty tuples / ``None`` mean "no condition"."""

    date_from: dt.date | None = None
    date_to: dt.date | None = None
    account_ids: tuple[int, ...] = ()
    category_ids: tuple[int, ...] = ()
    uncategorized: bool = False
    include_transfers: bool = False
    q: str | None = None
    payee_keys: tuple[str, ...] = ()  # normalized, see services.payee_keys


def line_predicate(f: LineFilter) -> tuple[str, list[object]]:
    """SQL condition over ``LINE_FROM`` aliases plus its parameters (BR-1)."""
    clauses: list[str] = []
    params: list[object] = []
    if f.date_from is not None:
        clauses.append("l.date >= ?")
        params.append(f.date_from.isoformat())
    if f.date_to is not None:
        clauses.append("l.date <= ?")
        params.append(f.date_to.isoformat())
    if f.account_ids:
        clauses.append(f"l.account_id IN ({_placeholders(f.account_ids)})")
        params.extend(f.account_ids)
    if f.payee_keys:
        # payee_key() is registered on every connection by db.schema.
        clauses.append(f"payee_key(l.payee) IN ({_placeholders(f.payee_keys)})")
        params.extend(f.payee_keys)
    category_parts: list[str] = []
    if f.category_ids:
        category_parts.append(f"l.category_id IN ({_placeholders(f.category_ids)})")
        params.extend(f.category_ids)
    if f.uncategorized:
        category_parts.append("l.category_id IS NULL")
    if category_parts:
        clauses.append("(" + " OR ".join(category_parts) + ")")
    if not f.include_transfers:
        clauses.append(f"{IS_TRANSFER} = 0")
    if f.q:
        # instr, not LIKE: '%' and '_' in the search text are literal.
        clauses.append(
            "(instr(lower(t.payee), lower(?)) > 0"
            " OR instr(lower(t.memo), lower(?)) > 0"
            " OR instr(lower(l.memo), lower(?)) > 0)"
        )
        params.extend([f.q, f.q, f.q])
    return (" AND ".join(clauses) or "1 = 1"), params


@contextmanager
def read_snapshot(conn: sqlite3.Connection) -> Iterator[None]:
    """Run several queries against one consistent view of the database."""
    conn.execute("BEGIN")
    try:
        yield
    finally:
        conn.execute("COMMIT")


def count_matching_transactions(conn: sqlite3.Connection, f: LineFilter) -> int:
    where, params = line_predicate(f)
    sql = f"SELECT COUNT(DISTINCT l.spend_transaction_id) {LINE_FROM} WHERE {where}"
    return conn.execute(sql, params).fetchone()[0]


def matching_transaction_ids(
    conn: sqlite3.Connection, f: LineFilter, limit: int, offset: int
) -> list[int]:
    """Ids of transactions with at least one matching line, newest first."""
    where, params = line_predicate(f)
    sql = f"""
        SELECT o.id FROM spend_transaction o
        WHERE o.id IN (SELECT l.spend_transaction_id {LINE_FROM} WHERE {where})
        ORDER BY o.date DESC, o.id DESC
        LIMIT ? OFFSET ?
    """
    return [row[0] for row in conn.execute(sql, [*params, limit, offset])]


def covered_transactions(conn: sqlite3.Connection, f: LineFilter) -> list[sqlite3.Row]:
    """Uncategorized, non-split transactions matching ``f``, in list order.

    Rows carry ``id``, ``version`` and ``position``, the 0-based place in the
    whole filtered list (the order of ``matching_transaction_ids``).
    """
    where, params = line_predicate(f)
    sql = f"""
        WITH listed AS (
            SELECT o.id, ROW_NUMBER() OVER (ORDER BY o.date DESC, o.id DESC) - 1 AS position
            FROM spend_transaction o
            WHERE o.id IN (SELECT l.spend_transaction_id {LINE_FROM} WHERE {where})
        )
        SELECT t.id, t.version, x.position
        FROM listed x JOIN spend_transaction t ON t.id = x.id
        WHERE t.is_split = 0 AND t.category_id IS NULL
        ORDER BY x.position
    """
    return conn.execute(sql, params).fetchall()


def payee_usage(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """One row per raw payee text: transactions, split ones and the latest one.

    ``latest`` sorts by date, then transaction id.
    """
    return conn.execute(
        """
        SELECT payee, COUNT(*) AS transaction_count, SUM(is_split) AS split_count,
               MAX(date || printf('%020d', id)) AS latest
        FROM spend_transaction
        WHERE payee IS NOT NULL
        GROUP BY payee
        """
    ).fetchall()


def load_transactions(conn: sqlite3.Connection, ids: Sequence[int]) -> list[sqlite3.Row]:
    if not ids:
        return []
    sql = f"""
        SELECT t.id, t.date, t.account_id, a.name AS account_name, t.type, t.payee, t.memo,
               t.amount_cents, t.category_id, c.name AS category_name, t.is_split,
               t.version, t.updated_at,
               (CASE WHEN t.is_split = 0 AND lower(c.name) = 'transfer' THEN 1 ELSE 0 END)
                   AS is_transfer
        FROM spend_transaction t
        JOIN account a ON a.id = t.account_id
        LEFT JOIN category c ON c.id = t.category_id
        WHERE t.id IN ({_placeholders(ids)})
        ORDER BY t.date DESC, t.id DESC
    """
    return conn.execute(sql, list(ids)).fetchall()


def load_splits(
    conn: sqlite3.Connection, transaction_ids: Sequence[int], f: LineFilter
) -> list[sqlite3.Row]:
    """All splits of the given transactions; ``matches`` = the split line matches ``f``."""
    if not transaction_ids:
        return []
    where, params = line_predicate(f)
    sql = f"""
        SELECT l.transaction_split_id AS id, l.spend_transaction_id, l.category_id,
               c.name AS category_name, l.memo, l.amount_cents,
               {IS_TRANSFER} AS is_transfer,
               (CASE WHEN {where} THEN 1 ELSE 0 END) AS matches
        {LINE_FROM}
        JOIN transaction_split s ON s.id = l.transaction_split_id
        WHERE l.spend_transaction_id IN ({_placeholders(transaction_ids)})
        ORDER BY l.spend_transaction_id, s.sequence, s.id
    """
    return conn.execute(sql, [*params, *transaction_ids]).fetchall()


def summarize_matching_lines(conn: sqlite3.Connection, f: LineFilter) -> tuple[int, int]:
    """(count, signed total in cents) of the matching lines."""
    where, params = line_predicate(f)
    sql = f"SELECT COUNT(*), COALESCE(SUM(l.amount_cents), 0) {LINE_FROM} WHERE {where}"
    count, total = conn.execute(sql, params).fetchone()
    return count, total


def iter_matching_lines(conn: sqlite3.Connection, f: LineFilter) -> Iterator[sqlite3.Row]:
    """Every matching line for the CSV export (BR-5), in list order."""
    where, params = line_predicate(f)
    sql = f"""
        SELECT l.date, a.name AS account, t.payee, t.type, c.name AS category, l.memo,
               l.amount_cents, l.spend_transaction_id AS transaction_id,
               l.transaction_split_id AS split_id, {IS_TRANSFER} AS is_transfer
        {LINE_FROM}
        JOIN account a ON a.id = l.account_id
        LEFT JOIN transaction_split s ON s.id = l.transaction_split_id
        WHERE {where}
        ORDER BY l.date DESC, l.spend_transaction_id DESC, s.sequence, s.id
    """
    cursor = conn.execute(sql, params)
    try:
        while rows := cursor.fetchmany(_CSV_FETCH_SIZE):
            yield from rows
    finally:
        cursor.close()


def transaction_date_bounds(conn: sqlite3.Connection) -> tuple[dt.date | None, dt.date | None]:
    """Earliest and latest transaction date, or ``(None, None)`` when there are none."""
    first, last = conn.execute("SELECT MIN(date), MAX(date) FROM spend_transaction").fetchone()
    if first is None:
        return None, None
    return dt.date.fromisoformat(first), dt.date.fromisoformat(last)


def spending_rows(
    conn: sqlite3.Connection, date_from: dt.date, date_to: dt.date, *, by_month: bool = False
) -> list[sqlite3.Row]:
    """Spending (−SUM of cents) per expense category or uncategorized (BR-3).

    Uses BR-1 with transfers excluded; income-category lines are left out.
    With ``by_month`` there is one row per category and ``YYYY-MM`` month.
    """
    where, params = line_predicate(LineFilter(date_from=date_from, date_to=date_to))
    month_column = ", substr(l.date, 1, 7) AS month" if by_month else ""
    month_group = ", substr(l.date, 1, 7)" if by_month else ""
    sql = f"""
        SELECT l.category_id, c.name AS category_name{month_column},
               -SUM(l.amount_cents) AS spending_cents, COUNT(*) AS line_count
        {LINE_FROM}
        WHERE {where} AND (l.category_id IS NULL OR c.type = 'expense')
        GROUP BY l.category_id{month_group}
    """
    return conn.execute(sql, params).fetchall()


def load_tags(
    conn: sqlite3.Connection, transaction_ids: Sequence[int]
) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
    """Tag refs of the given transactions and of their splits, ordered by tag name.

    Returns ``(transaction_tags, split_tags)``; rows carry ``owner_id``, ``id``, ``name``.
    """
    if not transaction_ids:
        return [], []
    marks = _placeholders(transaction_ids)
    transaction_tags = conn.execute(
        f"""
        SELECT tt.spend_transaction_id AS owner_id, g.id, g.name
        FROM transaction_tag tt JOIN tag g ON g.id = tt.tag_id
        WHERE tt.spend_transaction_id IN ({marks})
        ORDER BY lower(g.name), g.id
        """,
        list(transaction_ids),
    ).fetchall()
    split_tags = conn.execute(
        f"""
        SELECT st.transaction_split_id AS owner_id, g.id, g.name
        FROM transaction_split_tag st
        JOIN tag g ON g.id = st.tag_id
        JOIN transaction_split s ON s.id = st.transaction_split_id
        WHERE s.spend_transaction_id IN ({marks})
        ORDER BY lower(g.name), g.id
        """,
        list(transaction_ids),
    ).fetchall()
    return transaction_tags, split_tags


def list_accounts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, name, type, is_hidden FROM account ORDER BY sequence, name, id"
    ).fetchall()


def list_categories(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """All categories with ``line_count`` (lines of ``category_line`` using each)."""
    return conn.execute(
        """
        SELECT c.id, c.name, c.type, c.is_hidden, COALESCE(u.n, 0) AS line_count
        FROM category c
        LEFT JOIN (SELECT category_id, COUNT(*) AS n FROM category_line
                   WHERE category_id IS NOT NULL GROUP BY category_id) u
               ON u.category_id = c.id
        ORDER BY c.type, c.sequence, c.name, c.id
        """
    ).fetchall()


def get_category_row(conn: sqlite3.Connection, category_id: int) -> sqlite3.Row | None:
    """One category in the shape of ``list_categories``."""
    return conn.execute(
        """
        SELECT c.id, c.name, c.type, c.is_hidden,
               (SELECT COUNT(*) FROM category_line l WHERE l.category_id = c.id) AS line_count
        FROM category c WHERE c.id = ?
        """,
        (category_id,),
    ).fetchone()


def list_tags(conn: sqlite3.Connection, tag_id: int | None = None) -> list[sqlite3.Row]:
    """All tags (or one) with ``line_count`` (transaction links + split links), by name."""
    where = "WHERE g.id = ?" if tag_id is not None else ""
    params = [tag_id] if tag_id is not None else []
    return conn.execute(
        f"""
        SELECT g.id, g.name,
               (SELECT COUNT(*) FROM transaction_tag tt WHERE tt.tag_id = g.id)
             + (SELECT COUNT(*) FROM transaction_split_tag st WHERE st.tag_id = g.id)
               AS line_count
        FROM tag g {where}
        ORDER BY lower(g.name), g.id
        """,
        params,
    ).fetchall()


def _placeholders(values: Sequence[object]) -> str:
    return ", ".join("?" * len(values))
