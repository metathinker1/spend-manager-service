"""Bulk categorize by payee, service rules (2026-12-26-bulk-categorize-by-payee unit 1 FD §3)."""

from __future__ import annotations

import pytest
from read_fixture import CARD, CHECKING, DINING, GROCERIES, HOUSEHOLD
from write_fixture import build_write_db, connect

from spend_manager.api.models import (
    BulkSave,
    LineFilterParams,
    PayeeBulkCategorize,
    TransactionFilter,
)
from spend_manager.db import payee_defaults as defaults_db
from spend_manager.exceptions import EditValidationError, NotFoundError, VersionConflictError
from spend_manager.services import payee_bulk as service
from spend_manager.services.edits import save_uncategorized, undo_change_set
from spend_manager.services.transactions_query import get_transaction_page

NOW = "2026-12-27T00:00:00Z"


@pytest.fixture
def conn(tmp_path):
    connection = connect(build_write_db(tmp_path / "sm.db"))
    yield connection
    connection.close()


def add(conn, payee, count=1, *, first_id, split=False, category=None, date="2026-05-01", **extra):
    """``count`` transactions of -1000 each, newest id last."""
    for i in range(first_id, first_id + count):
        conn.execute(
            "INSERT INTO spend_transaction (id, account_id, category_id, date, type,"
            " amount_cents, payee, memo, is_split) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                i,
                extra.get("account", CHECKING),
                category,
                date,
                extra.get("type", "withdrawal"),
                extra.get("amount", -1000),
                payee,
                None,
                int(split),
            ),
        )
        if split:
            conn.execute(
                "INSERT INTO transaction_split (spend_transaction_id, category_id, amount_cents,"
                " sequence) VALUES (?, ?, -1000, 1)",
                (i, GROCERIES),
            )


def default(conn, key, name, *category_ids):
    entry_id = defaults_db.insert_entry(conn, key, name, NOW)
    defaults_db.set_categories(conn, entry_id, category_ids)


def info(conn, key, **params):
    return service.bulk_info(conn, LineFilterParams(payee_key=[key], **params))


def categorize(conn, key, category_id, *, token=None, save=False, **params):
    f = LineFilterParams(payee_key=[key], **params)
    return service.categorize(
        conn,
        PayeeBulkCategorize(
            filter=f,
            category_id=category_id,
            covered_token=token or service.bulk_info(conn, f).covered_token,
            save_as_default=save,
        ),
    )


def dump(conn):
    tables = ("spend_transaction", "transaction_split", "change_set", "edit_history", "tag")
    tables += ("payee_default", "payee_default_category")
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in tables}


def edit(*splits, version=1, category_id=None, **extra):
    return {
        "expected_version": version,
        "payee": "Shop",
        "memo": None,
        "category_id": category_id,
        "tag_ids": [],
        "is_split": bool(splits),
        "splits": [{"category_id": c, "memo": None, "amount_cents": a} for c, a in splits],
        **extra,
    }


def save_all(conn, items: dict[int, dict]):
    return save_uncategorized(
        conn,
        BulkSave.model_validate(
            {"items": [{"transaction_id": i, "edit": e} for i, e in items.items()]}
        ),
    )


class TestListPayees:
    def test_groups_by_key_and_sorts_by_name(self, conn):
        add(conn, "AMAZON*A1", 2, first_id=500)
        add(conn, "Amazon*B2", 1, first_id=510)
        add(conn, "12345", 1, first_id=520)  # no key

        payees = service.list_payees(conn)

        names = [p.display_name for p in payees]
        assert names == sorted(names, key=str.casefold)
        amazon = next(p for p in payees if p.payee_key == "amazon")
        assert (amazon.display_name, amazon.transaction_count) == ("AMAZON*A1", 3)
        assert "" not in {p.payee_key for p in payees}
        assert "12345" not in names

    def test_name_tie_goes_to_the_most_recent(self, conn):
        add(conn, "Shop*1", first_id=500, date="2026-05-02")
        add(conn, "SHOP*2", first_id=501, date="2026-05-01")

        assert info(conn, "shop").display_name == "Shop*1"

    def test_stored_name_wins(self, conn):
        add(conn, "AMAZON*A1", 2, first_id=500)
        default(conn, "amazon", "Amazon.com")

        assert info(conn, "amazon").display_name == "Amazon.com"
        assert "Amazon.com" in {p.display_name for p in service.list_payees(conn)}


class TestKind:
    @pytest.mark.parametrize(
        ("split", "ordinary", "kind"),
        [
            (0, 3, "single_category"),
            (1, 10, "single_category"),  # 9.09%
            (1, 9, "split"),  # exactly 10%
            (2, 0, "split"),
        ],
    )
    def test_ten_percent_rule(self, conn, split, ordinary, kind):
        add(conn, "Shop", split, first_id=500, split=True)
        add(conn, "Shop", ordinary, first_id=600)

        result = info(conn, "shop")

        assert result.kind == kind
        assert (result.transaction_count, result.split_transaction_count) == (
            split + ordinary,
            split,
        )

    def test_ignores_the_other_filters(self, conn):
        add(conn, "Shop", 1, first_id=500, split=True, date="2025-01-01")
        add(conn, "Shop", 3, first_id=600)

        result = info(conn, "shop", date_from="2026-01-01")

        assert result.kind == "split"
        assert result.transaction_count == 4

    def test_unknown_payee(self, conn):
        with pytest.raises(NotFoundError):
            info(conn, "nobody")


class TestCovered:
    def test_only_uncategorized_ordinary_transactions(self, conn):
        add(conn, "Shop", 2, first_id=500)
        add(conn, "Shop", 1, first_id=510, category=GROCERIES)
        add(conn, "Shop", 1, first_id=520, split=True)
        add(conn, "Other", 1, first_id=530)

        assert [c.transaction_id for c in info(conn, "shop").covered] == [501, 500]

    def test_every_filter_applies(self, conn):
        add(conn, "Shop", 1, first_id=500, date="2025-05-01")
        add(conn, "Shop", 1, first_id=501, account=CARD)
        add(conn, "Shop", 1, first_id=502)

        def ids(**params):
            return [c.transaction_id for c in info(conn, "shop", **params).covered]

        assert ids() == [502, 501, 500]
        assert ids(date_from="2026-01-01") == [502, 501]
        assert ids(account_id=[CARD]) == [501]
        assert ids(q="shop") == [502, 501, 500]
        assert ids(q="nothing") == []
        assert ids(category_id=[GROCERIES]) == []
        assert ids(category_id=[GROCERIES], uncategorized=True) == [502, 501, 500]

    def test_positions_are_places_in_the_list(self, conn):
        add(conn, "Shop", 3, first_id=500)
        add(conn, "Shop", 3, first_id=503, category=GROCERIES)
        add(conn, "Shop", 1, first_id=506)
        add(conn, "Shop", 1, first_id=400, date="2026-06-01", split=True)

        covered = info(conn, "shop").covered

        assert [(c.transaction_id, c.position) for c in covered] == [
            (506, 1),
            (502, 5),
            (501, 6),
            (500, 7),
        ]
        for item in covered:
            page = get_transaction_page(
                conn, TransactionFilter(payee_key=["shop"], page=item.position + 1, page_size=1)
            )
            assert page.items[0].id == item.transaction_id

    def test_token_follows_the_covered_transactions(self, conn):
        add(conn, "Shop", 2, first_id=500)
        first = info(conn, "shop").covered_token
        add(conn, "Other", 1, first_id=600)
        assert info(conn, "shop").covered_token == first

        conn.execute("UPDATE spend_transaction SET version = 2 WHERE id = 500")
        edited = info(conn, "shop").covered_token
        add(conn, "Shop", 1, first_id=510)

        assert len({first, edited, info(conn, "shop").covered_token}) == 3

    def test_defaults(self, conn):
        add(conn, "Shop", first_id=500)
        assert info(conn, "shop").default_category_ids == []
        default(conn, "shop", "Shop", HOUSEHOLD, GROCERIES)
        assert info(conn, "shop").default_category_ids == [GROCERIES, HOUSEHOLD]


class TestCategorize:
    def test_more_than_the_bulk_limit_in_one_change_and_one_undo(self, conn):
        add(conn, "Shop", 250, first_id=500)
        add(conn, "Shop", 1, first_id=900, category=HOUSEHOLD)
        before = conn.execute("SELECT id, category_id, is_split FROM spend_transaction").fetchall()

        result = categorize(conn, "shop", GROCERIES)

        assert (result.updated_transactions, result.default_saved) == (250, False)
        categories = conn.execute(
            "SELECT category_id, COUNT(*) FROM spend_transaction WHERE payee = 'Shop'"
            " GROUP BY 1 ORDER BY 1"
        ).fetchall()
        assert [tuple(r) for r in categories] == [(GROCERIES, 250), (HOUSEHOLD, 1)]
        assert conn.execute("SELECT kind FROM change_set").fetchall()[0][0] == "bulk_categorize"

        undone = undo_change_set(conn, result.change_set_id)

        assert len(undone.transaction_ids) == 250
        after = conn.execute("SELECT id, category_id, is_split FROM spend_transaction").fetchall()
        assert [tuple(r) for r in after] == [tuple(r) for r in before]

    def test_only_the_filtered_transactions(self, conn):
        add(conn, "Shop", 1, first_id=500, date="2025-05-01")
        add(conn, "Shop", 1, first_id=501)

        assert categorize(conn, "shop", GROCERIES, date_from="2026-01-01").updated_transactions == 1
        assert [c.transaction_id for c in info(conn, "shop").covered] == [500]

    def test_stale_token(self, conn):
        add(conn, "Shop", 2, first_id=500)
        token = info(conn, "shop").covered_token
        add(conn, "Shop", 1, first_id=510)
        before = dump(conn)

        with pytest.raises(VersionConflictError, match="there are now 3"):
            categorize(conn, "shop", GROCERIES, token=token, save=True)

        assert dump(conn) == before

    def test_nothing_covered(self, conn):
        add(conn, "Shop", 1, first_id=500, category=GROCERIES)
        with pytest.raises(EditValidationError, match="No uncategorized"):
            categorize(conn, "shop", GROCERIES)

    def test_split_payee_is_refused(self, conn):
        add(conn, "Shop", 1, first_id=500, split=True)
        add(conn, "Shop", 1, first_id=510)
        with pytest.raises(EditValidationError, match="are split"):
            categorize(conn, "shop", GROCERIES)

    def test_unknown_category_and_payee(self, conn):
        add(conn, "Shop", 1, first_id=500)
        with pytest.raises(EditValidationError, match="Unknown category 999"):
            categorize(conn, "shop", 999)
        with pytest.raises(NotFoundError):
            categorize(conn, "nobody", GROCERIES, token="x")


class TestSaveAsDefault:
    def entry(self, conn):
        return defaults_db.get_entry_by_key(conn, "shop")

    def test_creates_the_entry(self, conn):
        add(conn, "Shop*1", 2, first_id=500)

        result = categorize(conn, "shop", GROCERIES, save=True)

        assert result.default_saved
        assert self.entry(conn).display_name == "Shop*1"
        assert self.entry(conn).category_ids == (GROCERIES,)

    def test_replaces_several_and_undo_keeps_the_default(self, conn):
        add(conn, "Shop", 1, first_id=500)
        default(conn, "shop", "My shop", GROCERIES, HOUSEHOLD)

        result = categorize(conn, "shop", HOUSEHOLD, save=True)
        undo_change_set(conn, result.change_set_id)

        assert self.entry(conn).category_ids == (HOUSEHOLD,)
        assert self.entry(conn).display_name == "My shop"
        assert len(info(conn, "shop").covered) == 1

    def test_same_default_is_left_alone(self, conn):
        add(conn, "Shop", 1, first_id=500)
        default(conn, "shop", "Shop", GROCERIES)

        categorize(conn, "shop", GROCERIES, save=True)

        assert self.entry(conn).updated_at == NOW

    def test_hidden_category_rolls_everything_back(self, conn):
        add(conn, "Shop", 1, first_id=500)
        before = dump(conn)

        with pytest.raises(EditValidationError, match="Hidden"):
            categorize(conn, "shop", DINING, save=True)

        assert dump(conn) == before
        assert categorize(conn, "shop", DINING).updated_transactions == 1

    def test_hidden_category_already_a_default(self, conn):
        add(conn, "Shop", 1, first_id=500)
        default(conn, "shop", "Shop", DINING, GROCERIES)

        categorize(conn, "shop", DINING, save=True)

        assert self.entry(conn).category_ids == (DINING,)


class TestSaveTransactions:
    @pytest.fixture(autouse=True)
    def _transactions(self, conn):
        add(conn, "Shop", 3, first_id=500)

    def test_splits_and_ordinary_in_one_change_and_one_undo(self, conn):
        before = dump(conn)["spend_transaction"]
        splits_before = dump(conn)["transaction_split"]

        result = save_all(
            conn,
            {
                500: edit((GROCERIES, -400), (HOUSEHOLD, -600), new_tag_names=["Trip"]),
                501: edit(category_id=GROCERIES, new_tag_names=["trip"]),
            },
        )

        rows = {t.id: t for t in result.transactions}
        assert [s.amount_cents for s in rows[500].splits] == [-400, -600]
        assert rows[501].category_id == GROCERIES
        assert rows[500].tags == rows[501].tags  # one new tag, shared
        assert conn.execute("SELECT COUNT(*) FROM change_set").fetchone()[0] == 1

        undone = undo_change_set(conn, result.change_set_id)

        assert undone.transaction_ids == [500, 501]
        without_version = [r[:10] for r in before]
        assert [r[:10] for r in dump(conn)["spend_transaction"]] == without_version
        assert dump(conn)["transaction_split"] == splits_before

    def test_deposits_take_positive_splits(self, conn):
        add(conn, "Shop", 1, first_id=510, type="deposit", amount=900)
        result = save_all(conn, {510: edit((GROCERIES, 400), (HOUSEHOLD, 500))})
        assert result.transactions[0].is_split

    @pytest.mark.parametrize(
        ("second", "message"),
        [
            (edit((GROCERIES, -400)), "Transaction 501: Splits total"),
            (edit((GROCERIES, 1000)), "Transaction 501: Split 1: amount must be negative"),
            (edit((999, -1000)), "Transaction 501: Unknown category 999"),
            (edit(), "Transaction 501: choose a category or splits"),
        ],
    )
    def test_one_bad_item_saves_nothing(self, conn, second, message):
        before = dump(conn)

        with pytest.raises(EditValidationError, match=message):
            save_all(conn, {500: edit(category_id=GROCERIES), 501: second})

        assert dump(conn) == before

    def test_all_conflicts_are_reported(self, conn):
        conn.execute("UPDATE spend_transaction SET category_id = ? WHERE id = 500", (GROCERIES,))
        before = dump(conn)

        with pytest.raises(VersionConflictError) as error:
            save_all(
                conn,
                {
                    500: edit(category_id=HOUSEHOLD),  # already categorized
                    501: edit(category_id=HOUSEHOLD, version=7),
                    502: edit(category_id=HOUSEHOLD),
                    106: edit(category_id=HOUSEHOLD),  # already split
                },
            )

        assert error.value.transaction_ids == [106, 500, 501]
        assert dump(conn) == before

    def test_unknown_and_repeated_transactions(self, conn):
        with pytest.raises(NotFoundError):
            save_all(conn, {9999: edit(category_id=GROCERIES)})
        item = {"transaction_id": 500, "edit": edit(category_id=GROCERIES)}
        with pytest.raises(EditValidationError, match="twice"):
            save_uncategorized(conn, BulkSave.model_validate({"items": [item, item]}))
