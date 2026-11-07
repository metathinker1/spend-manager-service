"""Category and tag management (2026-11-03-transactions-inline-edit unit 1 FD §2.5, §2.6).

Each change is a ``category`` or ``tag`` change set with history; these are
not undoable. Deleting a category imported from MoneyWell records its uid as
ignored so the next import does not add it again. Tags are matched by name
on import and get no such protection (CR-1).
"""

from __future__ import annotations

import logging
import sqlite3

from spend_manager.api.models import (
    Category,
    CategoryCreate,
    CategoryUpdate,
    Tag,
    TagCreate,
    TagUpdate,
)
from spend_manager.db import queries
from spend_manager.db import writes as w
from spend_manager.exceptions import EditValidationError, NotFoundError

logger = logging.getLogger(__name__)


# --- Categories -------------------------------------------------------------------


def create_category(conn: sqlite3.Connection, req: CategoryCreate) -> Category:
    with w.write_transaction(conn):
        _require_free_category_name(conn, req.name, req.type)
        category_id = w.insert_category(conn, req.name, req.type)
        change_set_id = w.new_change_set(conn, "category")
        row = w.get_category(conn, category_id)
        w.record(
            conn,
            change_set_id,
            transaction_id=None,
            entity="category",
            entity_id=category_id,
            action="insert",
            new=dict(row),
        )
    logger.info("Change set %s (category): created %s", change_set_id, category_id)
    return _category(conn, category_id)


def update_category(conn: sqlite3.Connection, category_id: int, req: CategoryUpdate) -> Category:
    with w.write_transaction(conn):
        current = _get_category(conn, category_id)
        fields: dict = {}
        if req.name is not None and req.name != current["name"]:
            _require_free_category_name(conn, req.name, current["type"], exclude_id=category_id)
            fields["name"] = req.name
        if req.is_hidden is not None and int(req.is_hidden) != current["is_hidden"]:
            fields["is_hidden"] = int(req.is_hidden)
        if fields:
            w.update_category(conn, category_id, fields)
            change_set_id = w.new_change_set(conn, "category")
            for column, value in fields.items():
                w.record(
                    conn,
                    change_set_id,
                    transaction_id=None,
                    entity="category",
                    entity_id=category_id,
                    action="update",
                    field=column,
                    old=current[column],
                    new=value,
                )
            logger.info("Change set %s (category): updated %s", change_set_id, category_id)
    return _category(conn, category_id)


def delete_category(conn: sqlite3.Connection, category_id: int) -> None:
    with w.write_transaction(conn):
        current = _get_category(conn, category_id)
        count = w.category_line_count(conn, category_id)
        if count:
            raise EditValidationError(
                f"Category '{current['name']}' is used by {_lines(count)}; "
                "move them to another category first"
            )
        w.delete_category(conn, category_id)
        if current["moneywell_uid"] is not None:
            w.ignore_moneywell_uid(conn, "category", current["moneywell_uid"])
        change_set_id = w.new_change_set(conn, "category")
        w.record(
            conn,
            change_set_id,
            transaction_id=None,
            entity="category",
            entity_id=category_id,
            action="delete",
            old=dict(current),
        )
    logger.info("Change set %s (category): deleted %s", change_set_id, category_id)


def _get_category(conn: sqlite3.Connection, category_id: int) -> sqlite3.Row:
    row = w.get_category(conn, category_id)
    if row is None:
        raise NotFoundError(f"Category {category_id} not found")
    return row


def _require_free_category_name(
    conn: sqlite3.Connection, name: str, type_: str, exclude_id: int | None = None
) -> None:
    if w.category_name_taken(conn, name, type_, exclude_id):
        raise EditValidationError(f"An {type_} category named '{name}' already exists")


def _category(conn: sqlite3.Connection, category_id: int) -> Category:
    return Category.model_validate(dict(queries.get_category_row(conn, category_id)))


# --- Tags ----------------------------------------------------------------------------


def list_tags(conn: sqlite3.Connection) -> list[Tag]:
    return [Tag.model_validate(dict(row)) for row in queries.list_tags(conn)]


def create_tag(conn: sqlite3.Connection, req: TagCreate) -> Tag:
    with w.write_transaction(conn):
        _require_free_tag_name(conn, req.name)
        tag_id = w.insert_tag(conn, req.name)
        change_set_id = w.new_change_set(conn, "tag")
        w.record(
            conn,
            change_set_id,
            transaction_id=None,
            entity="tag",
            entity_id=tag_id,
            action="insert",
            new={"id": tag_id, "name": req.name},
        )
    logger.info("Change set %s (tag): created %s", change_set_id, tag_id)
    return _tag(conn, tag_id)


def update_tag(conn: sqlite3.Connection, tag_id: int, req: TagUpdate) -> Tag:
    with w.write_transaction(conn):
        current = _get_tag(conn, tag_id)
        if req.name != current["name"]:
            _require_free_tag_name(conn, req.name, exclude_id=tag_id)
            w.rename_tag(conn, tag_id, req.name)
            change_set_id = w.new_change_set(conn, "tag")
            w.record(
                conn,
                change_set_id,
                transaction_id=None,
                entity="tag",
                entity_id=tag_id,
                action="update",
                field="name",
                old=current["name"],
                new=req.name,
            )
            logger.info("Change set %s (tag): renamed %s", change_set_id, tag_id)
    return _tag(conn, tag_id)


def delete_tag(conn: sqlite3.Connection, tag_id: int) -> None:
    with w.write_transaction(conn):
        current = _get_tag(conn, tag_id)
        count = w.tag_line_count(conn, tag_id)
        w.delete_tag(conn, tag_id)  # links go with it (FK cascade)
        change_set_id = w.new_change_set(conn, "tag")
        w.record(
            conn,
            change_set_id,
            transaction_id=None,
            entity="tag",
            entity_id=tag_id,
            action="delete",
            old={"id": tag_id, "name": current["name"], "line_count": count},
        )
    logger.info("Change set %s (tag): deleted %s", change_set_id, tag_id)


def _get_tag(conn: sqlite3.Connection, tag_id: int) -> sqlite3.Row:
    row = w.get_tag(conn, tag_id)
    if row is None:
        raise NotFoundError(f"Tag {tag_id} not found")
    return row


def _require_free_tag_name(
    conn: sqlite3.Connection, name: str, exclude_id: int | None = None
) -> None:
    if w.tag_name_taken(conn, name, exclude_id):
        raise EditValidationError(f"A tag named '{name}' already exists")


def _tag(conn: sqlite3.Connection, tag_id: int) -> Tag:
    return Tag.model_validate(dict(queries.list_tags(conn, tag_id)[0]))


def _lines(count: int) -> str:
    return "1 line" if count == 1 else f"{count} lines"
