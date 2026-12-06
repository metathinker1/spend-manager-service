"""``GET /api/reports/spending-by-category`` and ``GET /api/reports/category-by-month`` (BR-3)."""

from __future__ import annotations

import datetime as dt
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from fastapi.exceptions import RequestValidationError

from spend_manager.api.deps import ReadConnection
from spend_manager.api.models import CategoryByMonthReport, Period, SpendingByCategoryReport
from spend_manager.services.reports import (
    all_time,
    category_by_month,
    last_12_months,
    resolve_period,
    spending_by_category,
)

router = APIRouter(prefix="/api/reports", tags=["read"])

OptionalYear = Annotated[int | None, Query(ge=1900, le=2100)]


def today() -> dt.date:
    # Module-level so tests can fix "today" for range=last12 and range=all.
    return dt.date.today()


def _invalid(name: str, msg: str, value: object = None) -> RequestValidationError:
    return RequestValidationError(
        [{"type": "value_error", "loc": ("query", name), "msg": msg, "input": value}]
    )


def _require_one(year: int | None, range: str | None) -> None:
    if (year is None) == (range is None):
        raise _invalid("year" if year is None else "range", "give exactly one of year and range")


def _parse_month(value: str) -> dt.date:
    """``YYYY-MM`` (year 1900–2100) → the first day of that month."""
    try:
        year, month = value.split("-")
        if len(year) != 4 or len(month) != 2:
            raise ValueError(value)
        parsed = dt.date(int(year), int(month), 1)
    except ValueError:
        raise _invalid("end", "end must be a month as YYYY-MM", value) from None
    if not 1900 <= parsed.year <= 2100:
        raise _invalid("end", "end must be between 1900-01 and 2100-12", value)
    return parsed


@router.get("/spending-by-category", response_model=SpendingByCategoryReport)
def get_spending_by_category(
    conn: ReadConnection,
    year: OptionalYear = None,
    month: Annotated[int | None, Query(ge=1, le=12, description="Omit for the whole year.")] = None,
    range: Annotated[  # shadows the builtin; the query parameter is named "range"
        Literal["all"] | None, Query(description="all: the whole transaction history.")
    ] = None,
) -> SpendingByCategoryReport:
    """Expense spending per category for a month, a calendar year or the whole history.

    Exactly one of ``year`` and ``range`` must be given; ``month`` needs ``year``.
    """
    _require_one(year, range)
    if year is None:
        if month is not None:
            raise _invalid("month", "month needs year", month)
        return spending_by_category(conn, all_time(conn, today()))
    return spending_by_category(conn, resolve_period(year, month))


@router.get("/category-by-month", response_model=CategoryByMonthReport)
def get_category_by_month(
    conn: ReadConnection,
    year: OptionalYear = None,
    range: Annotated[
        Literal["last12", "all"] | None,
        Query(
            description="last12: this month (or ``end``) and the 11 before; "
            "all: the whole transaction history."
        ),
    ] = None,
    end: Annotated[
        str | None,
        Query(description="With range=last12: the last month, YYYY-MM. Default: this month."),
    ] = None,
) -> CategoryByMonthReport:
    """Expense spending per category and month, for a calendar year, 12 months or all history.

    Exactly one of ``year`` and ``range`` must be given; ``end`` only with ``range=last12``.
    """
    _require_one(year, range)
    if end is not None and range != "last12":
        raise _invalid("end", "end needs range=last12", end)
    return category_by_month(conn, _matrix_period(conn, year, range, end))


def _matrix_period(
    conn: sqlite3.Connection, year: int | None, range: str | None, end: str | None
) -> Period:
    if year is not None:
        return resolve_period(year)
    if range == "all":
        return all_time(conn, today())
    return last_12_months(_parse_month(end) if end is not None else today())
