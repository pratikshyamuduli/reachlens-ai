"""Validated input types and exact arithmetic shared by the core modules."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from fractions import Fraction
from typing import Any


class DatasetError(ValueError):
    """An input is missing, malformed, or ambiguous."""


OPERATORS = {
    "<=": lambda a, b: a <= b,
    ">=": lambda a, b: a >= b,
    "<": lambda a, b: a < b,
    ">": lambda a, b: a > b,
    "==": lambda a, b: a == b,
    "=": lambda a, b: a == b,
}
OBJECTIVES = {"cost_per_outcome", "max_confirmed_outcomes", "net_value"}
CENT = Decimal("0.01")


def decimal_value(value: Any, name: str, *, optional: bool = False) -> Decimal | None:
    if optional and (value is None or value == ""):
        return None
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            raise InvalidOperation
        return result
    except (InvalidOperation, ValueError) as exc:
        raise DatasetError(f"{name} must be a finite decimal: {value!r}") from exc


def iso_date(value: str) -> str:
    try:
        parsed = date.fromisoformat(value)
    except (ValueError, TypeError) as exc:
        raise DatasetError(f"Expected an ISO calendar date, got {value!r}") from exc
    if parsed.isoformat() != value:
        raise DatasetError(f"Expected YYYY-MM-DD, got {value!r}")
    return value


def money_floor(value: Decimal | Fraction) -> Decimal:
    if isinstance(value, Fraction):
        # Integer arithmetic avoids rounding up a cap just below a whole cent.
        cents = value.numerator * 100 // value.denominator
        return Decimal(cents) / 100
    return value.quantize(CENT, rounding=ROUND_DOWN)


def number(value: Decimal | Fraction | int | None, places: int = 2) -> int | float | None:
    """Round for display only; decisions always use unrounded quantities."""
    if value is None:
        return None
    if isinstance(value, Fraction):
        value = Decimal(value.numerator) / Decimal(value.denominator)
    value = Decimal(value).quantize(Decimal(1).scaleb(-places))
    return int(value) if value == value.to_integral_value() else float(value)


@dataclass(frozen=True, slots=True)
class MarketingRequest:
    case_id: str
    campaign_id: str
    question: str
    as_of: str
    decision_deadline: str
    budget_usd: Decimal
    objective: str
    success_event: str
    outcome_value_usd: Decimal | None
    incentive_cost_usd: Decimal | None
    secondary_metric: str
    secondary_operator: str
    secondary_limit_pct: Decimal

    @classmethod
    def from_row(cls, row: dict[str, str]) -> "MarketingRequest":
        missing = set(cls.__dataclass_fields__) - row.keys()
        if missing:
            raise DatasetError(f"Request columns missing: {sorted(missing)}")
        values: dict[str, Any] = {key: row[key] for key in cls.__dataclass_fields__}
        for key in ("outcome_value_usd", "incentive_cost_usd"):
            values[key] = decimal_value(row[key], key, optional=True)
        for key in ("budget_usd", "secondary_limit_pct"):
            values[key] = decimal_value(row[key], key)
        for key in ("as_of", "decision_deadline"):
            values[key] = iso_date(row[key])
        if values["objective"] not in OBJECTIVES:
            raise DatasetError(f"Unsupported objective: {values['objective']}")
        if values["secondary_operator"] not in OPERATORS:
            raise DatasetError(f"Unsupported secondary operator: {values['secondary_operator']}")
        if values["budget_usd"] < 0 or values["budget_usd"] != money_floor(values["budget_usd"]):
            raise DatasetError("budget_usd must be nonnegative whole cents")
        if not 0 <= values["secondary_limit_pct"] <= 100:
            raise DatasetError("secondary_limit_pct must be between 0 and 100")
        if values["incentive_cost_usd"] is not None and values["incentive_cost_usd"] < 0:
            raise DatasetError("incentive_cost_usd cannot be negative")
        if values["decision_deadline"] < values["as_of"]:
            raise DatasetError("decision_deadline precedes as_of")
        if any(not values[key] for key in ("case_id", "campaign_id", "question", "success_event", "secondary_metric")):
            raise DatasetError("Request identifiers, question, and metric names cannot be empty")
        return cls(**values)
