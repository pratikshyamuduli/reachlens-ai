"""Cohort-aligned outcome and secondary metrics, with explicit uncertainty."""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Any

from .models import MarketingRequest, OPERATORS, number


def combined_status(statuses: list[str]) -> str:
    if not statuses:
        return "unavailable"
    if all(status == "confirmed" for status in statuses):
        return "confirmed"
    if "confirmed" in statuses or "partial_window" in statuses:
        return "partial_window"
    return "pending" if "pending" in statuses else "unavailable"


def assignment_warning(rows):
    methods = " ".join(row["assignment_method"].lower() for row in rows)
    return (len({row["delivery_id"] for row in rows}) != len(rows)
            or any(term in methods for term in ("repeat shoppers", "unlinked roster",
                "cannot clear household overlap", "automatic audience expansion",
                "duplicate qualifying", "duplicated qualifying", "overlapping households")))


def nonadditive(ids, assignments):
    """Reject sums, not individual reports. Attribution alone does not invalidate transactions."""
    if len(ids) < 2:
        return False
    designs = {}
    for row in assignments:
        designs.setdefault(row["comparison_id"], []).append(row)
    for rows in designs.values():
        if len(ids.intersection(r["delivery_id"] for r in rows)) < 2:
            continue
        audit = " ".join(r["assignment_method"].lower() for r in rows)
        if any(x in audit for x in ("duplicate qualifying", "duplicated qualifying",
                                    "unlinked roster", "automatic audience expansion")):
            return True
        if any(x in audit for x in ("repeat shoppers", "cannot clear household overlap", "overlapping households")):
            if not any(x in audit for x in ("distinct eligible keys across the entire experiment",
                                            "counted each eligible event once", "independently verified transactions")):
                return True
    return False


def outcome_status(row: dict | None, as_of: str | None = None) -> str:
    if row is None:
        return "unavailable"
    if row["count"] is None:
        return "pending"
    definition = (row.get("measurement_definition") or "").lower()
    if as_of and (row.get("settles_on") or "") > as_of and "confirmed early" not in definition:
        return "partial_window"
    if any(marker in definition for marker in ("partial export", "final day is incomplete", "provisional")):
        return "partial_window"
    return "confirmed"


@dataclass(frozen=True)
class Performance:
    spend: Decimal
    outcomes: int | None
    primary_value: Decimal | Fraction | int | None
    primary_status: str
    secondary_rate: Fraction | None
    secondary_status: str
    numerator: int | None
    denominator: int | None
    window_days: int | None
    meets_limit: bool | None
    source_ids: tuple[str, ...]
    deliveries: tuple[dict, ...]
    warnings: tuple[str, ...]

    @property
    def yield_per_dollar(self) -> Fraction | None:
        if self.outcomes is None or self.spend <= 0:
            return None
        return Fraction(self.outcomes) / Fraction(self.spend)

    @property
    def cost_per_outcome(self) -> Fraction | None:
        if self.outcomes is None or self.outcomes == 0:
            return None
        return Fraction(self.spend) / self.outcomes

    def public(self, request: MarketingRequest) -> dict:
        unit = {"net_value": "USD", "cost_per_outcome": "USD", "max_confirmed_outcomes": "count"}[request.objective]
        return {
            "spend_usd": number(self.spend), "qualifying_outcomes": self.outcomes,
            "cost_per_outcome_usd": number(self.cost_per_outcome),
            "primary": {"name": request.objective, "unit": unit,
                        "value": number(self.primary_value), "status": self.primary_status},
            "secondary": {"name": request.secondary_metric, "unit": "percent",
                          "value": number(self.secondary_rate), "status": self.secondary_status,
                          "numerator": self.numerator, "denominator": self.denominator,
                          "window_days": self.window_days, "operator": request.secondary_operator,
                          "limit": number(request.secondary_limit_pct), "meets_limit": self.meets_limit},
            "delivery_metrics": list(self.deliveries), "source_ids": list(self.source_ids),
            "warnings": list(self.warnings),
        }


def calculate_performance(
    request: MarketingRequest, deliveries: list[dict], outcomes: list[dict], secondary: list[dict],
    *, assignments=(),
) -> Performance:
    """Sum distinct delivery cohorts, not snapshots or unrelated funnel events.

    Inputs must already be version-selected by the retrieval layer. This function
    refuses duplicate delivery/report keys to prevent accidental many-to-many joins.
    A missing/pending cohort prevents an aggregate from posing as fully confirmed.
    """
    ids = [row["delivery_id"] for row in deliveries]
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate delivery in metric cohort")
    outcome_map = {row["delivery_id"]: row for row in outcomes
                   if row["event"] == request.success_event and row["stage"] == "outcome"}
    relevant_outcomes = [row for row in outcomes if row["event"] == request.success_event and row["stage"] == "outcome"]
    if len(outcome_map) != len(relevant_outcomes):
        raise ValueError("Outcome snapshots must be selected before calculating metrics")
    relevant_secondary = [row for row in secondary if row["metric"] == request.secondary_metric]
    secondary_map = {row["delivery_id"]: row for row in relevant_secondary}
    if len(secondary_map) != len(relevant_secondary):
        raise ValueError("Secondary snapshots must be selected before calculating metrics")
    spend = sum((Decimal(str(row["spend_usd"])) for row in deliveries), Decimal(0))
    source_ids, details, primary_statuses, secondary_statuses = [], [], [], []
    confirmed_counts, nums, denoms, windows, warnings = [], [], [], set(), []
    for delivery in deliveries:
        if delivery["delivery_date"] > request.as_of:
            raise ValueError("Delivery is after as_of")
        delivery_id = delivery["delivery_id"]
        out, sec = outcome_map.get(delivery_id), secondary_map.get(delivery_id)
        for row in (out, sec):
            if row and row["reported_on"] > request.as_of:
                raise ValueError("Report is after as_of")
        out_status = outcome_status(out, request.as_of)
        sec_status = "unavailable"
        if sec:
            if sec["numerator"] is None:
                sec_status = "pending"
            elif (sec.get("settles_on") or "") > request.as_of:
                sec_status = "partial_window"
            elif sec["denominator"] is not None and sec["denominator"] > 0:
                sec_status = "confirmed"
        primary_statuses.append(out_status)
        secondary_statuses.append(sec_status)
        if out_status == "confirmed":
            confirmed_counts.append(out["count"])
        if sec_status == "confirmed":
            nums.append(sec["numerator"])
            denoms.append(sec["denominator"])
            windows.add(sec["window_days"])
        source_ids.append(delivery_id)
        source_ids.extend(row["report_id"] for row in (out, sec) if row)
        details.append({
            "delivery_id": delivery_id, "spend_usd": number(Decimal(str(delivery["spend_usd"]))),
            "outcome_report_id": out["report_id"] if out else None,
            "qualifying_outcomes": out["count"] if out else None,
            "outcome_status": out_status,
            "measurement_definition": out.get("measurement_definition") if out else None,
            "secondary_report_id": sec["report_id"] if sec else None,
            "secondary_status": sec_status,
            "outcome_settles_on": out.get("settles_on") if out else None,
            "secondary_settles_on": sec.get("settles_on") if sec else None,
        })
    primary_status = combined_status(primary_statuses)
    secondary_status = combined_status(secondary_statuses)
    if nonadditive(set(ids), assignments):
        primary_status = secondary_status = "unavailable"
        warnings.append("Assignment evidence cannot establish additive qualifying cohorts. Review deliveries separately.")
    count = sum(confirmed_counts) if primary_status == "confirmed" else None
    numerator = sum(nums) if secondary_status == "confirmed" else None
    denominator = sum(denoms) if secondary_status == "confirmed" else None
    if len(windows) > 1:
        secondary_status = "partial_window"
        numerator = denominator = None
        warnings.append("Different secondary observation windows cannot be pooled automatically.")
    rate = Fraction(numerator * 100, denominator) if denominator else None
    meets_limit = OPERATORS[request.secondary_operator](rate, Fraction(request.secondary_limit_pct)) if rate is not None else None
    primary: Decimal | Fraction | int | None = None
    if count is not None:
        if request.objective == "cost_per_outcome":
            primary = Fraction(spend) / count if count > 0 else None
            if primary is None:
                primary_status = "unavailable"
        elif request.objective == "max_confirmed_outcomes":
            primary = count
        elif request.outcome_value_usd is not None:
            value = request.outcome_value_usd - (request.incentive_cost_usd or Decimal(0))
            primary = value * count - spend
        else:
            primary_status = "unavailable"
            warnings.append("Net value requires verified per-outcome contribution terms; no value was inferred from free text.")
    return Performance(spend, count, primary, primary_status, rate, secondary_status, numerator,
                       denominator, next(iter(windows)) if len(windows) == 1 else None,
                       meets_limit, tuple(source_ids), tuple(details), tuple(warnings))
