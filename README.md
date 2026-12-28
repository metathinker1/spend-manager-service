# spend-manager-service

FastAPI service that imports MoneyWell budget data **directly from MoneyWell's
`persistentStore` SQLite database** into the Spend Manager SQLite database —
accounts, categories (MoneyWell *buckets*), tags, transactions (MoneyWell
*activities*) and splits.

It also serves the data to [spend-manager-ui](../spend-manager-ui) under
`/api`: transaction list, expense reports, CSV export and snapshot list, plus
**edits** of transactions, splits, categories and tags (with history, undo
and conflict detection) and an on-demand backup. The service is the only
process that opens the Spend Manager database.

An older endpoint that turns a monthly MoneyWell text export into a CSV is
still available but **deprecated**.

Built with [AI-DLC](https://github.com) — see the AI-DLC artifacts (requirements,
design, plans) in Google Drive under `AI-DLC → spend-manager-service →`
`2026-09-27-import-moneywell-sqlite` (store import) and
`2026-09-19-import-moneywell-transactions` (text-export CSV import), and under
`AI-DLC → spend-manager-ui → 2026-10-31-spend-manager-ui` (read API, v0.3.0) and
`2026-11-03-transactions-inline-edit` (write API and schema v3, v0.4.0).

## Setup

Requires [uv](https://docs.astral.sh/uv/). Python 3.12 is pinned via `.python-version`
and installed automatically by `uv` if not already present.

```bash
uv sync --all-groups
```

## Environments and configuration

`SPEND_MANAGER_ENV` selects **`development`** (default) or **`production`**.
Both use a local SQLite file; production additionally requires an explicit
database path and a backup folder, and never changes the schema by itself.

Settings are read from, in order of precedence: real environment variables →
`.env.development` / `.env.production` in the project root (chosen by
`SPEND_MANAGER_ENV`, git-ignored) → defaults. Copy `.env.example` to start.

| Setting | Default | Purpose |
|---|---|---|
| `SPEND_MANAGER_ENV` | `development` | `development` or `production` |
| `SPEND_MANAGER_DB_PATH` | `<project root>/data/spend_manager.db` | Spend Manager SQLite file. **Production: required**, must not be the default, and must not be inside `~/Library/CloudStorage` (Google Drive, iCloud, Dropbox, OneDrive) — a synced live database can be corrupted |
| `SPEND_MANAGER_BACKUP_DIR` | *(none — backups off)* | Backup folder. **Production: required**; its parent folder must exist (e.g. Google Drive mounted) |
| `SPEND_MANAGER_BACKUP_KEEP` | `30` | Most recent backups kept (plus the newest of every month) |
| `MONEYWELL_STORE_ROOT` | `~/Project.SpendManager/MoneyWell_Data` | Directory holding MoneyWell snapshot folders and `.zip` backups |
| `MONEYWELL_SOURCE_DIR` | `~/Google Drive/My Drive/AppData/MoneyWell` | *(deprecated endpoint)* MoneyWell text exports |
| `OUTPUT_DIR` | `<project root>/data/output` | *(deprecated endpoint)* generated CSV files |

Database and backup paths may not be inside the project folder except under
the git-ignored `data/`. Invalid settings stop the service at startup with a
clear message.

### Production setup (once)

```bash
mkdir -p ~/Project.SpendManager/spend-manager-data/prod
cat > .env.production <<'ENV'
SPEND_MANAGER_ENV=production
SPEND_MANAGER_DB_PATH=~/Project.SpendManager/spend-manager-data/prod/spend_manager.db
SPEND_MANAGER_BACKUP_DIR=~/Google Drive/My Drive/SoftwareDevProjects/SpendManagerBackups
ENV
uv run spend-manager-db migrate --env production        # creates the schema (asks to confirm)
SPEND_MANAGER_ENV=production uv run uvicorn spend_manager.main:app
curl -X POST http://127.0.0.1:8000/imports/moneywell-store \
     -H 'Content-Type: application/json' -d '{"budget_folder": "SampleData_20261003"}'
```
The startup log shows which database is in use, e.g.
`Spend Manager starting: env=production db=…/prod/spend_manager.db backups=…/SpendManagerBackups`.
`pytest` refuses to run when `SPEND_MANAGER_ENV=production`.

### Backups

A backup is a consistent snapshot taken with SQLite's online backup API (never a
copy of the live file), checked with `PRAGMA integrity_check`, gzip-compressed and
written atomically as `spend_manager_<env>_<YYYYMMDDTHHMMSSZ>.db.gz` (UTC), so
Google Drive only ever syncs complete files. If nothing changed since the newest
backup, no new file is written.

Backups are taken automatically **after every successful import**, **when the
service shuts down** (Ctrl-C), and **before production migrations**, and on
demand with `spend-manager-db backup` or `POST /api/backups` (the UI's
"Back up now" button). Edits don't trigger a backup on their own. A failed backup never undoes an import:
the import still returns 201 with `"backup": {"status": "failed"}` and a warning.

Retention: the newest `SPEND_MANAGER_BACKUP_KEEP` backups plus the newest backup
of every calendar month. Only files matching the backup name pattern are deleted.

Restore (stop the service first — restore refuses while it runs):
```bash
uv run spend-manager-db restore spend_manager_production_20261022T143000Z.db.gz --env production
```
The backup is verified before anything changes, the current database is backed
up first, and the file is replaced atomically. Practise a restore occasionally.

### `spend-manager-db`

| Command | Purpose |
|---|---|
| `status [--env E]` | environment, database file, schema version vs required, backup folder, last backup (exit 1 if not up to date) |
| `migrate [--env E] [--yes]` | apply schema migrations (production: backup first, then confirm) |
| `backup [--env E] [--force]` | back up now (`--force` even if unchanged) |
| `restore FILE [--env E] [--yes]` | restore a backup (path or file name in the backup folder; production asks to confirm) |

## Running

```bash
uv run uvicorn spend_manager.main:app --reload
```

```bash
curl -X POST http://127.0.0.1:8000/imports/moneywell-store \
     -H 'Content-Type: application/json' -d '{"budget_folder": "SampleData_20261003"}'

curl http://127.0.0.1:8000/health
# {"status": "ok"}
```

Interactive API docs: <http://127.0.0.1:8000/docs>.

**With the UI**, run two processes: this service (as above; add
`SPEND_MANAGER_ENV=production` for the production database) and, in
`spend-manager-ui`, `npm run dev`. The UI's dev server forwards `/api`,
`/health` and `/imports` to `http://127.0.0.1:8000`, so no CORS setup is needed.

### MoneyWell snapshots

Each MoneyWell import is taken from a **dated snapshot** folder under
`MONEYWELL_STORE_ROOT`, so every import can be traced back to its source:

```
MoneyWell_Data/
  SampleData_YYYYMMDD/           persistentStore (+ -wal, -shm) copied from MoneyWell
  CompareData_YYYYMMDD/          optional: FullSummary_YYYYMMDD.txt (MoneyWell Summary
                                 Report export) used to reconcile category totals
```

Copy the store while MoneyWell is **closed** and always include
`persistentStore-wal` / `-shm` when present.

## Endpoints

### `POST /imports/moneywell-store`

Imports one MoneyWell budget into the Spend Manager database.

**Request body**: `{"budget_folder": "<name>"}` — the name of a folder or
`.zip` backup **directly under** `MONEYWELL_STORE_ROOT` (a single name, not a
path). Both MoneyWell layouts are accepted: `<folder>/data/persistentStore`
(a budget bundle, e.g. `RobBudget@_@<id>@_@<timestamp>`) and
`<folder>/persistentStore`. A zip must contain exactly one `persistentStore`.

**The MoneyWell source is never modified.** The store and its
`persistentStore-wal` / `-shm` files are copied (or extracted) into a temporary
directory, which is what SQLite opens; the WAL is required because recent
MoneyWell changes live only there.

**What is imported**

| MoneyWell | Spend Manager table | Notes |
|---|---|---|
| Account | `account` | Account/routing numbers and balances are **not** imported |
| Bucket | `category` | `income` / `expense`; bucket groups are a future enhancement |
| Tag | `tag` | Keyed by name (MoneyWell tags with the same name merge) |
| Activity (Transaction entity) | `spend_transaction` | Favorites and scheduled transactions are ignored |
| Split children | `transaction_split` | The parent stays in `spend_transaction` with `is_split = 1` and no category |
| Tags on transactions / splits | `transaction_tag` / `transaction_split_tag` | |

**Re-imports are insert-only.** Records are matched by MoneyWell unique id
(`moneywell_uid`; tags by name). Records already in the database are skipped —
never updated or deleted — because Spend Manager is the system of record after
import (edits happen in spend-manager-ui). New MoneyWell records are added.
Consequences:

- Renames, re-categorizations, amount edits, and tags added in MoneyWell after a
  record was imported are **not** carried over.
- If a transaction that was already imported is later **split** in MoneyWell,
  the import is rejected (400) — its split state cannot change on re-import.
- A record deleted in Spend Manager but still in MoneyWell is re-inserted by the
  next import (known limitation).

**One budget per database.** The first import records the MoneyWell budget id;
a store from any other budget is rejected (400).

**All or nothing.** The store is fully validated first (budget id, unique ids,
references, dates, amounts, split totals, sign vs. type, …); the import then
runs in a single database transaction. Any problem → nothing is written.

**Responses**

| Status | When |
|---|---|
| 201 | Import succeeded — body below |
| 400 | Invalid `budget_folder` (not a single name, escapes the root), unusable zip, not a SQLite file, unsupported MoneyWell layout, validation errors (listed in `detail`), budget mismatch, or split conflict |
| 404 | Store root, budget folder/zip, or `persistentStore` not found |
| 422 | Malformed request body |
| 500 | Unexpected I/O or database error |

```json
{
  "moneywell_budget_id": "E31AED8B-793E-4313-A094-C6E2F77CB82D",
  "counts": {
    "accounts": {"inserted": 4, "skipped_existing": 0},
    "categories": {"inserted": 69, "skipped_existing": 0},
    "tags": {"inserted": 4, "skipped_existing": 0},
    "transactions": {"inserted": 3777, "skipped_existing": 0},
    "transaction_splits": {"inserted": 345, "skipped_existing": 0},
    "transaction_tags": {"inserted": 8, "skipped_existing": 0},
    "transaction_split_tags": {"inserted": 0, "skipped_existing": 0}
  },
  "warnings": ["486 non-transaction activities (favorites/scheduled) ignored"],
  "backup": {"status": "created", "file": "spend_manager_production_20261022T143000Z.db.gz"},
  "payee_defaults_applied": 0
}
```

`payee_defaults_applied` counts new lines categorized by their payee's single
default category (see [Payee default categories](#payee-default-categories)).

### Payee default categories

Default categories are stored per **payee key**, the payee text normalized so
that variants of one payee match: lower-cased, `*` and the code after it
removed, digits removed, other punctuation (except `&` and `'`) turned into
spaces, spaces collapsed. `AMAZON PRIME*B94J7` and `Amazon Prime*Q1` are both
`amazon prime`; `PAYPAL *XXXX 1234` is `paypal`. A payee with no letters left
(e.g. `#1234`) is never matched. A payee has no default (no categories), a
**single** default, or **several**.

| Endpoint | Does |
|---|---|
| `GET /api/payee-defaults` | stored payees: `id`, `payee_key`, `display_name`, `category_ids`, `updated_at`, by display name |
| `GET /api/payee-defaults/key?payee=` | `{payee, payee_key, existing_id}` — the key of a name and the entry already stored under it |
| `GET /api/payee-defaults/initialize/preview` | defaults proposed from the transactions, compared with what is stored: `proposals` (status `new` or `changed`, current and proposed `category_ids`, `categorized_line_count`, `has_splits`), `new_count`, `changed_count`, `unchanged_count`. Changes nothing |
| `POST /api/payee-defaults/initialize/apply` | `{payee_keys: [...]}` (1–5000): apply the proposals of these keys, recomputed on the server. Returns `{added, replaced, skipped}` |
| `POST /api/payee-defaults` | add a payee: `{display_name, category_ids}`. `400` if its key is empty or already stored |
| `PUT /api/payee-defaults/{id}` | replace its `category_ids` (`[]` = no default) |
| `DELETE /api/payee-defaults/{id}` | delete the entry |

**Initialization rules.** Lines are grouped by payee key (splits count under
their transaction's payee). Hidden categories are ignored, and a payee needs at
least **3** categorized lines. A payee with any split transaction gets the
**union** of its categories; any other payee gets its **most common**
category (a tie goes to the one used most recently). The display name is the
payee spelling used by the most transactions. Entries without a proposal
(e.g. added by hand) are never touched.

**On import.** A new, non-split transaction that MoneyWell left uncategorized
(or whose MoneyWell category was deleted in Spend Manager) gets its payee's
default when the payee has exactly **one** default. Categorized lines, split
transactions and lines already in the database are never changed, and imports
never create or change payee defaults.

Category ids must exist and may not be hidden (an entry keeps a category
that was hidden later, and it still applies). Deleting a category removes it
from every payee. Changes are not recorded in the edit history.

### Bulk categorize by payee

Categorizes the uncategorized transactions of **one** payee. A transaction is
*covered* when it matches the whole filter (on every page), is not split and
has no category. Which update a payee gets depends on its **split share**, its
split transactions divided by all its transactions, ignoring the filter: from
**10%** on it is `split`, otherwise `single_category`.

| Endpoint | Does |
|---|---|
| `GET /api/payees` | the payees found in transactions: `payee_key`, `display_name` (the stored payee's name, else the most used spelling), `transaction_count`, by name |
| `GET /api/payee-bulk?payee_key=…&<filter>` | `kind`, `default_category_ids`, `covered` (each `transaction_id` with its 0-based `position` in the filtered list) and `covered_token`. Exactly one `payee_key`, else `422`; unknown payee `404` |
| `POST /api/payee-bulk/categorize` | `{filter, category_id, covered_token, save_as_default}`: set the category on **all** covered transactions. `409` if they changed since the token was read; `400` for a `split` payee |
| `POST /api/payee-bulk/save-transactions` | `{items: [{transaction_id, edit}]}` (1–200; `edit` as in `PUT /api/transactions/{id}`): categorize or split several uncategorized transactions. `409` with `transaction_ids` if any changed or is no longer uncategorized |

Each `POST` saves everything or nothing, as one change set with one undo.
`save_as_default` also makes the category the payee's **only** default,
replacing any others; undo does not restore them.

### `POST /imports/{year}/{month}` *(deprecated)*

Imports one month's MoneyWell **text export** (`RobBudget_{year}{month}_Details.txt`
in `MONEYWELL_SOURCE_DIR`) and writes `transactions_{year}{month}.csv` to
`OUTPUT_DIR`, overwriting any prior file for that month. Use
`POST /imports/moneywell-store` instead.

- `year` — 4 digits (e.g. `2025`); `month` — 2 digits, `01`–`12`
- **Output CSV columns**: `Month, Category, Payee, Memo, Date, Type, Amount, Currency`
  (`Date` ISO `YYYY-MM-DD`; `Month` `YYYY-MM` from the request; `Amount` 2 dp)
- **Responses**: 201 `{"output_file": "<path>"}` · 404 no source file · 422 bad
  `year`/`month` · 400 not a valid MoneyWell export · 500 unexpected I/O error

The export is tab-delimited (`Payee, Memo, Date, Type, Reference, Amount,
Currency`); each category's transactions are followed by a summary row (empty
`Date` and `Type`) holding the category label and subtotal, and the file ends
with a `Report Total` row. Subtotal mismatches are logged as warnings.

### Read API (for spend-manager-ui)

All read endpoints open the database **read-only**: they never create the
file, never migrate and never write. A missing database or a schema that does
not match the code (in either environment) returns `500`
`{"detail": "Internal server error"}` and is logged; `GET /health/db` gives
the reason. Money is integer cents (`*_cents`), dates `YYYY-MM-DD`, months
`YYYY-MM`.

| Endpoint | Returns |
|---|---|
| `GET /api/accounts` | `[{id, name, type, is_hidden}]` |
| `GET /api/categories` | `[{id, name, type: income\|expense, is_hidden}]` |
| `GET /api/transactions` | `TransactionPage` (one page of transactions with splits and a line summary) |
| `GET /api/transactions/export.csv` | every matching line as CSV (no paging) |
| `GET /api/reports/spending-by-category?year=Y[&month=M]` or `?range=all` | expense spending per category for a month, a year or the whole history |
| `GET /api/reports/category-by-month?year=Y`, `?range=last12[&end=YYYY-MM]` or `?range=all` | expense spending per category and month (exactly one of `year` and `range`) |
| `GET /api/moneywell-snapshots` | `[{name, kind: folder\|zip, snapshot_date}]`, newest first; `404` if `MONEYWELL_STORE_ROOT` is missing |

**Lines.** Filtering works on *lines*: a non-split transaction is one line,
each split of a split transaction is one line (the `category_line` view).
`/api/transactions` and the CSV take the same filter parameters:

| Parameter | Meaning |
|---|---|
| `date_from`, `date_to` | inclusive date range (each optional; `date_from` ≤ `date_to`) |
| `account_id` (repeat) | any of these accounts |
| `category_id` (repeat) | any of these categories (split lines use the split's category) |
| `payee_key` (repeat) | any of these payees, by normalized key from `GET /api/payees` (splits use their transaction's payee) |
| `uncategorized=true` | also lines with no category (OR with `category_id`) |
| `include_transfers=true` | include **Transfer** lines (hidden by default) |
| `q` | case-insensitive text in payee, transaction memo or split memo (≤ 100 characters; `%` and `_` are literal) |
| `page`, `page_size` | list only: page ≥ 1, size 1–200 (default 50) |

A transaction is listed when **any** of its lines matches, newest first
(`date`, then `id`, descending). A split transaction comes with **all** its
splits, each flagged `matches`. `matching_line_count` and
`matching_total_cents` count only matching lines, so a report value and the
summary of its drill-down list are always equal. Invalid parameters → `422`.

**Transfers.** A line is a transfer when its category is named `Transfer`
(any letter case). Transfer lines are hidden from the list unless
`include_transfers=true` and are always excluded from the reports. No flag is
stored: rename a category to or from `Transfer` (Categories & Tags page in
spend-manager-ui, or `PATCH /api/categories/{id}`) to change it.

**Reports.** Spending = −sum of line amounts over expense-category and
uncategorized lines (income categories and transfers excluded), so refunds
reduce it and a row can be negative. Rows are ordered by spending, highest
first; the `Uncategorized` row (`category_id: null`) is always last.
`range=last12` is the current month (or the `end` month, `YYYY-MM`) and the
11 before it. `range=all` runs from the month of the first transaction to the
current month, or to the month of the last transaction if that is later; with
no transactions it is the current month. Category-by-month rows carry
`line_counts` per month and the report carries `column_line_counts`, so a
month with no lines can be told from one whose lines net to zero. Month and
year outside 1–12 / 1900–2100, `month` without `year`, both or neither of
`year` and `range`, or `end` without `range=last12` → `422`.

**CSV.** Columns `date, account, payee, type, category, memo, amount,
transaction_id, split_id, is_transfer`; `memo` is the split memo for split
lines; `amount` is dollars with two decimals (`-12.30`). Text cells starting
with `=`, `+`, `-`, `@`, tab or CR get a leading `'` so spreadsheets do not run
them as formulas. The file is named
`transactions_<date_from|all>_<date_to|all>.csv`.

```bash
curl 'http://127.0.0.1:8000/api/transactions?date_from=2026-08-01&date_to=2026-08-31&category_id=12&uncategorized=true'
curl 'http://127.0.0.1:8000/api/reports/category-by-month?range=last12'
curl 'http://127.0.0.1:8000/api/reports/category-by-month?range=last12&end=2026-03'
curl 'http://127.0.0.1:8000/api/reports/spending-by-category?range=all'
curl -OJ 'http://127.0.0.1:8000/api/transactions/export.csv?q=costco'
```

### Write API (for spend-manager-ui)

Writes use a writable connection but, like reads, never create the database
file and never migrate (in either environment): a database older than the
code returns `500` and `/health/db` says `schema_outdated`. Each request is
one SQLite transaction (`BEGIN IMMEDIATE`); any error rolls it back.

| Endpoint | Does |
|---|---|
| `PUT /api/transactions/{id}` | save a row: `payee`, `memo`, `category_id`, `tag_ids`, `new_tag_names`, `is_split` and the **complete** split list (`id` = update, no `id` = create, missing = delete), with `expected_version`. Returns `{change_set_id, transaction}` (`change_set_id` null if nothing changed) |
| `POST /api/lines/categorize` | set one category (or null) on up to 200 lines: `{category_id, lines: [{transaction_id, split_id?, expected_version}]}` |
| `POST /api/change-sets/{id}/undo` | undo a row save or bulk categorize |
| `GET /api/transactions/{id}/history` | edit history of a transaction and its splits, newest first |
| `POST /api/categories`, `PATCH /api/categories/{id}`, `DELETE /api/categories/{id}` | create (`name`, `type`), rename / hide, delete (only when no line uses it) |
| `GET /api/tags`, `POST /api/tags`, `PATCH /api/tags/{id}`, `DELETE /api/tags/{id}` | list (with `line_count`), create, rename, delete (removes its links) |
| `POST /api/backups` | back up now: `{status: created\|skipped_unchanged\|failed\|disabled, file, detail}` (a failed backup is reported in the body, still `200`) |

Reads now also return `version`, `updated_at` and `tags` on transactions,
`tags` on splits, and `line_count` on categories.

**Rules.** Payee ≤ 200 and memo ≤ 500 characters (trimmed, empty = null).
A split transaction has no category of its own and at least one split; split
amounts are non-zero signed cents that **sum exactly to the transaction
amount**. A new split takes the sign of the transaction type (deposit +,
withdrawal/check −); an existing split keeps its sign (MoneyWell allows a
refund line inside a withdrawal). An ordinary transaction can be turned into
a split one, not back. Hidden categories may be assigned. Category names are
unique per type and tag names unique (both ignoring case). Errors: `400`
business rule, `404` unknown id, `409` conflict, `422` malformed input, all
`{"detail": "..."}`.

**Versions and conflicts.** Every transaction has a `version`; any change to
it, its splits or its tags increases it. Send it back as `expected_version`;
if someone (another tab) changed the row meanwhile, the save is refused with
`409` and `transaction_ids`.

**History and undo.** Every change is a *change set* (`row_edit`,
`bulk_categorize`, `undo`, `category`, `tag`) with one `edit_history` row per
changed field, split, or tag link (old and new values as JSON). Row saves and
bulk categorize can be undone once, as long as the affected transactions
haven't changed since (`409` otherwise); category and tag changes can't.

**Re-import after edits.** Imports never overwrite edits. Deleting a split or
a category that came from MoneyWell records its MoneyWell id in
`ignored_moneywell_id`; later imports skip it instead of failing with a split
conflict or adding the category back (new lines that reference a deleted
category import uncategorized, with a warning). Tags are matched by name and
are **not** protected: a tag renamed or deleted in Spend Manager comes back
(empty) if MoneyWell still has it.

```bash
curl -X PUT http://127.0.0.1:8000/api/transactions/42 -H 'Content-Type: application/json' \
  -d '{"expected_version": 1, "payee": "COSTCO", "memo": null, "category_id": 12,
       "tag_ids": [], "is_split": false, "splits": []}'
curl -X POST http://127.0.0.1:8000/api/change-sets/7/undo
curl -X POST http://127.0.0.1:8000/api/backups
```

### `GET /health`

Returns `{"status": "ok", "env": "development"}`.

### `GET /health/db`

Opens the database read-only and returns `200` with `env`, `database` (file
name), `schema_version`, `required_schema_version`, `last_backup_at` and
`last_backup_file`; `503` with `"status": "error"` and `reason`
(`missing`, `unreadable`, `schema_outdated`, `schema_newer`) otherwise.

## Spend Manager database

Schema version 4 (`src/spend_manager/db/schema.py`), created or upgraded automatically on
the first import in development and tracked in `schema_version`; later changes are added as new
migrations. Tables: `account`, `category`, `tag`, `spend_transaction`,
`transaction_split`, `transaction_tag`, `transaction_split_tag`,
`import_metadata` (bound MoneyWell budget id, first/last import time), and
since v3 `change_set`, `edit_history` and `ignored_moneywell_id`
(`spend_transaction.version` / `updated_at`, `transaction_split.updated_at`),
and since v4 `payee_default` and `payee_default_category`.

**Upgrading to v4 (payee default categories).** Same steps as below: with the
service stopped, run `uv run spend-manager-db migrate --env production`
(backs up first) and check `status` shows `schema 4 of 4`. A development
database is migrated by `spend-manager-db migrate` or by the next import. No
existing row changes; there are no payee defaults until you initialize them.

**Upgrading to v3 (v0.4.0).** The service never migrates by itself, and reads
and writes refuse a v2 database. With the service stopped:

```bash
uv run spend-manager-db migrate --env production   # backs up first, asks to confirm
uv run spend-manager-db status --env production    # schema 3 of 3
uv run spend-manager-db migrate                     # development database
```
Then start the service and check `GET /health/db` (`"status": "ok"`). Existing
rows get `version = 1`; nothing else changes.

Every table has its own `id INTEGER PRIMARY KEY`; imported rows also carry
`moneywell_uid` (nullable, unique) so rows created later in the UI can coexist.

**Money** is stored as signed **integer cents** (`amount_cents`), converted from
MoneyWell's floating-point amounts exactly (e.g. `-31.089999999999996` → `-3109`).

**Sign convention and refunds**

- `amount_cents` is authoritative for direction: money **in** is positive,
  money **out** is negative. `type` (`deposit` / `withdrawal` / `check`) must
  agree with the sign — imports with a mismatch are rejected.
- A **refund** is not a separate type: it is a positive amount (a `deposit`, or
  a positive split) in an `expense` category. Partial refunds inside a split
  work the same way.
- Net spending for an expense category = −Σ `amount_cents` over
  `spend_transaction` rows with `is_split = 0` plus `transaction_split` rows in
  that category (never the split parent). Refunds therefore reduce spending.
  Note that not every positive amount in an expense category is a refund
  (e.g. card payments categorized as "Transfer").

**Reporting view `category_line`** (read-only, schema v2) — one row per
categorizable line: every non-split transaction plus every split row, never a
split parent. Columns: `spend_transaction_id`, `transaction_split_id` (NULL for
non-split rows), `date`, `account_id`, `category_id` (NULL = no bucket), `payee`,
`memo`, `amount_cents`, `amount` (dollars, for display).

Category totals that reconcile to the cent with a MoneyWell Summary Report:

```sql
SELECT COALESCE(c.name, '(no bucket)')             AS category,
       printf('%.2f', SUM(l.amount_cents) / 100.0) AS amount
FROM category_line l LEFT JOIN category c ON c.id = l.category_id
WHERE l.date >= '2026-01-01' AND l.date < '2027-01-01'   -- optional date range
GROUP BY 1 ORDER BY 1;
```

Aggregate `amount_cents` and divide by `100.0` once at the end: `/ 100` is
integer division in SQLite (drops the cents), and summing the per-row
`amount` adds floating-point values.

## Development

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest              # runs with coverage (see pyproject.toml)
```

Tests never use real financial data from the repo:

- `tests/moneywell_fixture.py` builds a small synthetic, Core-Data-shaped
  MoneyWell store (optionally with all data only in the WAL) for the store
  import tests; `tests/fixtures/synthetic_202501.txt` is a synthetic text export.
- `tests/read_fixture.py` / `tests/write_fixture.py` build small synthetic
  Spend Manager databases for the read and write API tests.
- `tests/test_real_moneywell_store.py` imports the **newest**
  `SampleData_YYYYMMDD` snapshot under `MONEYWELL_STORE_ROOT` into a temporary
  database, checks counts derived from the snapshot itself, and — when a
  same-dated `CompareData_YYYYMMDD/FullSummary_*.txt` exists — reconciles every
  category total and the report total to the cent. `tests/test_real_sample.py`
  parses the real text export. Both are skipped when that data is absent.

## Out of scope

Creating or deleting transactions, editing date / account / type / amount
of a transaction, turning a split transaction back into an ordinary one,
undo of category and tag changes, income reports, pattern-based payee rules, bucket groups, multiple budgets per database, updating or deleting imported
records via re-import, authentication, Docker/deployment, a cloud-hosted
database, encrypted or scheduled backups.
