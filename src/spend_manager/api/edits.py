"""Transaction edits, bulk categorize, undo and history (2026-11-03-transactions-inline-edit).

Rules: unit 1 Functional Design §2.1–2.4. Errors: 400 rule, 404 unknown id,
409 version conflict, 422 malformed input — all ``{"detail": "..."}``.
"""

from __future__ import annotations

from fastapi import APIRouter

from spend_manager.api.deps import ReadConnection, WriteConnection
from spend_manager.api.models import (
    BulkCategorize,
    BulkResult,
    HistoryEntry,
    SaveResult,
    TransactionEdit,
    UndoResult,
)
from spend_manager.services import edits

router = APIRouter(prefix="/api", tags=["write"])

_ERRORS = {
    400: {"description": "A business rule is broken; nothing was saved."},
    404: {"description": "Unknown transaction, split or change set."},
    409: {"description": "Changed elsewhere since it was read (or already undone)."},
}


@router.put("/transactions/{transaction_id}", response_model=SaveResult, responses=_ERRORS)
def save_transaction(
    transaction_id: int, edit: TransactionEdit, conn: WriteConnection
) -> SaveResult:
    """Save a transaction row: fields, tags and its complete split list, atomically."""
    return edits.save_transaction(conn, transaction_id, edit)


@router.post("/lines/categorize", response_model=BulkResult, responses=_ERRORS)
def bulk_categorize(req: BulkCategorize, conn: WriteConnection) -> BulkResult:
    """Set one category on many lines (non-split transactions and splits) in one change."""
    return edits.bulk_categorize(conn, req)


@router.post("/change-sets/{change_set_id}/undo", response_model=UndoResult, responses=_ERRORS)
def undo_change_set(change_set_id: int, conn: WriteConnection) -> UndoResult:
    """Undo a row save or bulk categorize, if nothing changed since."""
    return edits.undo_change_set(conn, change_set_id)


@router.get(
    "/transactions/{transaction_id}/history",
    response_model=list[HistoryEntry],
    responses={404: _ERRORS[404]},
)
def transaction_history(transaction_id: int, conn: ReadConnection) -> list[HistoryEntry]:
    """Edit history of a transaction and its splits, newest first (at most 500 entries)."""
    return edits.transaction_history(conn, transaction_id)
