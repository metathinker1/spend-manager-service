"""Shared dependencies of the read API (Functional Design §2.6 BR-6) and write API.

Write API: 2026-11-03-transactions-inline-edit unit 1 FD §2.9.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends

from spend_manager.config import Settings, get_settings
from spend_manager.db.schema import open_db, open_read_db, require_current_schema
from spend_manager.exceptions import DatabaseMissingError


def open_checked_read_db(settings: Settings) -> sqlite3.Connection:
    """A read-only connection to a database whose schema matches the code.

    Never creates the file and never migrates, in either environment; problems
    raise ``DatabaseSetupError`` (500, logged) and ``/health/db`` explains them.
    """
    conn = open_read_db(settings.db_path)
    try:
        require_current_schema(conn, settings.environment.value)
    except BaseException:
        conn.close()
        raise
    return conn


def read_connection(
    settings: Annotated[Settings, Depends(get_settings)],
) -> Iterator[sqlite3.Connection]:
    """One read-only connection per request, closed afterwards."""
    conn = open_checked_read_db(settings)
    try:
        yield conn
    finally:
        conn.close()


ReadConnection = Annotated[sqlite3.Connection, Depends(read_connection)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


def open_checked_write_db(settings: Settings) -> sqlite3.Connection:
    """A writable connection to an existing database whose schema matches the code.

    Never creates the file and never migrates, in either environment (write
    requests run no DDL); development databases are migrated with
    ``spend-manager-db migrate`` or by the next import.
    """
    if not settings.db_path.is_file():
        raise DatabaseMissingError(f"database file not found: {settings.db_path.name}")
    conn = open_db(settings.db_path)
    try:
        require_current_schema(conn, settings.environment.value)
    except BaseException:
        conn.close()
        raise
    conn.row_factory = sqlite3.Row
    return conn


def write_connection(
    settings: Annotated[Settings, Depends(get_settings)],
) -> Iterator[sqlite3.Connection]:
    """One writable connection per request, closed afterwards."""
    conn = open_checked_write_db(settings)
    try:
        yield conn
    finally:
        conn.close()


WriteConnection = Annotated[sqlite3.Connection, Depends(write_connection)]
