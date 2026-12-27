"""Payee filter choices and bulk categorize by payee (2026-12-26-bulk-categorize-by-payee)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query
from fastapi.exceptions import RequestValidationError

from spend_manager.api.deps import ReadConnection, WriteConnection
from spend_manager.api.models import (
    BulkSave,
    BulkSaveResult,
    LineFilterParams,
    PayeeBulkCategorize,
    PayeeBulkCategorizeResult,
    PayeeBulkInfo,
    PayeeChoice,
)
from spend_manager.services import edits, payee_bulk

router = APIRouter(prefix="/api", tags=["payee-bulk"])

_NOT_FOUND = {404: {"description": "Unknown payee or transaction."}}
_ERRORS = {
    400: {"description": "A business rule is broken; nothing was saved."},
    **_NOT_FOUND,
    409: {"description": "The transactions changed since they were read; nothing was saved."},
}


@router.get("/payees", response_model=list[PayeeChoice])
def get_payees(conn: ReadConnection) -> list[PayeeChoice]:
    """The payees found in transactions, grouped by normalized key, by name."""
    return payee_bulk.list_payees(conn)


@router.get("/payee-bulk", response_model=PayeeBulkInfo, responses=_NOT_FOUND)
def get_payee_bulk(f: Annotated[LineFilterParams, Query()], conn: ReadConnection) -> PayeeBulkInfo:
    """Which bulk update the payee gets, and the transactions it covers.

    The filter must name exactly one ``payee_key``.
    """
    if len(f.payee_key) != 1:
        raise RequestValidationError(
            [
                {
                    "type": "value_error",
                    "loc": ("query", "payee_key"),
                    "msg": "exactly one payee_key is required",
                    "input": f.payee_key,
                }
            ]
        )
    return payee_bulk.bulk_info(conn, f)


@router.post("/payee-bulk/categorize", response_model=PayeeBulkCategorizeResult, responses=_ERRORS)
def categorize_payee(req: PayeeBulkCategorize, conn: WriteConnection) -> PayeeBulkCategorizeResult:
    """Set one category on every covered transaction, on all pages, in one change."""
    return payee_bulk.categorize(conn, req)


@router.post("/payee-bulk/save-transactions", response_model=BulkSaveResult, responses=_ERRORS)
def save_transactions(req: BulkSave, conn: WriteConnection) -> BulkSaveResult:
    """Categorize or split several uncategorized transactions in one change."""
    return edits.save_uncategorized(conn, req)
