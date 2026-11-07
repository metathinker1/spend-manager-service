"""The read-API database plus what the write tests need (synthetic data only).

On top of ``read_fixture.build_read_db``:

    tags            1 Christmas, 2 Haircut, 3 Unused
    tag links       T101 → Christmas; S201 → Haircut
    MoneyWell uids  S201 = "SPL-A", Household category = "CAT-H"
    T112 2026-03-20 acct 1  deposit  +20000  "Rent share", split:
      S205 Salary +15000, S206 (none) +5000
    T113 2026-03-25 acct 1  withdrawal -2000 "Store", split with a refund line:
      S207 Groceries -2500, S208 Groceries +500
    Category 14 "Unused" (expense, imported uid "CAT-U") — used by no line.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from read_fixture import CHECKING, GROCERIES, HOUSEHOLD, SALARY, build_read_db

from spend_manager.db.schema import open_db

UNUSED = 14
CHRISTMAS, HAIRCUT, UNUSED_TAG = 1, 2, 3


def build_write_db(path: Path) -> Path:
    build_read_db(path)
    conn = open_db(path)
    try:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO category (id, moneywell_uid, name, type, is_hidden, sequence)"
            " VALUES (?, 'CAT-U', 'Unused', 'expense', 0, 5)",
            (UNUSED,),
        )
        conn.execute("UPDATE category SET moneywell_uid = 'CAT-H' WHERE id = ?", (HOUSEHOLD,))
        conn.execute("UPDATE transaction_split SET moneywell_uid = 'SPL-A' WHERE id = 201")
        conn.executemany(
            "INSERT INTO tag (id, name) VALUES (?, ?)",
            [(CHRISTMAS, "Christmas"), (HAIRCUT, "Haircut"), (UNUSED_TAG, "Unused")],
        )
        conn.execute("INSERT INTO transaction_tag VALUES (101, ?)", (CHRISTMAS,))
        conn.execute("INSERT INTO transaction_split_tag VALUES (201, ?)", (HAIRCUT,))
        conn.executemany(
            "INSERT INTO spend_transaction (id, account_id, category_id, date, type,"
            " amount_cents, payee, memo, is_split) VALUES (?, ?, NULL, ?, ?, ?, ?, NULL, 1)",
            [
                (112, CHECKING, "2026-03-20", "deposit", 20000, "Rent share"),
                (113, CHECKING, "2026-03-25", "withdrawal", -2000, "Store"),
            ],
        )
        conn.executemany(
            "INSERT INTO transaction_split (id, spend_transaction_id, category_id,"
            " amount_cents, memo, sequence) VALUES (?, ?, ?, ?, NULL, ?)",
            [
                (205, 112, SALARY, 15000, 1),
                (206, 112, None, 5000, 2),
                (207, 113, GROCERIES, -2500, 1),
                (208, 113, GROCERIES, 500, 2),
            ],
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    return path


def connect(path: Path) -> sqlite3.Connection:
    """A writable connection shaped like the API's ``WriteConnection``."""
    conn = open_db(path)
    conn.row_factory = sqlite3.Row
    return conn
