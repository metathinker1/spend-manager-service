"""Spend Manager SQLite schema, migrations, and connection setup.

See Functional Design §2.2 (schema v1), §2.3 (schema management), CR-1
(schema v2: ``category_line`` reporting view) and
2026-11-03-transactions-inline-edit unit 1 FD §1.1 (schema v3: edit versions,
change sets, edit history, ignored MoneyWell ids) and
2026-12-24-payee-default-categories unit 1 FD §1.1 (schema v4: payee default
categories).
Migrations are plain DDL scripts applied in order; the applied version is
recorded in ``schema_version`` so later features (e.g. bucket groups as
``category_group``) can be added as new migrations (NFR-9).
"""

from __future__ import annotations

import datetime
import sqlite3
from pathlib import Path

from spend_manager.exceptions import (
    DatabaseMissingError,
    DatabasePathError,
    SchemaOutdatedError,
    SchemaVersionError,
)
from spend_manager.services.payee_keys import payee_key

V1_DDL = """
CREATE TABLE import_metadata (
    id                   INTEGER PRIMARY KEY CHECK (id = 1),
    moneywell_budget_id  TEXT    NOT NULL,
    first_imported_at    TEXT    NOT NULL,
    last_imported_at     TEXT    NOT NULL
);

CREATE TABLE account (
    id             INTEGER PRIMARY KEY,
    moneywell_uid  TEXT    UNIQUE,
    name           TEXT    NOT NULL,
    type           TEXT    NOT NULL,
    currency_code  TEXT,
    is_hidden      INTEGER NOT NULL DEFAULT 0 CHECK (is_hidden IN (0, 1)),
    is_debt        INTEGER NOT NULL DEFAULT 0 CHECK (is_debt IN (0, 1)),
    sequence       INTEGER,
    memo           TEXT
);

CREATE TABLE category (
    id             INTEGER PRIMARY KEY,
    moneywell_uid  TEXT    UNIQUE,
    name           TEXT    NOT NULL,
    type           TEXT    NOT NULL CHECK (type IN ('income', 'expense')),
    is_hidden      INTEGER NOT NULL DEFAULT 0 CHECK (is_hidden IN (0, 1)),
    sequence       INTEGER,
    memo           TEXT,
    currency_code  TEXT
);

CREATE TABLE tag (
    id    INTEGER PRIMARY KEY,
    name  TEXT NOT NULL UNIQUE
);

CREATE TABLE spend_transaction (
    id             INTEGER PRIMARY KEY,
    moneywell_uid  TEXT    UNIQUE,
    account_id     INTEGER NOT NULL REFERENCES account (id),
    category_id    INTEGER REFERENCES category (id),
    date           TEXT    NOT NULL,
    type           TEXT    NOT NULL CHECK (type IN ('deposit', 'withdrawal', 'check')),
    amount_cents   INTEGER NOT NULL,
    payee          TEXT,
    memo           TEXT,
    is_split       INTEGER NOT NULL DEFAULT 0 CHECK (is_split IN (0, 1)),
    CHECK (is_split = 0 OR category_id IS NULL)
);
CREATE INDEX ix_spend_transaction_date     ON spend_transaction (date);
CREATE INDEX ix_spend_transaction_account  ON spend_transaction (account_id);
CREATE INDEX ix_spend_transaction_category ON spend_transaction (category_id);

CREATE TABLE transaction_split (
    id                    INTEGER PRIMARY KEY,
    moneywell_uid         TEXT    UNIQUE,
    spend_transaction_id  INTEGER NOT NULL REFERENCES spend_transaction (id) ON DELETE CASCADE,
    category_id           INTEGER REFERENCES category (id),
    amount_cents          INTEGER NOT NULL,
    memo                  TEXT,
    sequence              INTEGER
);
CREATE INDEX ix_transaction_split_txn      ON transaction_split (spend_transaction_id);
CREATE INDEX ix_transaction_split_category ON transaction_split (category_id);

CREATE TABLE transaction_tag (
    spend_transaction_id  INTEGER NOT NULL REFERENCES spend_transaction (id) ON DELETE CASCADE,
    tag_id                INTEGER NOT NULL REFERENCES tag (id) ON DELETE CASCADE,
    PRIMARY KEY (spend_transaction_id, tag_id)
);
CREATE INDEX ix_transaction_tag_tag ON transaction_tag (tag_id);

CREATE TABLE transaction_split_tag (
    transaction_split_id  INTEGER NOT NULL REFERENCES transaction_split (id) ON DELETE CASCADE,
    tag_id                INTEGER NOT NULL REFERENCES tag (id) ON DELETE CASCADE,
    PRIMARY KEY (transaction_split_id, tag_id)
);
CREATE INDEX ix_transaction_split_tag_tag ON transaction_split_tag (tag_id);
"""

# v2: read-only reporting view (Functional Design CR-1). One row per
# categorizable line: every non-split transaction plus every split row —
# never a split parent, so totals are neither undercounted nor
# double-counted. ``amount`` is dollars for display; for exact totals
# aggregate first, e.g. ``printf('%.2f', SUM(amount_cents) / 100.0)``.
V2_DDL = """
CREATE VIEW category_line AS
SELECT t.id                 AS spend_transaction_id,
       NULL                 AS transaction_split_id,
       t.date               AS date,
       t.account_id         AS account_id,
       t.category_id        AS category_id,
       t.payee              AS payee,
       t.memo               AS memo,
       t.amount_cents       AS amount_cents,
       t.amount_cents / 100.0 AS amount
FROM spend_transaction t
WHERE t.is_split = 0
UNION ALL
SELECT t.id,
       s.id,
       t.date,
       t.account_id,
       s.category_id,
       t.payee,
       s.memo,
       s.amount_cents,
       s.amount_cents / 100.0
FROM transaction_split s
JOIN spend_transaction t ON t.id = s.spend_transaction_id
"""

# v3: editing from spend-manager-ui (2026-11-03-transactions-inline-edit FD
# §1.1). ``version`` is the optimistic-concurrency token of a transaction (a
# change to any of its splits or tags bumps it). Every edit is a
# ``change_set`` with one ``edit_history`` row per change (JSON values), which
# is also what undo replays. ``ignored_moneywell_id`` holds MoneyWell ids of
# splits and categories deleted in Spend Manager; the importer skips them.
V3_DDL = """
ALTER TABLE spend_transaction ADD COLUMN version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE spend_transaction ADD COLUMN updated_at TEXT;
ALTER TABLE transaction_split ADD COLUMN updated_at TEXT;

CREATE TABLE change_set (
    id                       INTEGER PRIMARY KEY,
    kind                     TEXT NOT NULL CHECK (kind IN
                               ('row_edit', 'bulk_categorize', 'undo', 'category', 'tag')),
    created_at               TEXT NOT NULL,
    undoes_change_set_id     INTEGER REFERENCES change_set (id),
    undone_by_change_set_id  INTEGER REFERENCES change_set (id)
);

CREATE TABLE edit_history (
    id                    INTEGER PRIMARY KEY,
    change_set_id         INTEGER NOT NULL REFERENCES change_set (id),
    spend_transaction_id  INTEGER,
    entity                TEXT NOT NULL CHECK (entity IN
                            ('transaction', 'split', 'transaction_tag', 'split_tag',
                             'category', 'tag')),
    entity_id             INTEGER NOT NULL,
    action                TEXT NOT NULL CHECK (action IN ('update', 'insert', 'delete')),
    field                 TEXT,
    old_value             TEXT,
    new_value             TEXT
);
CREATE INDEX ix_edit_history_change_set  ON edit_history (change_set_id);
CREATE INDEX ix_edit_history_transaction ON edit_history (spend_transaction_id);

CREATE TABLE ignored_moneywell_id (
    entity         TEXT NOT NULL CHECK (entity IN ('transaction_split', 'category')),
    moneywell_uid  TEXT NOT NULL,
    ignored_at     TEXT NOT NULL,
    PRIMARY KEY (entity, moneywell_uid)
)
"""

# v4: payee default categories (2026-12-24-payee-default-categories unit 1
# FD §1.1). One entry per normalized payee key; an entry without categories
# means "no default". Deleting a category or an entry removes its links.
V4_DDL = """
CREATE TABLE payee_default (
    id            INTEGER PRIMARY KEY,
    payee_key     TEXT NOT NULL UNIQUE,
    display_name  TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE payee_default_category (
    payee_default_id  INTEGER NOT NULL REFERENCES payee_default (id) ON DELETE CASCADE,
    category_id       INTEGER NOT NULL REFERENCES category (id) ON DELETE CASCADE,
    PRIMARY KEY (payee_default_id, category_id)
);
CREATE INDEX ix_payee_default_category_category ON payee_default_category (category_id)
"""

MIGRATIONS: list[tuple[int, str]] = [(1, V1_DDL), (2, V2_DDL), (3, V3_DDL), (4, V4_DDL)]

_SCHEMA_VERSION_DDL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version     INTEGER PRIMARY KEY,
    applied_at  TEXT    NOT NULL
)
"""

BUSY_TIMEOUT_SECONDS = 5.0


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")


def open_db(path: Path) -> sqlite3.Connection:
    """Open (creating if needed) the Spend Manager database.

    The connection is in autocommit mode (``isolation_level=None``) so callers
    control transactions explicitly with ``BEGIN`` / ``COMMIT`` / ``ROLLBACK``.

    Raises:
        DatabasePathError: ``path`` is an existing directory, or its parent is
            not a directory (e.g. ``SPEND_MANAGER_DB_PATH`` set to a folder).
    """
    if path.is_dir():
        raise DatabasePathError(
            f"SPEND_MANAGER_DB_PATH must be a database file path, not a directory: {path} "
            f"(e.g. {path / 'spend_manager.db'})"
        )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except (FileExistsError, NotADirectoryError) as exc:
        raise DatabasePathError(
            f"SPEND_MANAGER_DB_PATH parent is not a directory: {path.parent}"
        ) from exc
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    _register_functions(conn)
    return conn


def open_read_db(path: Path) -> sqlite3.Connection:
    """Open the Spend Manager database read-only for the read API.

    Unlike ``open_db`` this never creates the file or its parent folder and
    never writes. Rows are ``sqlite3.Row`` (access by column name). The
    connection may be used from more than one thread, one at a time: FastAPI
    runs a dependency, the endpoint and a streamed response body on different
    threadpool threads.

    Raises:
        DatabaseMissingError: ``path`` is not an existing file.
    """
    if not path.is_file():
        raise DatabaseMissingError(f"database file not found: {path.name}")
    conn = sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro",
        uri=True,
        timeout=BUSY_TIMEOUT_SECONDS,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    _register_functions(conn)
    return conn


def _register_functions(conn: sqlite3.Connection) -> None:
    """Make ``payee_key(text)`` usable in queries (NULL gives NULL).

    It is only for queries: a view, index or trigger using it would break
    every other program that opens the database.
    """
    conn.create_function(
        "payee_key", 1, lambda text: None if text is None else payee_key(text), deterministic=True
    )


def required_version() -> int:
    """The schema version this code requires (the latest migration)."""
    return MIGRATIONS[-1][0]


def read_schema_version(conn: sqlite3.Connection) -> int:
    """The database's schema version, without any DDL (0 if never migrated).

    Safe on read-only connections; used for production checks and health.
    """
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
    ).fetchone()
    if not exists:
        return 0
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return row[0] or 0


def require_current_schema(conn: sqlite3.Connection, env: str = "production") -> int:
    """Check, without changing anything, that the schema matches the code.

    The production service never runs DDL (P-1); migrations are applied with
    ``spend-manager-db migrate --env production``.

    Raises:
        SchemaOutdatedError: the database is older than the code.
        SchemaVersionError: the database is newer than the code.
    """
    version = read_schema_version(conn)
    latest = required_version()
    if version > latest:
        raise SchemaVersionError(
            f"database schema version {version} is newer than supported version {latest}"
        )
    if version < latest:
        raise SchemaOutdatedError(
            f"{env} schema is v{version}, code requires v{latest} — run "
            f"`spend-manager-db migrate --env {env}`"
        )
    return version


def current_version(conn: sqlite3.Connection) -> int:
    conn.execute(_SCHEMA_VERSION_DDL)
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return row[0] or 0


def ensure_schema(conn: sqlite3.Connection) -> int:
    """Apply any pending migrations; return the resulting schema version.

    Idempotent and safe under concurrent callers. Each migration runs in its
    own transaction together with its ``schema_version`` row, so a failed
    migration leaves no partial schema.

    Raises:
        SchemaVersionError: the database was created by newer code.
    """
    version = current_version(conn)
    latest = MIGRATIONS[-1][0]
    if version > latest:
        raise SchemaVersionError(
            f"database schema version {version} is newer than supported version {latest}"
        )
    for target, ddl in MIGRATIONS:
        if target <= version:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Re-check under the write lock: a concurrent caller may have
            # applied this migration while we waited for the lock.
            if current_version(conn) >= target:
                conn.execute("COMMIT")
                version = target
                continue
            for statement in _split_statements(ddl):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
                (target, utc_now_iso()),
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        version = target
    return version


def _split_statements(ddl: str) -> list[str]:
    # ``executescript`` would issue its own COMMIT, breaking the per-migration
    # transaction; the DDL above contains no ';' inside statements, so a
    # plain split is safe.
    return [s.strip() for s in ddl.split(";") if s.strip()]
