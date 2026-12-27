"""Transaction list and CSV lines for the read API (Functional Design §2.2, §2.5, §3.1).

Rows also carry ``version``, ``updated_at`` and tags for editing
(2026-11-03-transactions-inline-edit unit 1 FD §4).
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Iterator, Sequence

from spend_manager.api.models import (
    LineFilterParams,
    SplitRow,
    TagRef,
    TransactionFilter,
    TransactionPage,
    TransactionRow,
)
from spend_manager.db import queries
from spend_manager.db.queries import LineFilter


def get_transaction_page(conn: sqlite3.Connection, f: TransactionFilter) -> TransactionPage:
    """One page of transactions with at least one matching line, plus the line summary.

    Split transactions come with all their splits, each flagged ``matches``.
    """
    lines = f.to_line_filter()
    with queries.read_snapshot(conn):
        total = queries.count_matching_transactions(conn, lines)
        ids = queries.matching_transaction_ids(
            conn, lines, limit=f.page_size, offset=(f.page - 1) * f.page_size
        )
        items = _load_rows(conn, ids, lines)
        line_count, total_cents = queries.summarize_matching_lines(conn, lines)
    return TransactionPage(
        items=items,
        page=f.page,
        page_size=f.page_size,
        total_transactions=total,
        matching_line_count=line_count,
        matching_total_cents=total_cents,
    )


def load_row(conn: sqlite3.Connection, transaction_id: int) -> TransactionRow | None:
    """One transaction as the list shows it with no filter (every line matches)."""
    rows = load_rows(conn, [transaction_id])
    return rows[0] if rows else None


def load_rows(conn: sqlite3.Connection, transaction_ids: Sequence[int]) -> list[TransactionRow]:
    """Several transactions as ``load_row`` gives them, newest first."""
    return _load_rows(conn, transaction_ids, LineFilter(include_transfers=True))


def _load_rows(
    conn: sqlite3.Connection, ids: Sequence[int], lines: LineFilter
) -> list[TransactionRow]:
    transaction_tags, split_tags = queries.load_tags(conn, ids)
    tags_of_transaction: defaultdict[int, list[TagRef]] = defaultdict(list)
    for row in transaction_tags:
        tags_of_transaction[row["owner_id"]].append(TagRef(id=row["id"], name=row["name"]))
    tags_of_split: defaultdict[int, list[TagRef]] = defaultdict(list)
    for row in split_tags:
        tags_of_split[row["owner_id"]].append(TagRef(id=row["id"], name=row["name"]))

    splits: defaultdict[int, list[SplitRow]] = defaultdict(list)
    for row in queries.load_splits(conn, ids, lines):
        splits[row["spend_transaction_id"]].append(
            SplitRow.model_validate({**row, "tags": tags_of_split[row["id"]]})
        )
    return [
        TransactionRow.model_validate(
            {
                **row,
                "matches": True,
                "tags": tags_of_transaction[row["id"]],
                "splits": splits[row["id"]],
            }
        )
        for row in map(dict, queries.load_transactions(conn, ids))
    ]


def iter_csv_lines(conn: sqlite3.Connection, f: LineFilterParams) -> Iterator[sqlite3.Row]:
    """Every matching line, unpaged, in list order (BR-5)."""
    return queries.iter_matching_lines(conn, f.to_line_filter())
