"""Bulk categorize by payee (2026-12-26-bulk-categorize-by-payee unit 1 FD §3, §4).

A payee is one normalized key (``payee_keys.payee_key``). Its *covered*
transactions are the uncategorized, non-split ones matching the whole filter,
on every page. Payees that are often split get the split workflow, all others
get one category for all covered transactions.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from spend_manager.api.models import (
    BulkLine,
    CoveredTransaction,
    LineFilterParams,
    PayeeBulkCategorize,
    PayeeBulkCategorizeResult,
    PayeeBulkInfo,
    PayeeChoice,
)
from spend_manager.db import payee_defaults as defaults_db
from spend_manager.db import queries
from spend_manager.db import writes as w
from spend_manager.exceptions import EditValidationError, NotFoundError, VersionConflictError
from spend_manager.services.edits import categorize_lines
from spend_manager.services.payee_defaults import most_used_name, set_single_default
from spend_manager.services.payee_keys import payee_key

logger = logging.getLogger(__name__)

SPLIT_SHARE_PERCENT = 10  # PT-1: from this share of split transactions on


@dataclass
class _Payee:
    """All transactions of one payee key, whatever the filter (PT-2)."""

    transaction_count: int = 0
    split_count: int = 0
    names: dict[str, tuple[int, str]] = field(default_factory=dict)

    @property
    def is_split(self) -> bool:
        return self.split_count * 100 >= self.transaction_count * SPLIT_SHARE_PERCENT


def _payees(conn: sqlite3.Connection) -> dict[str, _Payee]:
    payees: defaultdict[str, _Payee] = defaultdict(_Payee)
    for row in queries.payee_usage(conn):
        key = payee_key(row["payee"])
        if not key:
            continue
        payee = payees[key]
        payee.transaction_count += row["transaction_count"]
        payee.split_count += row["split_count"]
        payee.names[row["payee"]] = (row["transaction_count"], row["latest"])
    return dict(payees)


def _payee(conn: sqlite3.Connection, key: str) -> _Payee:
    payee = _payees(conn).get(key)
    if payee is None:
        raise NotFoundError(f"No transactions of payee '{key}'")
    return payee


def list_payees(conn: sqlite3.Connection) -> list[PayeeChoice]:
    """Every payee found in transactions, by display name (PL-1, PL-2)."""
    with queries.read_snapshot(conn):
        payees = _payees(conn)
        stored = {e.payee_key: e.display_name for e in defaults_db.list_entries(conn)}
    choices = [
        PayeeChoice(
            payee_key=key,
            display_name=stored.get(key) or most_used_name(payee.names),
            transaction_count=payee.transaction_count,
        )
        for key, payee in payees.items()
    ]
    return sorted(choices, key=lambda c: (c.display_name.casefold(), c.payee_key))


def bulk_info(conn: sqlite3.Connection, f: LineFilterParams) -> PayeeBulkInfo:
    """What the bulk update panel shows for the one payee of ``f``."""
    (key,) = f.payee_key
    with queries.read_snapshot(conn):
        payee = _payee(conn, key)
        entry = defaults_db.get_entry_by_key(conn, key)
        covered = queries.covered_transactions(conn, f.to_line_filter())
    return PayeeBulkInfo(
        payee_key=key,
        display_name=entry.display_name if entry else most_used_name(payee.names),
        kind="split" if payee.is_split else "single_category",
        transaction_count=payee.transaction_count,
        split_transaction_count=payee.split_count,
        default_category_ids=list(entry.category_ids) if entry else [],
        covered=[
            CoveredTransaction(transaction_id=row["id"], position=row["position"])
            for row in covered
        ],
        covered_token=_token(covered),
    )


def _token(covered: Iterable[sqlite3.Row]) -> str:
    """CV-3: changes when a covered transaction is added, removed or edited."""
    pairs = sorted((row["id"], row["version"]) for row in covered)
    return hashlib.sha256(json.dumps(pairs).encode()).hexdigest()


def categorize(conn: sqlite3.Connection, req: PayeeBulkCategorize) -> PayeeBulkCategorizeResult:
    """One category for every covered transaction, in one change set (BC-1..BC-3).

    The category can also become the payee's only default, in the same
    transaction (SD-1). Undo restores the transactions, not the default.
    """
    (key,) = req.filter.payee_key
    with w.write_transaction(conn):
        payee = _payee(conn, key)
        if payee.is_split:
            raise EditValidationError(
                f"At least {SPLIT_SHARE_PERCENT}% of this payee's transactions are split; "
                "categorize them with splits"
            )
        covered = queries.covered_transactions(conn, req.filter.to_line_filter())
        if _token(covered) != req.covered_token:
            raise VersionConflictError(
                f"The matching transactions changed; there are now {len(covered)}. "
                "Check the count and try again."
            )
        if not covered:
            raise EditValidationError("No uncategorized transactions match")
        change_set_id, updated, _ = categorize_lines(
            conn,
            req.category_id,
            [BulkLine(transaction_id=r["id"], expected_version=r["version"]) for r in covered],
        )
        assert change_set_id is not None  # every covered transaction had no category
        if req.save_as_default:
            set_single_default(conn, key, most_used_name(payee.names), req.category_id)
    logger.info(
        "Change set %s (bulk_categorize): %d transactions of payee '%s'%s",
        change_set_id,
        updated,
        key,
        ", default saved" if req.save_as_default else "",
    )
    return PayeeBulkCategorizeResult(
        change_set_id=change_set_id,
        updated_transactions=updated,
        default_saved=req.save_as_default,
    )
