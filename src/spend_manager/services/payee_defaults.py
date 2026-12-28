"""Payee default categories (2026-12-24-payee-default-categories unit 1 FD §2, §3).

Defaults are stored per normalized payee key (``payee_keys.payee_key``).
Initialization proposes defaults from the lines in the database (IN-1..IN-8)
and applies only the keys the user selected (AP-1..AP-3). Manual edits follow
ED-1..ED-4. There is no change-set history for these changes (Q13).
"""

from __future__ import annotations

import logging
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field

from spend_manager.api.models import (
    InitializeApply,
    InitializePreview,
    InitializeResult,
    PayeeDefault,
    PayeeDefaultCreate,
    PayeeDefaultProposal,
    PayeeDefaultUpdate,
    PayeeKey,
)
from spend_manager.db import payee_defaults as db
from spend_manager.db import writes as w
from spend_manager.db.schema import utc_now_iso
from spend_manager.exceptions import EditValidationError, NotFoundError
from spend_manager.services.payee_keys import payee_key

logger = logging.getLogger(__name__)

MIN_CATEGORIZED_LINES = 3  # IN-3 (Q6 = C)

# Recency of a line: (date, spend_transaction_id, transaction_split_id or 0).
_Recency = tuple[str, int, int]


@dataclass(frozen=True)
class Proposal:
    payee_key: str
    display_name: str
    category_ids: tuple[int, ...]  # ascending
    categorized_line_count: int
    has_splits: bool


@dataclass
class _Group:
    has_splits: bool = False
    category_counts: Counter = field(default_factory=Counter)
    category_latest: dict[int, _Recency] = field(default_factory=dict)
    # Raw payee -> set of transaction ids, and the latest transaction per payee.
    payee_txns: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    payee_latest: dict[str, tuple[str, int]] = field(default_factory=dict)


def compute_proposals(rows: list[tuple]) -> dict[str, Proposal]:
    """Proposed defaults per payee key (IN-1..IN-6).

    ``rows`` are ``db.initialization_rows`` tuples: (payee, category_id,
    is_hidden, date, spend_transaction_id, transaction_split_id).
    """
    groups: dict[str, _Group] = defaultdict(_Group)
    for payee, category_id, is_hidden, date, txn_id, split_id in rows:
        key = payee_key(payee)
        if not key:  # PK-2
            continue
        group = groups[key]
        if split_id is not None:
            group.has_splits = True
        group.payee_txns[payee].add(txn_id)
        latest = group.payee_latest.get(payee)
        if latest is None or (date, txn_id) > latest:
            group.payee_latest[payee] = (date, txn_id)
        if category_id is None or is_hidden:  # IN-1: not a categorized line
            continue
        group.category_counts[category_id] += 1
        recency = (date, txn_id, split_id or 0)
        if recency > group.category_latest.get(category_id, ("", 0, 0)):
            group.category_latest[category_id] = recency

    proposals: dict[str, Proposal] = {}
    for key, group in groups.items():
        line_count = sum(group.category_counts.values())
        if line_count < MIN_CATEGORIZED_LINES:  # IN-3
            continue
        if group.has_splits:  # IN-4: union
            category_ids = tuple(sorted(group.category_counts))
        else:  # IN-5: most common, tie -> most recent
            best = max(
                group.category_counts,
                key=lambda c: (group.category_counts[c], group.category_latest[c]),
            )
            category_ids = (best,)
        proposals[key] = Proposal(
            payee_key=key,
            display_name=_display_name(group),
            category_ids=category_ids,
            categorized_line_count=line_count,
            has_splits=group.has_splits,
        )
    return proposals


def _display_name(group: _Group) -> str:
    """The raw payee used by the most transactions; tie -> most recent (IN-6)."""
    return most_used_name(
        {p: (len(txns), group.payee_latest[p]) for p, txns in group.payee_txns.items()}
    )


def most_used_name(usage: Mapping[str, tuple]) -> str:
    """The raw payee with the greatest ``(transactions, latest)`` (IN-6)."""
    return max(usage, key=lambda payee: usage[payee])


# --- Read ------------------------------------------------------------------------


def list_defaults(conn: sqlite3.Connection) -> list[PayeeDefault]:
    return [_model(entry) for entry in db.list_entries(conn)]


def key_info(conn: sqlite3.Connection, payee: str) -> PayeeKey:
    key = payee_key(payee)
    entry = db.get_entry_by_key(conn, key) if key else None
    return PayeeKey(payee=payee, payee_key=key, existing_id=entry.id if entry else None)


def preview(conn: sqlite3.Connection) -> InitializePreview:
    """New and changed proposals; unchanged ones are only counted (IN-7, IN-8)."""
    proposals = compute_proposals(db.initialization_rows(conn))
    entries = {e.payee_key: e for e in db.list_entries(conn)}
    new: list[PayeeDefaultProposal] = []
    changed: list[PayeeDefaultProposal] = []
    unchanged = 0
    for key, proposal in proposals.items():
        entry = entries.get(key)
        if entry is not None and entry.category_ids == proposal.category_ids:
            unchanged += 1
            continue
        item = PayeeDefaultProposal(
            payee_key=key,
            display_name=proposal.display_name,
            status="new" if entry is None else "changed",
            entry_id=entry.id if entry else None,
            current_category_ids=list(entry.category_ids) if entry else [],
            proposed_category_ids=list(proposal.category_ids),
            categorized_line_count=proposal.categorized_line_count,
            has_splits=proposal.has_splits,
        )
        (new if entry is None else changed).append(item)

    def order(p: PayeeDefaultProposal) -> tuple[str, str]:
        return (p.display_name.casefold(), p.payee_key)

    new.sort(key=order)
    changed.sort(key=order)
    return InitializePreview(
        proposals=new + changed,
        new_count=len(new),
        changed_count=len(changed),
        unchanged_count=unchanged,
    )


# --- Write -----------------------------------------------------------------------


def apply(conn: sqlite3.Connection, req: InitializeApply) -> InitializeResult:
    """Apply the selected keys, recomputing the proposals first (AP-1..AP-3)."""
    selected = set(req.payee_keys)
    added = replaced = 0
    with w.write_transaction(conn):
        proposals = compute_proposals(db.initialization_rows(conn))
        now = utc_now_iso()
        for key in sorted(selected):
            proposal = proposals.get(key)
            if proposal is None:
                continue
            entry = db.get_entry_by_key(conn, key)
            if entry is None:
                entry_id = db.insert_entry(conn, key, proposal.display_name, now)
                db.set_categories(conn, entry_id, proposal.category_ids)
                added += 1
            elif entry.category_ids != proposal.category_ids:
                db.set_categories(conn, entry.id, proposal.category_ids)
                db.update_entry(conn, entry.id, now, display_name=proposal.display_name)
                replaced += 1
    skipped = len(req.payee_keys) - added - replaced
    logger.info(
        "Payee defaults: initialized +%d added, %d replaced, %d skipped", added, replaced, skipped
    )
    return InitializeResult(added=added, replaced=replaced, skipped=skipped)


def create_default(conn: sqlite3.Connection, req: PayeeDefaultCreate) -> PayeeDefault:
    key = payee_key(req.display_name)
    if not key:
        raise EditValidationError(f"'{req.display_name}' has no letters to match on")
    with w.write_transaction(conn):
        existing = db.get_entry_by_key(conn, key)
        if existing is not None:
            raise EditValidationError(
                f"Payee '{existing.display_name}' already has defaults (key '{key}')"
            )
        _check_categories(conn, req.category_ids, keep=())
        entry_id = db.insert_entry(conn, key, req.display_name, utc_now_iso())
        db.set_categories(conn, entry_id, req.category_ids)
    logger.info("Payee defaults: created %s (%s)", entry_id, key)
    return _model(_get(conn, entry_id))


def update_default(
    conn: sqlite3.Connection, entry_id: int, req: PayeeDefaultUpdate
) -> PayeeDefault:
    with w.write_transaction(conn):
        entry = _get(conn, entry_id)
        _check_categories(conn, req.category_ids, keep=entry.category_ids)
        db.set_categories(conn, entry_id, req.category_ids)
        db.update_entry(conn, entry_id, utc_now_iso())
    logger.info("Payee defaults: updated %s", entry_id)
    return _model(_get(conn, entry_id))


def delete_default(conn: sqlite3.Connection, entry_id: int) -> None:
    with w.write_transaction(conn):
        _get(conn, entry_id)
        db.delete_entry(conn, entry_id)
    logger.info("Payee defaults: deleted %s", entry_id)


def set_single_default(
    conn: sqlite3.Connection, key: str, display_name: str, category_id: int
) -> None:
    """Make ``category_id`` the payee's only default, creating the entry if needed.

    Runs inside the caller's transaction (2026-12-26-bulk-categorize-by-payee
    unit 1 FD §3, SD-1 and SD-2).
    """
    entry = db.get_entry_by_key(conn, key)
    _check_categories(conn, [category_id], keep=entry.category_ids if entry else ())
    if entry is not None and entry.category_ids == (category_id,):
        return
    now = utc_now_iso()
    if entry is None:
        entry_id = db.insert_entry(conn, key, display_name, now)
    else:
        entry_id = entry.id
        db.update_entry(conn, entry_id, now)
    db.set_categories(conn, entry_id, [category_id])


def _check_categories(
    conn: sqlite3.Connection, category_ids: list[int], keep: tuple[int, ...]
) -> None:
    """ED-2: every id exists; hidden ones only when the entry already has them."""
    wanted = set(category_ids)
    flags = db.category_flags(conn, wanted)
    unknown = sorted(wanted - flags.keys())
    if unknown:
        raise EditValidationError(f"Unknown category id(s): {', '.join(map(str, unknown))}")
    hidden = sorted(
        name for cid, (name, is_hidden) in flags.items() if is_hidden and cid not in keep
    )
    if hidden:
        raise EditValidationError(f"Hidden categories cannot be defaults: {', '.join(hidden)}")


def _get(conn: sqlite3.Connection, entry_id: int) -> db.Entry:
    entry = db.get_entry(conn, entry_id)
    if entry is None:
        raise NotFoundError(f"Payee default {entry_id} not found")
    return entry


def _model(entry: db.Entry) -> PayeeDefault:
    return PayeeDefault(
        id=entry.id,
        payee_key=entry.payee_key,
        display_name=entry.display_name,
        category_ids=list(entry.category_ids),
        updated_at=entry.updated_at,
    )
