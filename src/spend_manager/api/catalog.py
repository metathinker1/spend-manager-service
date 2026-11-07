"""Category and tag management (2026-11-03-transactions-inline-edit unit 1 FD §2.5, §2.6)."""

from __future__ import annotations

from fastapi import APIRouter, Response

from spend_manager.api.deps import ReadConnection, WriteConnection
from spend_manager.api.models import (
    Category,
    CategoryCreate,
    CategoryUpdate,
    Tag,
    TagCreate,
    TagUpdate,
)
from spend_manager.services import catalog

router = APIRouter(prefix="/api", tags=["write"])

_ERRORS = {
    400: {"description": "A business rule is broken; nothing was saved."},
    404: {"description": "Unknown category or tag."},
}


@router.post("/categories", response_model=Category, status_code=201, responses=_ERRORS)
def create_category(req: CategoryCreate, conn: WriteConnection) -> Category:
    return catalog.create_category(conn, req)


@router.patch("/categories/{category_id}", response_model=Category, responses=_ERRORS)
def update_category(category_id: int, req: CategoryUpdate, conn: WriteConnection) -> Category:
    """Rename and/or hide or unhide a category."""
    return catalog.update_category(conn, category_id, req)


@router.delete("/categories/{category_id}", status_code=204, responses=_ERRORS)
def delete_category(category_id: int, conn: WriteConnection) -> Response:
    """Delete a category that no line uses."""
    catalog.delete_category(conn, category_id)
    return Response(status_code=204)


@router.get("/tags", response_model=list[Tag], tags=["read"])
def get_tags(conn: ReadConnection) -> list[Tag]:
    """All tags with the number of lines using each, by name."""
    return catalog.list_tags(conn)


@router.post("/tags", response_model=Tag, status_code=201, responses=_ERRORS)
def create_tag(req: TagCreate, conn: WriteConnection) -> Tag:
    return catalog.create_tag(conn, req)


@router.patch("/tags/{tag_id}", response_model=Tag, responses=_ERRORS)
def update_tag(tag_id: int, req: TagUpdate, conn: WriteConnection) -> Tag:
    return catalog.update_tag(conn, tag_id, req)


@router.delete("/tags/{tag_id}", status_code=204, responses=_ERRORS)
def delete_tag(tag_id: int, conn: WriteConnection) -> Response:
    """Delete a tag and remove it from every line."""
    catalog.delete_tag(conn, tag_id)
    return Response(status_code=204)
