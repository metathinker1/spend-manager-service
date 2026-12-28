"""Request and response models of the read and write API (Application Design → Component Methods).

Money is always integer cents (``*_cents``), dates are ISO ``YYYY-MM-DD`` and
months ``YYYY-MM``. The filter models are FastAPI query-parameter models, so
their field names are the query parameter names (``account_id`` and
``category_id`` repeat).
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, Field, field_validator, model_validator

from spend_manager.db.queries import LineFilter

MAX_FILTER_IDS = 100
MAX_SEARCH_LENGTH = 100
MAX_PAYEE_LENGTH = 200


class LineFilterParams(BaseModel):
    """Which lines match (BR-1); used as-is by the CSV export."""

    date_from: dt.date | None = Field(default=None, description="Inclusive start date.")
    date_to: dt.date | None = Field(default=None, description="Inclusive end date.")
    account_id: list[int] = Field(
        default_factory=list, max_length=MAX_FILTER_IDS, description="Any of these accounts."
    )
    category_id: list[int] = Field(
        default_factory=list,
        max_length=MAX_FILTER_IDS,
        description="Any of these categories (split lines use the split's category).",
    )
    payee_key: list[Annotated[str, Field(min_length=1, max_length=MAX_PAYEE_LENGTH)]] = Field(
        default_factory=list,
        max_length=MAX_FILTER_IDS,
        description="Any of these payees, by normalized key (see GET /api/payees).",
    )
    uncategorized: bool = Field(default=False, description="Also match lines with no category.")
    include_transfers: bool = Field(
        default=False, description="Include lines in the category named 'Transfer'."
    )
    q: str | None = Field(
        default=None,
        description=(
            f"Case-insensitive text in payee, transaction memo or split memo "
            f"(trimmed, at most {MAX_SEARCH_LENGTH} characters)."
        ),
    )

    @field_validator("q")
    @classmethod
    def _trim_search(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if len(value) > MAX_SEARCH_LENGTH:
            raise ValueError(f"must be at most {MAX_SEARCH_LENGTH} characters")
        return value or None

    @model_validator(mode="after")
    def _check_date_range(self) -> LineFilterParams:
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from must not be after date_to")
        return self

    def to_line_filter(self) -> LineFilter:
        return LineFilter(
            date_from=self.date_from,
            date_to=self.date_to,
            account_ids=tuple(self.account_id),
            category_ids=tuple(self.category_id),
            uncategorized=self.uncategorized,
            include_transfers=self.include_transfers,
            q=self.q,
            payee_keys=tuple(self.payee_key),
        )


class TransactionFilter(LineFilterParams):
    """Line filter plus paging for the transaction list (BR-2)."""

    page: int = Field(default=1, ge=1, le=1_000_000)
    page_size: int = Field(default=50, ge=1, le=200)


class TagRef(BaseModel):
    id: int
    name: str


class SplitRow(BaseModel):
    id: int
    category_id: int | None
    category_name: str | None
    memo: str | None
    amount_cents: int
    is_transfer: bool
    matches: bool = Field(description="This split line matches the filter.")
    tags: list[TagRef] = Field(default_factory=list)


class TransactionRow(BaseModel):
    id: int
    date: dt.date
    account_id: int
    account_name: str
    type: Literal["deposit", "withdrawal", "check"]
    payee: str | None
    memo: str | None
    amount_cents: int
    category_id: int | None
    category_name: str | None
    is_split: bool
    is_transfer: bool
    matches: bool
    version: int = Field(description="Send back as expected_version when saving an edit.")
    updated_at: str | None = Field(description="Last edit in Spend Manager (UTC), null if never.")
    tags: list[TagRef] = Field(default_factory=list)
    splits: list[SplitRow]


class TransactionPage(BaseModel):
    items: list[TransactionRow]
    page: int
    page_size: int
    total_transactions: int = Field(description="Transactions with at least one matching line.")
    matching_line_count: int
    matching_total_cents: int = Field(description="Signed sum of the matching lines only.")


class Period(BaseModel):
    kind: Literal["month", "year", "last12", "all"]
    date_from: dt.date
    date_to: dt.date
    label: str
    months: list[str] = Field(description="The months of the period, YYYY-MM, oldest first.")


class SpendingRow(BaseModel):
    category_id: int | None = Field(description="null for the Uncategorized row.")
    category_name: str
    spending_cents: int = Field(description="−SUM(amount_cents); refunds reduce it.")
    line_count: int


class SpendingByCategoryReport(BaseModel):
    period: Period
    rows: list[SpendingRow]
    total_cents: int


class MatrixRow(BaseModel):
    category_id: int | None = Field(description="null for the Uncategorized row.")
    category_name: str
    cells_cents: list[int] = Field(description="Spending per month, aligned to ``months``.")
    line_counts: list[int] = Field(
        description="Spending lines per month, aligned to ``months``; 0 means no lines."
    )
    total_cents: int


class CategoryByMonthReport(BaseModel):
    period: Period
    months: list[str]
    rows: list[MatrixRow]
    column_totals_cents: list[int]
    column_line_counts: list[int] = Field(
        description="Spending lines per month over all rows, aligned to ``months``."
    )
    grand_total_cents: int


class Account(BaseModel):
    id: int
    name: str
    type: str
    is_hidden: bool


class Category(BaseModel):
    id: int
    name: str
    type: Literal["income", "expense"]
    is_hidden: bool
    line_count: int = Field(description="Lines (non-split transactions and splits) using it.")


class Snapshot(BaseModel):
    name: str = Field(description="Folder or .zip name directly under MONEYWELL_STORE_ROOT.")
    kind: Literal["folder", "zip"]
    snapshot_date: dt.date | None


# --- Write API (2026-11-03-transactions-inline-edit unit 1 FD §1.3) -----------------

MAX_MEMO_LENGTH = 500
MAX_CATEGORY_NAME_LENGTH = 100
MAX_TAG_NAME_LENGTH = 50
MAX_AMOUNT_CENTS = 10_000_000_000
MAX_SPLITS = 50
MAX_TAGS_PER_LINE = 20
MAX_BULK_LINES = 200


def _optional_text(max_length: int):
    def check(value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if len(value) > max_length:
            raise ValueError(f"must be at most {max_length} characters")
        return value or None

    return AfterValidator(check)


def _name(max_length: int):
    def check(value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be empty")
        if len(value) > max_length:
            raise ValueError(f"must be at most {max_length} characters")
        return value

    return AfterValidator(check)


def _amount(value: int) -> int:
    if value == 0:
        raise ValueError("must not be zero")
    if abs(value) > MAX_AMOUNT_CENTS:
        raise ValueError(f"must be at most {MAX_AMOUNT_CENTS} cents in size")
    return value


Payee = Annotated[str | None, _optional_text(MAX_PAYEE_LENGTH)]
Memo = Annotated[str | None, _optional_text(MAX_MEMO_LENGTH)]
CategoryName = Annotated[str, _name(MAX_CATEGORY_NAME_LENGTH)]
TagName = Annotated[str, _name(MAX_TAG_NAME_LENGTH)]
AmountCents = Annotated[int, AfterValidator(_amount)]
TagIds = Annotated[list[int], Field(max_length=MAX_TAGS_PER_LINE)]
NewTagNames = Annotated[list[TagName], Field(max_length=MAX_TAGS_PER_LINE)]


class SplitEdit(BaseModel):
    """One split line of a row save; ``id`` null creates a split."""

    id: int | None = None
    category_id: int | None
    memo: Memo
    amount_cents: AmountCents = Field(
        description="Signed cents; the sign must match the transaction type."
    )
    tag_ids: TagIds = Field(default_factory=list)
    new_tag_names: NewTagNames = Field(default_factory=list)


class TransactionEdit(BaseModel):
    """The full editable state of a transaction row (PUT semantics).

    Splits with an ``id`` are updated, splits without one are created, and
    existing splits missing from the list are deleted.
    """

    expected_version: int = Field(ge=1)
    payee: Payee
    memo: Memo
    category_id: int | None = Field(description="Must be null when is_split is true.")
    tag_ids: TagIds
    new_tag_names: NewTagNames = Field(default_factory=list)
    is_split: bool
    splits: list[SplitEdit] = Field(default_factory=list, max_length=MAX_SPLITS)


class SaveResult(BaseModel):
    change_set_id: int | None = Field(description="null when nothing changed.")
    transaction: TransactionRow


class BulkLine(BaseModel):
    transaction_id: int
    split_id: int | None = None
    expected_version: int = Field(ge=1)


class BulkCategorize(BaseModel):
    category_id: int | None = Field(description="null = Uncategorized.")
    lines: list[BulkLine] = Field(min_length=1, max_length=MAX_BULK_LINES)


class BulkResult(BaseModel):
    change_set_id: int | None
    updated_lines: int


class UndoResult(BaseModel):
    change_set_id: int = Field(description="The change set recording the undo.")
    transaction_ids: list[int]


class HistoryEntry(BaseModel):
    change_set_id: int
    at: str
    kind: Literal["row_edit", "bulk_categorize", "undo", "category", "tag"]
    entity: Literal["transaction", "split", "transaction_tag", "split_tag", "category", "tag"]
    entity_id: int
    action: Literal["update", "insert", "delete"]
    field: str | None
    old_value: Any = None
    new_value: Any = None


class CategoryCreate(BaseModel):
    name: CategoryName
    type: Literal["income", "expense"]


class CategoryUpdate(BaseModel):
    name: CategoryName | None = None
    is_hidden: bool | None = None


class Tag(BaseModel):
    id: int
    name: str
    line_count: int


class TagCreate(BaseModel):
    name: TagName


class TagUpdate(BaseModel):
    name: TagName


class BackupNowResult(BaseModel):
    status: Literal["created", "skipped_unchanged", "failed", "disabled"]
    file: str | None = None
    detail: str | None = None


# --- Payee default categories (2026-12-24-payee-default-categories unit 1 FD §1.3) ---

MAX_PAYEE_DEFAULT_CATEGORIES = 50
MAX_INITIALIZE_KEYS = 5000

PayeeName = Annotated[str, _name(MAX_PAYEE_LENGTH)]
PayeeCategoryIds = Annotated[list[int], Field(max_length=MAX_PAYEE_DEFAULT_CATEGORIES)]


class PayeeDefault(BaseModel):
    id: int
    payee_key: str = Field(description="Normalized payee text that transactions are matched by.")
    display_name: str
    category_ids: list[int] = Field(
        description="Ascending. One = applied on import; none or several = stored only."
    )
    updated_at: str


class PayeeDefaultCreate(BaseModel):
    display_name: PayeeName
    category_ids: PayeeCategoryIds = Field(default_factory=list)


class PayeeDefaultUpdate(BaseModel):
    category_ids: PayeeCategoryIds


class PayeeKey(BaseModel):
    payee: str
    payee_key: str = Field(description='"" when the text has nothing to match on.')
    existing_id: int | None = Field(description="Entry already stored under this key.")


class PayeeDefaultProposal(BaseModel):
    payee_key: str
    display_name: str
    status: Literal["new", "changed"]
    entry_id: int | None
    current_category_ids: list[int]
    proposed_category_ids: list[int]
    categorized_line_count: int
    has_splits: bool


class InitializePreview(BaseModel):
    proposals: list[PayeeDefaultProposal] = Field(
        description="New first, then changed; each by display name."
    )
    new_count: int
    changed_count: int
    unchanged_count: int


class InitializeApply(BaseModel):
    payee_keys: list[str] = Field(min_length=1, max_length=MAX_INITIALIZE_KEYS)


class InitializeResult(BaseModel):
    added: int
    replaced: int
    skipped: int = Field(description="Selected keys that were not (or no longer) proposed.")


# --- Bulk categorize by payee (2026-12-26-bulk-categorize-by-payee unit 1 FD §2) ------


class PayeeChoice(BaseModel):
    payee_key: str = Field(description="Value for the payee_key filter.")
    display_name: str
    transaction_count: int


class CoveredTransaction(BaseModel):
    transaction_id: int
    position: int = Field(description="0-based place in the whole filtered list.")


class PayeeBulkInfo(BaseModel):
    payee_key: str
    display_name: str
    kind: Literal["single_category", "split"] = Field(
        description="split: at least 10% of the payee's transactions are split."
    )
    transaction_count: int = Field(description="All of the payee's transactions, unfiltered.")
    split_transaction_count: int = Field(description="The split ones among them.")
    default_category_ids: list[int] = Field(description="Ascending; empty without defaults.")
    covered: list[CoveredTransaction] = Field(
        description="Uncategorized, non-split transactions matching the filter, in list order."
    )
    covered_token: str = Field(description="Send back when categorizing; changes with `covered`.")


class PayeeBulkCategorize(BaseModel):
    filter: LineFilterParams = Field(description="Must name exactly one payee_key.")
    category_id: int
    covered_token: str = Field(max_length=100)
    save_as_default: bool = Field(
        default=False, description="Also make the category the payee's only default."
    )

    @field_validator("filter")
    @classmethod
    def _one_payee(cls, value: LineFilterParams) -> LineFilterParams:
        if len(value.payee_key) != 1:
            raise ValueError("exactly one payee_key is required")
        return value


class PayeeBulkCategorizeResult(BaseModel):
    change_set_id: int
    updated_transactions: int
    default_saved: bool


class BulkSaveItem(BaseModel):
    transaction_id: int
    edit: TransactionEdit


class BulkSave(BaseModel):
    items: list[BulkSaveItem] = Field(min_length=1, max_length=MAX_BULK_LINES)


class BulkSaveResult(BaseModel):
    change_set_id: int
    transactions: list[TransactionRow]
