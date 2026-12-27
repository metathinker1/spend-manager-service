"""Tests for spend_manager.services.payee_keys (payee-default-categories unit 1 FD PK-1, PK-2)."""

from __future__ import annotations

import pytest

from spend_manager.services.payee_keys import payee_key


@pytest.mark.parametrize(
    ("payee", "key"),
    [
        ("AMAZON PRIME*B94J7", "amazon prime"),
        ("Amazon Prime*Q1", "amazon prime"),
        ("LYFT   *1 RIDE 03-02 HELP.LYFT.C", "lyft ride help lyft c"),
        ("PAYPAL *XXXX 1234", "paypal"),
        ("LEHI CITY        DEBITS     0042", "lehi city debits"),
        ("Trader Joe's #123", "trader joe's"),
        ("B&H Photo", "b&h photo"),
        ("Café Rio", "café rio"),
        ("snake_case_name", "snake case name"),
        ("  COSTCO  ", "costco"),
        ("Costco", "costco"),
    ],
)
def test_payee_key(payee, key):
    assert payee_key(payee) == key


@pytest.mark.parametrize("payee", ["", "   ", "1234", "*ABC", "#12 - 34", "*1 *2"])
def test_nothing_to_match_on_gives_empty_key(payee):
    assert payee_key(payee) == ""


def test_key_is_stable():
    once = payee_key("PAYPAL *AC WALKFT T6DA 4029357733")
    assert payee_key(once) == once
