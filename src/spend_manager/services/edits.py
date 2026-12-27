"""Edits of transactions and splits (2026-11-03-transactions-inline-edit unit 1 FD §2.1–2.4).

Every write runs in one ``BEGIN IMMEDIATE`` transaction and is recorded as a
``change_set`` with one ``edit_history`` row per change. Undo replays that
history in reverse. A transaction's ``version`` is bumped by every change to
it, its splits or its tags; clients send it back as ``expected_version`` and a
mismatch is refused (409).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from spend_manager.api.models import (
    BulkCategorize,
    BulkLine,
    BulkResult,
    BulkSave,
    BulkSaveResult,
    HistoryEntry,
    SaveResult,
    SplitEdit,
    TransactionEdit,
    UndoResult,
)
from spend_manager.db import writes as w
from spend_manager.db.schema import utc_now_iso
from spend_manager.exceptions import EditValidationError, NotFoundError, VersionConflictError
from spend_manager.services.transactions_query import load_row, load_rows

logger = logging.getLogger(__name__)

CONFLICT_MESSAGE = (
    "This transaction was changed elsewhere (version {version}). Reload to see the latest values."
)
UNDOABLE_KINDS = ("row_edit", "bulk_categorize")


# --- Row save ------------------------------------------------------------------------


@dataclass
class _SplitPlan:
    sequence: int
    edit: SplitEdit
    current: sqlite3.Row | None = None
    changes: dict = field(default_factory=dict)


def save_transaction(
    conn: sqlite3.Connection, transaction_id: int, edit: TransactionEdit
) -> SaveResult:
    """Save the full editable state of one transaction row (FD §2.1).

    Raises:
        NotFoundError: no such transaction (404).
        VersionConflictError: ``expected_version`` is out of date (409).
        EditValidationError: a business rule is broken (400). Nothing is written.
    """
    with w.write_transaction(conn):
        change_set_id = _save(conn, transaction_id, edit)
    if change_set_id is not None:
        logger.info("Change set %s (row_edit): transaction %s", change_set_id, transaction_id)
    row = load_row(conn, transaction_id)
    assert row is not None  # it was there inside the transaction and is never deleted
    return SaveResult(change_set_id=change_set_id, transaction=row)


def _save(
    conn: sqlite3.Connection,
    transaction_id: int,
    edit: TransactionEdit,
    change_set_id: int | None = None,
) -> int | None:
    """Write one row edit; into ``change_set_id`` when given, else into a new change set."""
    txn = w.get_transaction(conn, transaction_id)
    if txn is None:
        raise NotFoundError(f"Transaction {transaction_id} not found")
    if txn["version"] != edit.expected_version:
        raise VersionConflictError(
            CONFLICT_MESSAGE.format(version=txn["version"]), [transaction_id]
        )
    current_splits = w.get_splits(conn, transaction_id)
    by_id = {split["id"]: split for split in current_splits}
    _validate_row(conn, txn, by_id, edit)

    # What should change (FD §2.1 step 2).
    fields: dict = {}
    if edit.payee != txn["payee"]:
        fields["payee"] = edit.payee
    if edit.memo != txn["memo"]:
        fields["memo"] = edit.memo
    if edit.is_split and not txn["is_split"]:
        fields["is_split"] = 1
        if txn["category_id"] is not None:
            fields["category_id"] = None
    elif not edit.is_split and edit.category_id != txn["category_id"]:
        fields["category_id"] = edit.category_id

    kept_ids = {s.id for s in edit.splits if s.id is not None}
    deleted = [split for split in current_splits if split["id"] not in kept_ids]
    plans: list[_SplitPlan] = []
    for sequence, split_edit in enumerate(edit.splits, start=1):
        plan = _SplitPlan(sequence, split_edit)
        if split_edit.id is not None:
            plan.current = by_id[split_edit.id]
            wanted = {
                "category_id": split_edit.category_id,
                "memo": split_edit.memo,
                "amount_cents": split_edit.amount_cents,
                "sequence": sequence,
            }
            plan.changes = {k: v for k, v in wanted.items() if plan.current[k] != v}
        plans.append(plan)

    tag_lookup = w.tags_by_lower_name(conn)
    all_names = [*edit.new_tag_names, *(n for s in edit.splits for n in s.new_tag_names)]
    pending_names = _unknown_names(all_names, tag_lookup)

    current_txn_tags = w.tag_link_ids(conn, "transaction_tag", transaction_id)
    wanted_txn_tags = set(edit.tag_ids) | _resolve(edit.new_tag_names, tag_lookup)
    current_split_tags = {
        plan.current["id"]: w.tag_link_ids(conn, "split_tag", plan.current["id"])
        for plan in plans
        if plan.current is not None
    }

    def split_tags_changed(plan: _SplitPlan) -> bool:
        wanted = set(plan.edit.tag_ids) | _resolve(plan.edit.new_tag_names, tag_lookup)
        if plan.current is None:
            return bool(wanted)
        return wanted != current_split_tags[plan.current["id"]]

    has_changes = (
        fields
        or deleted
        or pending_names
        or wanted_txn_tags != current_txn_tags
        or any(plan.current is None or plan.changes or split_tags_changed(plan) for plan in plans)
    )
    if not has_changes:
        return None

    if change_set_id is None:
        change_set_id = w.new_change_set(conn, "row_edit")
    now = utc_now_iso()

    def log(**kwargs) -> None:
        w.record(conn, change_set_id, transaction_id=transaction_id, **kwargs)

    for name in pending_names:
        tag_id = w.insert_tag(conn, name)
        tag_lookup[name.lower()] = tag_id
        w.record(
            conn,
            change_set_id,
            transaction_id=None,
            entity="tag",
            entity_id=tag_id,
            action="insert",
            new={"id": tag_id, "name": name},
        )

    # Transaction fields: one statement, so is_split=1 and category_id=NULL go together.
    w.update_transaction(conn, transaction_id, fields)
    for column, value in fields.items():
        log(
            entity="transaction",
            entity_id=transaction_id,
            action="update",
            field=column,
            old=txn[column],
            new=value,
        )

    for split in deleted:
        snapshot = w.split_snapshot(conn, split)
        w.delete_split(conn, split["id"])
        if split["moneywell_uid"] is not None:
            w.ignore_moneywell_uid(conn, "transaction_split", split["moneywell_uid"])
        log(entity="split", entity_id=split["id"], action="delete", old=snapshot)

    for plan in plans:
        if plan.current is not None:
            split_id = plan.current["id"]
            w.update_split(conn, split_id, plan.changes, now)
            for column, value in plan.changes.items():
                log(
                    entity="split",
                    entity_id=split_id,
                    action="update",
                    field=column,
                    old=plan.current[column],
                    new=value,
                )
            current_tags = current_split_tags[split_id]
        else:
            values = {
                "spend_transaction_id": transaction_id,
                "category_id": plan.edit.category_id,
                "amount_cents": plan.edit.amount_cents,
                "memo": plan.edit.memo,
                "sequence": plan.sequence,
                "updated_at": now,
            }
            split_id = w.insert_split(conn, values)
            log(
                entity="split",
                entity_id=split_id,
                action="insert",
                new={"id": split_id, "moneywell_uid": None, **values, "tag_ids": []},
            )
            current_tags = set()
        wanted_tags = set(plan.edit.tag_ids) | _resolve(plan.edit.new_tag_names, tag_lookup)
        if _apply_tag_links(conn, "split_tag", split_id, current_tags, wanted_tags, log):
            if plan.current is not None and not plan.changes:
                w.touch_split(conn, split_id, now)

    wanted_txn_tags = set(edit.tag_ids) | _resolve(edit.new_tag_names, tag_lookup)
    _apply_tag_links(
        conn, "transaction_tag", transaction_id, current_txn_tags, wanted_txn_tags, log
    )

    old_version, new_version = w.bump_version(conn, transaction_id, now)
    log(
        entity="transaction",
        entity_id=transaction_id,
        action="update",
        field="version",
        old=old_version,
        new=new_version,
    )
    return change_set_id


def _validate_row(
    conn: sqlite3.Connection,
    txn: sqlite3.Row,
    current_splits: dict[int, sqlite3.Row],
    edit: TransactionEdit,
) -> None:
    """Rules R3–R9 of FD §2.1 (R10 is Pydantic's, R1–R2 are checked before)."""
    if not edit.is_split:
        if txn["is_split"]:
            raise EditValidationError(
                "Turning a split transaction back into an ordinary one isn't supported"
            )
        if edit.splits:
            raise EditValidationError("An ordinary transaction can't have splits")
    else:
        if edit.category_id is not None:
            raise EditValidationError(
                "A split transaction has no category of its own; set categories on its splits"
            )
        if not edit.splits:
            raise EditValidationError("A split transaction needs at least one split")

    seen: set[int] = set()
    for split_edit in edit.splits:
        if split_edit.id is None:
            continue
        if split_edit.id in seen:
            raise EditValidationError(f"Split {split_edit.id} is listed twice")
        if split_edit.id not in current_splits:
            raise EditValidationError(
                f"Split {split_edit.id} doesn't belong to transaction {txn['id']}"
            )
        seen.add(split_edit.id)

    # R7: a new split takes the sign of the transaction type; an existing split
    # keeps its own sign (MoneyWell allows e.g. a refund line inside a withdrawal).
    type_positive = txn["type"] == "deposit"
    for number, split_edit in enumerate(edit.splits, start=1):
        if split_edit.id is None:
            positive, reason = type_positive, f"for a {txn['type']}"
        else:
            positive = current_splits[split_edit.id]["amount_cents"] > 0
            reason = "like the saved split (a split's sign can't change)"
        if (split_edit.amount_cents > 0) != positive:
            sign = "positive" if positive else "negative"
            raise EditValidationError(f"Split {number}: amount must be {sign} {reason}")
    if edit.splits:
        total = sum(s.amount_cents for s in edit.splits)
        if total != txn["amount_cents"]:
            raise EditValidationError(
                f"Splits total {format_cents(total)} but the transaction is "
                f"{format_cents(txn['amount_cents'])} "
                f"(remaining {format_cents(txn['amount_cents'] - total)})"
            )

    category_ids = {edit.category_id, *(s.category_id for s in edit.splits)} - {None}
    _require_existing(conn, "category", category_ids, "category")
    tag_ids = {*edit.tag_ids, *(t for s in edit.splits for t in s.tag_ids)}
    _require_existing(conn, "tag", tag_ids, "tag")


def _require_existing(conn, table, ids, label: str) -> None:
    missing = sorted(set(ids) - w.existing_ids(conn, table, ids))
    if missing:
        raise EditValidationError(f"Unknown {label} {missing[0]}")


def _unknown_names(names: list[str], lookup: dict[str, int]) -> list[str]:
    """New tag names not matching an existing tag (case-insensitive), first spelling wins."""
    pending: dict[str, str] = {}
    for name in names:
        key = name.lower()
        if key not in lookup:
            pending.setdefault(key, name)
    return list(pending.values())


def _resolve(names: list[str], lookup: dict[str, int]) -> set[int]:
    """Ids of tag names that already exist (pending ones resolve after creation)."""
    return {lookup[name.lower()] for name in names if name.lower() in lookup}


def _apply_tag_links(conn, entity, owner_id: int, current: set[int], wanted: set[int], log):
    added, removed = sorted(wanted - current), sorted(current - wanted)
    w.add_tag_links(conn, entity, owner_id, added)
    w.remove_tag_links(conn, entity, owner_id, removed)
    for tag_id in added:
        log(entity=entity, entity_id=owner_id, action="insert", new=tag_id)
    for tag_id in removed:
        log(entity=entity, entity_id=owner_id, action="delete", old=tag_id)
    return bool(added or removed)


def format_cents(cents: int) -> str:
    """``-250`` → ``-$2.50`` without floating point."""
    sign = "-" if cents < 0 else ""
    dollars, rest = divmod(abs(cents), 100)
    return f"{sign}${dollars:,}.{rest:02d}"


# --- Several rows --------------------------------------------------------------------


def save_uncategorized(conn: sqlite3.Connection, req: BulkSave) -> BulkSaveResult:
    """Categorize or split several uncategorized transactions in one change set.

    2026-12-26-bulk-categorize-by-payee unit 1 FD §3, BS-1..BS-5: all are
    saved or none are, and every row follows the rules of ``save_transaction``.
    """
    ids = [item.transaction_id for item in req.items]
    if len(set(ids)) != len(ids):
        raise EditValidationError("A transaction is listed twice")
    with w.write_transaction(conn):
        transactions = w.get_transactions(conn, ids)
        missing = sorted(set(ids) - set(transactions))
        if missing:
            raise NotFoundError(f"Transaction {missing[0]} not found")
        conflicts = sorted(
            item.transaction_id
            for item in req.items
            if (txn := transactions[item.transaction_id])["version"] != item.edit.expected_version
            or txn["is_split"]
            or txn["category_id"] is not None
        )
        if conflicts:
            raise VersionConflictError(
                f"{len(conflicts)} of the transactions were changed elsewhere. "
                "Reload to see the latest values.",
                conflicts,
            )
        change_set_id = w.new_change_set(conn, "row_edit")
        for item in req.items:
            if not item.edit.is_split and item.edit.category_id is None:
                raise EditValidationError(
                    f"Transaction {item.transaction_id}: choose a category or splits"
                )
            try:
                _save(conn, item.transaction_id, item.edit, change_set_id)
            except EditValidationError as exc:
                raise EditValidationError(f"Transaction {item.transaction_id}: {exc}") from exc
    logger.info("Change set %s (row_edit): transactions %s", change_set_id, sorted(ids))
    return BulkSaveResult(change_set_id=change_set_id, transactions=load_rows(conn, ids))


# --- Bulk categorize ------------------------------------------------------------------


def bulk_categorize(conn: sqlite3.Connection, req: BulkCategorize) -> BulkResult:
    """Set one category on many lines in one change set (FD §2.2)."""
    with w.write_transaction(conn):
        change_set_id, updated, transaction_ids = categorize_lines(conn, req.category_id, req.lines)
    if change_set_id is not None:
        logger.info(
            "Change set %s (bulk_categorize): %d lines, transactions %s",
            change_set_id,
            updated,
            transaction_ids,
        )
    return BulkResult(change_set_id=change_set_id, updated_lines=updated)


def categorize_lines(
    conn: sqlite3.Connection, category_id: int | None, requested: Iterable[BulkLine]
) -> tuple[int | None, int, list[int]]:
    """Set one category on any number of lines, inside the caller's transaction.

    Returns the change set (``None`` when nothing changed), the number of
    changed lines and the changed transactions.
    """
    # B5: duplicate lines are ignored (first occurrence kept, request order kept).
    unique: dict[tuple[int, int | None], BulkLine] = {}
    for line in requested:
        unique.setdefault((line.transaction_id, line.split_id), line)
    lines = list(unique.values())

    versions: dict[int, int] = {}
    for line in lines:
        known = versions.setdefault(line.transaction_id, line.expected_version)
        if known != line.expected_version:
            raise EditValidationError(
                f"Lines of transaction {line.transaction_id} send different versions"
            )
    transactions = w.get_transactions(conn, versions)
    missing = sorted(set(versions) - set(transactions))
    if missing:
        raise NotFoundError(f"Transaction {missing[0]} not found")
    conflicts = sorted(t for t, v in versions.items() if transactions[t]["version"] != v)
    if conflicts:
        raise VersionConflictError(
            f"{len(conflicts)} of the selected transactions were changed elsewhere. "
            "Reload to see the latest values.",
            conflicts,
        )
    if category_id is not None:
        _require_existing(conn, "category", {category_id}, "category")

    splits = w.get_splits_by_id(conn, [line.split_id for line in lines if line.split_id])
    changes: list[tuple[int, int | None, int | None]] = []  # (transaction, split, old category)
    for line in lines:
        txn = transactions[line.transaction_id]
        if line.split_id is None:
            if txn["is_split"]:
                raise EditValidationError(
                    f"Transaction {txn['id']} is split; categorize its split lines"
                )
            current = txn["category_id"]
        else:
            split = splits.get(line.split_id)
            if split is None:
                raise NotFoundError(f"Split {line.split_id} not found")
            if split["spend_transaction_id"] != txn["id"]:
                raise EditValidationError(
                    f"Split {line.split_id} doesn't belong to transaction {txn['id']}"
                )
            current = split["category_id"]
        if current != category_id:
            changes.append((line.transaction_id, line.split_id, current))

    if not changes:
        return None, 0, []
    change_set_id = w.new_change_set(conn, "bulk_categorize")
    now = utc_now_iso()
    for transaction_id, split_id, old in changes:
        if split_id is None:
            w.update_transaction(conn, transaction_id, {"category_id": category_id})
            entity, entity_id = "transaction", transaction_id
        else:
            w.update_split(conn, split_id, {"category_id": category_id}, now)
            entity, entity_id = "split", split_id
        w.record(
            conn,
            change_set_id,
            transaction_id=transaction_id,
            entity=entity,
            entity_id=entity_id,
            action="update",
            field="category_id",
            old=old,
            new=category_id,
        )
    changed = sorted({transaction_id for transaction_id, _, _ in changes})
    for transaction_id in changed:
        old_version, new_version = w.bump_version(conn, transaction_id, now)
        w.record(
            conn,
            change_set_id,
            transaction_id=transaction_id,
            entity="transaction",
            entity_id=transaction_id,
            action="update",
            field="version",
            old=old_version,
            new=new_version,
        )
    return change_set_id, len(changes), changed


# --- Undo -------------------------------------------------------------------------------


def undo_change_set(conn: sqlite3.Connection, change_set_id: int) -> UndoResult:
    """Reverse a row edit or bulk categorize (FD §2.3)."""
    with w.write_transaction(conn):
        result = _undo(conn, change_set_id)
    logger.info(
        "Change set %s (undo of %s): transactions %s",
        result.change_set_id,
        change_set_id,
        result.transaction_ids,
    )
    return result


def _undo(conn: sqlite3.Connection, change_set_id: int) -> UndoResult:
    change_set = w.get_change_set(conn, change_set_id)
    if change_set is None:
        raise NotFoundError(f"Change set {change_set_id} not found")
    if change_set["kind"] not in UNDOABLE_KINDS:
        raise EditValidationError("Only transaction edits can be undone")
    if change_set["undone_by_change_set_id"] is not None:
        raise VersionConflictError("This change was already undone")

    history = w.change_set_history(conn, change_set_id)
    versions = {
        row["spend_transaction_id"]: json.loads(row["new_value"])
        for row in history
        if row["entity"] == "transaction" and row["field"] == "version"
    }
    current = w.get_transactions(conn, versions)
    changed = sorted(
        t for t, v in versions.items() if t not in current or current[t]["version"] != v
    )
    if changed:
        raise VersionConflictError("Can't undo: the transaction was changed since", changed)
    _check_restorable(conn, history)

    undo_id = w.new_change_set(conn, "undo", undoes=change_set_id)
    now = utc_now_iso()
    split_ids: dict[int, int] = {}  # deleted split id -> id it was re-created with
    restore: defaultdict[int, dict] = defaultdict(dict)  # transaction -> field -> old value

    for row in reversed(history):
        transaction_id = row["spend_transaction_id"]
        entity, action = row["entity"], row["action"]
        old, new = json.loads(row["old_value"]), json.loads(row["new_value"])

        def log(transaction_id=transaction_id, **kwargs) -> None:
            w.record(conn, undo_id, transaction_id=transaction_id, **kwargs)

        if entity == "transaction":
            if row["field"] != "version":
                restore[transaction_id][row["field"]] = old  # reverse order: oldest wins
        elif entity == "split" and action == "update":
            split_id = split_ids.get(row["entity_id"], row["entity_id"])
            w.update_split(conn, split_id, {row["field"]: old}, now)
            log(
                entity="split",
                entity_id=split_id,
                action="update",
                field=row["field"],
                old=new,
                new=old,
            )
        elif entity == "split" and action == "insert":
            split_id = split_ids.get(row["entity_id"], row["entity_id"])
            snapshot = w.split_snapshot(conn, w.get_splits_by_id(conn, [split_id])[split_id])
            w.delete_split(conn, split_id)
            log(entity="split", entity_id=split_id, action="delete", old=snapshot)
        elif entity == "split" and action == "delete":
            values = {column: old[column] for column in w.SPLIT_SNAPSHOT_COLUMNS}
            if w.split_id_exists(conn, values["id"]):
                del values["id"]  # the id was reused meanwhile; take a new one
            values["updated_at"] = now
            new_id = w.insert_split(conn, values)
            split_ids[old["id"]] = new_id
            w.add_tag_links(conn, "split_tag", new_id, old["tag_ids"])
            if old["moneywell_uid"] is not None:
                w.unignore_moneywell_uid(conn, "transaction_split", old["moneywell_uid"])
            log(entity="split", entity_id=new_id, action="insert", new={**old, "id": new_id})
        elif entity in ("transaction_tag", "split_tag"):
            owner = (
                row["entity_id"]
                if entity == "transaction_tag"
                else split_ids.get(row["entity_id"], row["entity_id"])
            )
            if action == "insert":
                w.remove_tag_links(conn, entity, owner, [new])
                log(entity=entity, entity_id=owner, action="delete", old=new)
            else:
                w.add_tag_links(conn, entity, owner, [old])
                log(entity=entity, entity_id=owner, action="insert", new=old)
        # entity == "tag": tags created by the original save are kept (FD §2.3).

    # Transaction fields last, in one statement each (splits are gone before is_split=0).
    for transaction_id, fields in restore.items():
        before = w.get_transaction(conn, transaction_id)
        w.update_transaction(conn, transaction_id, fields)
        for column, value in fields.items():
            w.record(
                conn,
                undo_id,
                transaction_id=transaction_id,
                entity="transaction",
                entity_id=transaction_id,
                action="update",
                field=column,
                old=before[column],
                new=value,
            )
    for transaction_id in sorted(versions):
        old_version, new_version = w.bump_version(conn, transaction_id, now)
        w.record(
            conn,
            undo_id,
            transaction_id=transaction_id,
            entity="transaction",
            entity_id=transaction_id,
            action="update",
            field="version",
            old=old_version,
            new=new_version,
        )
    w.mark_undone(conn, change_set_id, undo_id)
    return UndoResult(change_set_id=undo_id, transaction_ids=sorted(versions))


def _check_restorable(conn: sqlite3.Connection, history: list[sqlite3.Row]) -> None:
    """U5: every category and tag that undo would put back must still exist."""
    category_ids: set[int] = set()
    tag_ids: set[int] = set()
    for row in history:
        old = json.loads(row["old_value"])
        if row["field"] == "category_id" and old is not None:
            category_ids.add(old)
        elif row["entity"] == "split" and row["action"] == "delete":
            if old["category_id"] is not None:
                category_ids.add(old["category_id"])
            tag_ids.update(old["tag_ids"])
        elif row["entity"] in ("transaction_tag", "split_tag") and row["action"] == "delete":
            tag_ids.add(old)
    missing_categories = sorted(category_ids - w.existing_ids(conn, "category", category_ids))
    if missing_categories:
        raise VersionConflictError(
            f"Can't undo: a category it would restore (id {missing_categories[0]}) was deleted"
        )
    missing_tags = sorted(tag_ids - w.existing_ids(conn, "tag", tag_ids))
    if missing_tags:
        raise VersionConflictError(
            f"Can't undo: a tag it would restore (id {missing_tags[0]}) was deleted"
        )


# --- History ----------------------------------------------------------------------------


def transaction_history(conn: sqlite3.Connection, transaction_id: int) -> list[HistoryEntry]:
    """Edit history of a transaction and its splits, newest first (FD §2.4)."""
    if w.get_transaction(conn, transaction_id) is None:
        raise NotFoundError(f"Transaction {transaction_id} not found")
    return [
        HistoryEntry.model_validate(
            {
                **dict(row),
                "old_value": json.loads(row["old_value"]),
                "new_value": json.loads(row["new_value"]),
            }
        )
        for row in w.history_for_transaction(conn, transaction_id)
    ]
