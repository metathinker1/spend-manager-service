"""Payee default categories (2026-12-24-payee-default-categories unit 1 FD §3.3).

The fixed paths (``/key``, ``/initialize/...``) are declared before
``/{payee_default_id}`` so they are never read as an id.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Response

from spend_manager.api.deps import ReadConnection, WriteConnection
from spend_manager.api.models import (
    MAX_PAYEE_LENGTH,
    InitializeApply,
    InitializePreview,
    InitializeResult,
    PayeeDefault,
    PayeeDefaultCreate,
    PayeeDefaultUpdate,
    PayeeKey,
)
from spend_manager.services import payee_defaults as service

router = APIRouter(prefix="/api/payee-defaults", tags=["payee-defaults"])

_ERRORS = {
    400: {"description": "A business rule is broken; nothing was saved."},
    404: {"description": "Unknown payee default."},
}


@router.get("", response_model=list[PayeeDefault])
def list_payee_defaults(conn: ReadConnection) -> list[PayeeDefault]:
    """Every stored payee with its default categories, by display name."""
    return service.list_defaults(conn)


@router.get("/key", response_model=PayeeKey)
def get_payee_key(
    conn: ReadConnection,
    payee: Annotated[str, Query(min_length=1, max_length=MAX_PAYEE_LENGTH)],
) -> PayeeKey:
    """The normalized key of ``payee`` and the entry already stored under it, if any."""
    return service.key_info(conn, payee)


@router.get("/initialize/preview", response_model=InitializePreview)
def preview_initialization(conn: ReadConnection) -> InitializePreview:
    """Defaults proposed from the transactions and splits; nothing is changed."""
    return service.preview(conn)


@router.post("/initialize/apply", response_model=InitializeResult)
def apply_initialization(req: InitializeApply, conn: WriteConnection) -> InitializeResult:
    """Apply the proposals of the selected payee keys (recomputed on the server)."""
    return service.apply(conn, req)


@router.post("", response_model=PayeeDefault, status_code=201, responses=_ERRORS)
def create_payee_default(req: PayeeDefaultCreate, conn: WriteConnection) -> PayeeDefault:
    """Add a payee by name; its key is computed from the name."""
    return service.create_default(conn, req)


@router.put("/{payee_default_id}", response_model=PayeeDefault, responses=_ERRORS)
def update_payee_default(
    payee_default_id: int, req: PayeeDefaultUpdate, conn: WriteConnection
) -> PayeeDefault:
    """Replace the payee's default categories (an empty list means no default)."""
    return service.update_default(conn, payee_default_id, req)


@router.delete("/{payee_default_id}", status_code=204, responses=_ERRORS)
def delete_payee_default(payee_default_id: int, conn: WriteConnection) -> Response:
    service.delete_default(conn, payee_default_id)
    return Response(status_code=204)
