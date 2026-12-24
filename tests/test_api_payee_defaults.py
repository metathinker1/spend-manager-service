"""API tests for /api/payee-defaults (2026-12-24-payee-default-categories unit 1 FD §3.3).

``get_settings`` is overridden to per-test tmp paths; only synthetic data is used.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from read_fixture import CHECKING, DINING, GROCERIES, HOUSEHOLD
from write_fixture import build_write_db

from spend_manager.config import Settings, get_settings
from spend_manager.db.schema import open_db
from spend_manager.main import app

URL = "/api/payee-defaults"


@pytest.fixture
def client(tmp_path):
    db_path = build_write_db(tmp_path / "sm.db")
    conn = open_db(db_path)
    # Safeway now has 3 Groceries lines (T101, T108 and this one): enough for a proposal.
    conn.execute(
        "INSERT INTO spend_transaction (id, account_id, category_id, date, type, amount_cents,"
        " payee, is_split) VALUES (150, ?, ?, '2026-04-01', 'withdrawal', -100, 'SAFEWAY #42', 0)",
        (CHECKING, GROCERIES),
    )
    conn.close()
    root = tmp_path / "MoneyWell_Data"
    root.mkdir()
    settings = Settings(moneywell_store_root=str(root), spend_manager_db_path=str(db_path))
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.clear()


def test_crud(client):
    assert client.get(URL).json() == []

    created = client.post(URL, json={"display_name": "Target #7", "category_ids": [HOUSEHOLD]})
    assert created.status_code == 201
    entry = created.json()
    assert entry["payee_key"] == "target"
    assert entry["display_name"] == "Target #7"
    assert entry["category_ids"] == [HOUSEHOLD]
    assert entry["updated_at"]

    updated = client.put(f"{URL}/{entry['id']}", json={"category_ids": [GROCERIES, HOUSEHOLD]})
    assert updated.status_code == 200
    assert updated.json()["category_ids"] == [GROCERIES, HOUSEHOLD]
    assert client.get(URL).json() == [updated.json()]

    assert client.delete(f"{URL}/{entry['id']}").status_code == 204
    assert client.get(URL).json() == []


def test_business_rule_errors_are_400(client):
    client.post(URL, json={"display_name": "Target", "category_ids": []})

    duplicate = client.post(URL, json={"display_name": "TARGET 0001", "category_ids": []})
    assert duplicate.status_code == 400
    assert "already has defaults" in duplicate.json()["detail"]
    no_key = client.post(URL, json={"display_name": "#123", "category_ids": []})
    assert no_key.status_code == 400
    hidden = client.post(URL, json={"display_name": "Cafe", "category_ids": [DINING]})
    assert hidden.json() == {"detail": "Hidden categories cannot be defaults: Dining"}
    unknown = client.post(URL, json={"display_name": "Cafe", "category_ids": [999]})
    assert unknown.json() == {"detail": "Unknown category id(s): 999"}


def test_unknown_entry_is_404(client):
    assert client.put(f"{URL}/999", json={"category_ids": []}).status_code == 404
    assert client.delete(f"{URL}/999").status_code == 404


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", URL, {"display_name": "", "category_ids": []}),
        ("post", URL, {"category_ids": []}),
        ("put", f"{URL}/1", {"category_ids": "x"}),
        ("put", f"{URL}/abc", {"category_ids": []}),
        ("post", f"{URL}/initialize/apply", {"payee_keys": []}),
        ("get", f"{URL}/key", None),
        ("get", f"{URL}/key?payee=" + "x" * 201, None),
    ],
)
def test_malformed_requests_are_422(client, method, path, body):
    response = getattr(client, method)(path, **({"json": body} if body is not None else {}))
    assert response.status_code == 422


def test_key_endpoint_is_not_read_as_an_id(client):
    created = client.post(URL, json={"display_name": "Costco", "category_ids": []}).json()

    response = client.get(f"{URL}/key", params={"payee": "COSTCO WHSE #0042"})

    assert response.status_code == 200
    assert response.json() == {
        "payee": "COSTCO WHSE #0042",
        "payee_key": "costco whse",
        "existing_id": None,
    }
    assert (
        client.get(f"{URL}/key", params={"payee": "costco"}).json()["existing_id"]
        == (created["id"])
    )


def test_initialize_preview_and_apply(client):
    preview = client.get(f"{URL}/initialize/preview")
    assert preview.status_code == 200
    body = preview.json()
    assert (body["new_count"], body["changed_count"], body["unchanged_count"]) == (1, 0, 0)
    assert body["proposals"] == [
        {
            "payee_key": "safeway",
            "display_name": "Safeway",
            "status": "new",
            "entry_id": None,
            "current_category_ids": [],
            "proposed_category_ids": [GROCERIES],
            "categorized_line_count": 3,
            "has_splits": False,
        }
    ]

    applied = client.post(f"{URL}/initialize/apply", json={"payee_keys": ["safeway", "nope"]})
    assert applied.status_code == 200
    assert applied.json() == {"added": 1, "replaced": 0, "skipped": 1}
    assert [e["payee_key"] for e in client.get(URL).json()] == ["safeway"]

    again = client.get(f"{URL}/initialize/preview").json()
    assert (again["new_count"], again["unchanged_count"], again["proposals"]) == (0, 1, [])


def test_deleting_category_via_api_removes_it_from_defaults(client):
    category = client.post("/api/categories", json={"name": "Pets", "type": "expense"}).json()
    entry = client.post(URL, json={"display_name": "Petco", "category_ids": [category["id"]]})

    assert client.delete(f"/api/categories/{category['id']}").status_code == 204

    assert client.get(URL).json()[0]["id"] == entry.json()["id"]
    assert client.get(URL).json()[0]["category_ids"] == []


def test_openapi_exposes_payee_default_models(client):
    schema = client.get("/openapi.json").json()
    for name in ("PayeeDefault", "PayeeKey", "InitializePreview", "InitializeResult"):
        assert name in schema["components"]["schemas"]
    assert (
        "payee_defaults_applied"
        in (schema["components"]["schemas"]["MoneyWellStoreImportResponse"]["properties"])
    )
