"""API tests for the write endpoints (2026-11-03-transactions-inline-edit unit 1).

``get_settings`` is overridden to per-test tmp paths; no real database is used.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from read_fixture import GROCERIES, HOUSEHOLD
from write_fixture import CHRISTMAS, UNUSED, build_write_db

from spend_manager.api import backups as backups_api
from spend_manager.config import Settings, get_settings
from spend_manager.db.backup import BackupResult
from spend_manager.db.schema import ensure_schema, open_db
from spend_manager.exceptions import BackupError
from spend_manager.main import app


@pytest.fixture
def make_client(tmp_path):
    def make(db_path, **extra):
        root = tmp_path / "MoneyWell_Data"
        root.mkdir(exist_ok=True)
        settings = Settings(
            moneywell_store_root=str(root), spend_manager_db_path=str(db_path), **extra
        )
        app.dependency_overrides[get_settings] = lambda: settings
        return TestClient(app, raise_server_exceptions=False)

    try:
        yield make
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def client(make_client, tmp_path):
    return make_client(build_write_db(tmp_path / "sm.db"))


def row(client, transaction_id: int) -> dict:
    items = client.get("/api/transactions", params={"include_transfers": True, "page_size": 200})
    return next(i for i in items.json()["items"] if i["id"] == transaction_id)


def body_of(item: dict, **changes) -> dict:
    body = {
        "expected_version": item["version"],
        "payee": item["payee"],
        "memo": item["memo"],
        "category_id": item["category_id"],
        "tag_ids": [t["id"] for t in item["tags"]],
        "is_split": item["is_split"],
        "splits": [
            {
                "id": s["id"],
                "category_id": s["category_id"],
                "memo": s["memo"],
                "amount_cents": s["amount_cents"],
                "tag_ids": [t["id"] for t in s["tags"]],
            }
            for s in item["splits"]
        ],
    }
    body.update(changes)
    return body


# --- Reads carry what editing needs ----------------------------------------------------------


def test_read_rows_have_version_and_tags(client):
    item = row(client, 106)
    assert item["version"] == 1 and item["updated_at"] is None
    assert item["splits"][0]["tags"] == [{"id": 2, "name": "Haircut"}]
    assert row(client, 101)["tags"] == [{"id": CHRISTMAS, "name": "Christmas"}]


def test_categories_have_line_count(client):
    counts = {c["id"]: c["line_count"] for c in client.get("/api/categories").json()}
    assert counts[UNUSED] == 0 and counts[HOUSEHOLD] == 2


# --- Row save ------------------------------------------------------------------------------


def test_save_and_conflict_and_undo(client):
    item = row(client, 101)

    saved = client.put("/api/transactions/101", json=body_of(item, memo="new memo"))
    assert saved.status_code == 200
    assert saved.json()["transaction"]["memo"] == "new memo"
    assert saved.json()["transaction"]["version"] == 2

    stale = client.put("/api/transactions/101", json=body_of(item, memo="stale"))
    assert stale.status_code == 409
    assert stale.json()["transaction_ids"] == [101]
    assert "changed elsewhere" in stale.json()["detail"]

    undo = client.post(f"/api/change-sets/{saved.json()['change_set_id']}/undo")
    assert undo.status_code == 200 and undo.json()["transaction_ids"] == [101]
    assert row(client, 101)["memo"] is None

    again = client.post(f"/api/change-sets/{saved.json()['change_set_id']}/undo")
    assert again.status_code == 409


def test_save_rule_violation_is_400(client):
    item = row(client, 106)
    body = body_of(item)
    body["splits"][0]["amount_cents"] = -1000

    response = client.put("/api/transactions/106", json=body)

    assert response.status_code == 400
    assert response.json()["detail"].startswith("Splits total")


def test_save_unknown_transaction_is_404(client):
    response = client.put("/api/transactions/999", json=body_of(row(client, 101)))
    assert response.status_code == 404
    assert response.json() == {"detail": "Transaction 999 not found"}


def test_save_malformed_is_422(client):
    response = client.put("/api/transactions/101", json={"expected_version": 1})
    assert response.status_code == 422


# --- Bulk, history ---------------------------------------------------------------------------


def test_bulk_categorize(client):
    response = client.post(
        "/api/lines/categorize",
        json={
            "category_id": HOUSEHOLD,
            "lines": [
                {"transaction_id": 101, "expected_version": 1},
                {"transaction_id": 106, "split_id": 201, "expected_version": 1},
            ],
        },
    )
    assert response.status_code == 200
    assert response.json()["updated_lines"] == 2

    conflict = client.post(
        "/api/lines/categorize",
        json={"category_id": None, "lines": [{"transaction_id": 101, "expected_version": 1}]},
    )
    assert conflict.status_code == 409

    empty = client.post("/api/lines/categorize", json={"category_id": None, "lines": []})
    assert empty.status_code == 422


def test_history(client):
    client.put("/api/transactions/101", json=body_of(row(client, 101), memo="m"))

    response = client.get("/api/transactions/101/history")

    assert response.status_code == 200
    assert [(e["field"], e["new_value"]) for e in response.json()] == [
        ("version", 2),
        ("memo", "m"),
    ]
    assert client.get("/api/transactions/999/history").status_code == 404


def test_undo_unknown_and_not_undoable(client):
    assert client.post("/api/change-sets/999/undo").status_code == 404
    created = client.post("/api/tags", json={"name": "x"})
    assert created.status_code == 201
    response = client.post("/api/change-sets/1/undo")
    assert response.status_code == 400


# --- Categories and tags -------------------------------------------------------------------------


def test_category_endpoints(client):
    created = client.post("/api/categories", json={"name": "Pets", "type": "expense"})
    assert created.status_code == 201 and created.json()["line_count"] == 0
    category_id = created.json()["id"]

    renamed = client.patch(f"/api/categories/{category_id}", json={"name": "Pet care"})
    assert renamed.json()["name"] == "Pet care"
    hidden = client.patch(f"/api/categories/{category_id}", json={"is_hidden": True})
    assert hidden.json()["is_hidden"] is True

    assert (
        client.post("/api/categories", json={"name": "groceries", "type": "expense"}).status_code
        == 400
    )
    assert client.delete(f"/api/categories/{GROCERIES}").status_code == 400
    assert client.delete("/api/categories/999").status_code == 404
    assert client.delete(f"/api/categories/{category_id}").status_code == 204
    assert client.patch("/api/categories/1", json={"name": ""}).status_code == 422


def test_tag_endpoints(client):
    assert [t["name"] for t in client.get("/api/tags").json()] == ["Christmas", "Haircut", "Unused"]
    created = client.post("/api/tags", json={"name": "Gifts"})
    assert created.status_code == 201
    tag_id = created.json()["id"]
    assert (
        client.patch(f"/api/tags/{tag_id}", json={"name": "Presents"}).json()["name"] == "Presents"
    )
    assert client.post("/api/tags", json={"name": "christmas"}).status_code == 400
    assert client.delete(f"/api/tags/{tag_id}").status_code == 204
    assert client.delete(f"/api/tags/{tag_id}").status_code == 404


# --- Backup now ---------------------------------------------------------------------


def test_backup_disabled(client):
    assert client.post("/api/backups").json() == {
        "status": "disabled",
        "file": None,
        "detail": None,
    }


def test_backup_created_and_skipped(make_client, tmp_path):
    client = make_client(
        build_write_db(tmp_path / "sm.db"), spend_manager_backup_dir=str(tmp_path / "backups")
    )

    first = client.post("/api/backups").json()
    second = client.post("/api/backups").json()

    assert first["status"] == "created" and first["file"].endswith(".db.gz")
    assert second == {"status": "skipped_unchanged", "file": first["file"], "detail": None}


def test_backup_failed(make_client, tmp_path, monkeypatch):
    client = make_client(
        build_write_db(tmp_path / "sm.db"), spend_manager_backup_dir=str(tmp_path / "backups")
    )

    def fail(*args, **kwargs) -> BackupResult:
        raise BackupError("disk full")

    monkeypatch.setattr(backups_api, "create_backup", fail)

    assert client.post("/api/backups").json() == {
        "status": "failed",
        "file": None,
        "detail": "disk full",
    }


# --- Connections ---------------------------------------------------------------------------------


def test_write_with_missing_database_is_500_and_creates_nothing(make_client, tmp_path):
    db_path = tmp_path / "missing.db"
    client = make_client(db_path)

    response = client.post("/api/tags", json={"name": "x"})

    assert response.status_code == 500
    assert not db_path.exists()


def test_write_to_v2_database_is_refused(make_client, tmp_path, monkeypatch):
    from spend_manager.db import schema

    db_path = tmp_path / "v2.db"
    conn = open_db(db_path)
    monkeypatch.setattr(schema, "MIGRATIONS", schema.MIGRATIONS[:2])
    ensure_schema(conn)
    conn.close()
    monkeypatch.undo()
    client = make_client(db_path)

    response = client.post("/api/tags", json={"name": "x"})

    assert response.status_code == 500
    conn = open_db(db_path)
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 2  # no DDL
    conn.close()


def test_openapi_exposes_write_models(client):
    spec = client.get("/openapi.json").json()
    for name in (
        "TransactionEdit",
        "SplitEdit",
        "SaveResult",
        "BulkCategorize",
        "UndoResult",
        "HistoryEntry",
        "Tag",
        "TagRef",
        "CategoryCreate",
        "BackupNowResult",
    ):
        assert name in spec["components"]["schemas"], name
    assert "put" in spec["paths"]["/api/transactions/{transaction_id}"]
