"""Payee filter and bulk categorize by payee over HTTP (2026-12-26-bulk-categorize-by-payee)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from read_fixture import GROCERIES, HOUSEHOLD
from write_fixture import build_write_db, connect

from spend_manager.config import Settings, get_settings
from spend_manager.main import app


@pytest.fixture
def client(tmp_path):
    path = build_write_db(tmp_path / "sm.db")
    conn = connect(path)
    conn.executemany(
        "INSERT INTO spend_transaction (id, account_id, date, type, amount_cents, payee)"
        " VALUES (?, 1, '2026-05-01', 'withdrawal', -1000, ?)",
        [(500, "Shop*1"), (501, "SHOP*2"), (502, "Shop")],
    )
    conn.close()
    settings = Settings(moneywell_store_root=str(tmp_path), spend_manager_db_path=str(path))
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.clear()


def bulk(client, **params):
    return client.get("/api/payee-bulk", params={"payee_key": "shop", **params})


def item(transaction_id, category_id=GROCERIES, version=1):
    return {
        "transaction_id": transaction_id,
        "edit": {
            "expected_version": version,
            "payee": "Shop",
            "memo": None,
            "category_id": category_id,
            "tag_ids": [],
            "is_split": False,
        },
    }


def test_filter_agrees_in_list_summary_and_csv(client):
    params = {"payee_key": ["shop", "costco"]}

    page = client.get("/api/transactions", params=params).json()
    csv = client.get("/api/transactions/export.csv", params=params).text.strip().splitlines()

    assert [i["id"] for i in page["items"]] == [502, 501, 500, 106]
    assert page["matching_line_count"] == 5  # COSTCO has two splits
    assert page["matching_total_cents"] == -15000
    assert len(csv) == 1 + 5


def test_filter_combines_and_unknown_matches_nothing(client):
    def total(**params):
        return client.get("/api/transactions", params=params).json()["total_transactions"]

    assert total(payee_key="costco", category_id=HOUSEHOLD) == 1
    assert total(payee_key="costco", date_from="2026-03-01") == 0
    assert total(payee_key="nobody") == 0


@pytest.mark.parametrize("keys", [[""], ["x" * 201], [f"p{i}" for i in range(101)]])
def test_filter_limits(client, keys):
    assert client.get("/api/transactions", params={"payee_key": keys}).status_code == 422


def test_payees(client):
    payees = client.get("/api/payees").json()
    shop = next(p for p in payees if p["payee_key"] == "shop")
    assert shop["transaction_count"] == 3


def test_info_then_categorize_then_undo(client):
    info = bulk(client).json()
    assert info["kind"] == "single_category"
    assert [c["position"] for c in info["covered"]] == [0, 1, 2]
    body = {
        "filter": {"payee_key": ["shop"]},
        "category_id": GROCERIES,
        "covered_token": info["covered_token"],
        "save_as_default": True,
    }

    result = client.post("/api/payee-bulk/categorize", json=body)

    assert result.status_code == 200
    assert result.json()["updated_transactions"] == 3
    assert bulk(client).json()["covered"] == []
    assert bulk(client).json()["default_category_ids"] == [GROCERIES]
    assert client.post("/api/payee-bulk/categorize", json=body).status_code == 409

    undo = client.post(f"/api/change-sets/{result.json()['change_set_id']}/undo")
    assert undo.status_code == 200
    assert len(bulk(client).json()["covered"]) == 3


def test_info_errors(client):
    assert bulk(client, payee_key="nobody").status_code == 404
    assert client.get("/api/payee-bulk").status_code == 422
    two = client.get("/api/payee-bulk", params={"payee_key": ["shop", "costco"]})
    assert two.status_code == 422
    assert "exactly one" in two.text


def test_categorize_needs_one_payee(client):
    body = {"filter": {}, "category_id": GROCERIES, "covered_token": "x"}
    assert client.post("/api/payee-bulk/categorize", json=body).status_code == 422


def test_save_transactions(client):
    url = "/api/payee-bulk/save-transactions"

    conflict = client.post(url, json={"items": [item(500), item(501, version=3)]})
    assert conflict.status_code == 409
    assert conflict.json()["transaction_ids"] == [501]

    saved = client.post(url, json={"items": [item(500), item(501)]})
    assert saved.status_code == 200
    assert {t["category_id"] for t in saved.json()["transactions"]} == {GROCERIES}

    assert client.post(url, json={"items": [item(502, category_id=None)]}).status_code == 400
    assert client.post(url, json={"items": []}).status_code == 422
