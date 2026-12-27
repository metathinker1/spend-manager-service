"""Normalize payee text into the key payee defaults are stored and matched by.

2026-12-24-payee-default-categories unit 1 FD §2 PK-1..PK-3. The same
function serves initialization, manual entries, the key preview and the
MoneyWell import, so all of them agree on which payees are "the same".
"""

from __future__ import annotations

import re

_REFERENCE = re.compile(r"\*\S*")  # "*B94J7", "*1", "*" — a reference token
_DIGITS = re.compile(r"\d+")
_PUNCTUATION = re.compile(r"[^\w&'\s]|_")  # keep letters, digits, & and '


def payee_key(payee: str) -> str:
    """The normalized key of ``payee``; ``""`` when nothing is left to match on.

    Steps (PK-1): lower-case; drop ``*`` with the non-space characters after
    it; drop digit runs; turn other punctuation into spaces; collapse spaces.

    >>> payee_key("AMAZON PRIME*B94J7")
    'amazon prime'
    >>> payee_key("PAYPAL *XXXX 1234")
    'paypal'
    """
    text = payee.lower()
    text = _REFERENCE.sub(" ", text)
    text = _DIGITS.sub(" ", text)
    text = _PUNCTUATION.sub(" ", text)
    return " ".join(text.split())
