"""Decode explicit booking terms from the request and cutoff-selected evidence."""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
import re

from .models import DatasetError, MarketingRequest, iso_date, number


MONEY = r"(\d+(?:\.\d{1,2})?)"
INDIVISIBLE = {"per_ad_contribution", "full_reservation", "fixed_block"}


def policy_for(request: MarketingRequest) -> str:
    text = request.question.lower()
    if "full-budget alternatives" in text:
        return "full_reservation"
    if "no partial blocks" in text or "one complete block" in text:
        return "fixed_block"
    if "fixed booking options" in text or "bundle overlaps" in text:
        return "fixed_rollout"
    if "worst-case rate" in text:
        return "bounded_audit"
    if request.objective == "net_value" and (
        request.outcome_value_usd is None or "signed contribution terms" in text
    ):
        return "per_ad_contribution"
    return "divisible"


def unrecognized_booking(request, limits):
    """A signed whole price cannot silently become an ordinary divisible cap."""
    if policy_for(request) != "divisible":
        return False
    text = " ".join([request.question, *(x.get("reason") or "" for x in limits)])
    return bool(re.search(r"indivisible booking|full block price|no partial placement|"
                          r"finance terms for this full|whole (?:block|reservation) only|"
                          r"reservations? (?:are |is )?full[- ]budget|non[- ]divisible booking", text, re.I))


def signed_units(request: MarketingRequest) -> dict[str, dict]:
    """One dated product schedule, inclusive of returns and offer credits."""
    text = request.question
    blocks = re.findall(r"one more \$" + MONEY + r" block\b", text, re.I)
    terms = re.findall(
        r"signed contribution terms published and effective on (\d{4}-\d{2}-\d{2}) are \$"
        + MONEY + r" per qualifying unit for (ad_\w+) and \$" + MONEY
        + r"(?: per qualifying unit)? for (ad_\w+)\. These amounts already reflect returns and offer credits\.",
        text, re.I,
    )
    if (len(terms) != 1 or len(blocks) != 1 or Decimal(blocks[0]) != request.budget_usd
            or text.lower().count("signed contribution terms") != 1):
        return {}
    effective, first, ad_a, second, ad_b = terms[0]
    try:
        if iso_date(effective) > request.as_of or ad_a == ad_b:
            return {}
    except DatasetError:
        return {}
    return {
        ad: {"unit_value": Decimal(value), "effective_on": effective, "source_id": request.case_id}
        for ad, value in ((ad_a, first), (ad_b, second))
    }


@dataclass(frozen=True)
class Quote:
    price: Decimal
    contribution: Decimal | None
    incentive: Decimal | None
    source_id: str

    def project(self, spend: Decimal, outcomes: int) -> tuple[int, Decimal | None]:
        # Perform the only floor operation before computing contribution.
        count = Fraction(self.price) * outcomes // Fraction(spend)
        net = None
        if self.contribution is not None:
            net = count * (self.contribution - self.incentive) - self.price
        return count, net


def signed_quote(request: MarketingRequest, limit: dict | None) -> Quote | None:
    """A cap alone is never evidence of a signed price or a unit value."""
    if (not limit or limit["max_spend_usd"] is None or limit["reported_on"] > request.as_of
            or limit["effective_on"] > request.as_of):
        return None
    reason = (limit.get("reason") or "").strip()
    policy = policy_for(request)
    value = incentive = None
    if policy == "full_reservation" and request.objective == "net_value":
        match = re.fullmatch(
            r"Signed account finance terms for this full \$" + MONEY + r" booking\. Contribution is \$"
            + MONEY + r" per qualifying order, after merchandise and fulfillment costs and before "
            r"the per-order incentive\. Use these terms for this reservation only\.", reason, re.I)
        if not match or Decimal(match[1]) != request.budget_usd or request.incentive_cost_usd is None:
            return None
        value, incentive = Decimal(match[2]), request.incentive_cost_usd
    elif policy == "fixed_block" and request.objective == "max_confirmed_outcomes":
        match = re.fullmatch(
            r"Newsletter block[.] Fixed fee [$]" + MONEY + r"[.] Reserve the full placement[.]", reason)
        if not match:
            return None
    else:
        return None
    price = Decimal(match[1])
    if price <= 0 or price != Decimal(str(limit["max_spend_usd"])):
        return None
    return Quote(price, value, incentive, limit["limit_id"])


def minimum_outcomes(request: MarketingRequest) -> int:
    match = re.search(r"require at least (\d+) confirmed outcomes", request.question, re.I)
    return int(match[1]) if match else 0


def live_audit(request: MarketingRequest, reports: list[dict], ids: set[str]) -> dict | None:
    if "require zero live-mode misroutes" not in request.question.lower():
        return None
    rows = [r for r in reports if r["delivery_id"] in ids and r["metric"] == "live_mode_misrouting_rate"]
    ready = (bool(ids) and len(rows) == len(ids) and {r["delivery_id"] for r in rows} == ids
             and all(r["numerator"] is not None and (r["denominator"] or 0) > 0
                       and (r.get("settles_on") or "") <= request.as_of for r in rows))
    return {"source_ids": [r["report_id"] for r in rows], "required_misroutes": 0,
            "misroutes": sum(r["numerator"] for r in rows) if ready else None,
            "passes": ready and all(r["numerator"] == 0 for r in rows)}


def routing_bounds(request: MarketingRequest, evidence: dict) -> dict[str, dict]:
    """Match the handoff to a single pending Spanish treatment, never its control."""
    text = request.question.lower()
    if (policy_for(request) != "bounded_audit" or request.secondary_metric != "live_mode_misrouting_rate"
            or request.secondary_operator != "<=" or "spanish" not in text):
        return {}
    cohort = re.search(r"fixed (\d+)-checkout cohort: (\d+) have been adjudicated and (\w+) are unresolved", text)
    handoff = re.search(r"handoff records (\d+) misroutes? among the (\d+) adjudicated", text)
    fixed = re.search(r"each unresolved checkout can add at most one misroute and that the denominator stays (\d+)", text)
    ceiling = re.search(r"worst-case rate to be at or below the (\d+(?:\.\d+)?)% limit", text)
    if not all((cohort, handoff, fixed, ceiling)):
        return {}
    total, reviewed, observed = int(cohort[1]), int(cohort[2]), int(handoff[1])
    unresolved = total - reviewed
    stated = {"one": "1", "two": "2", "three": "3"}.get(cohort[3], cohort[3])
    if (total <= 0 or unresolved <= 0 or observed > reviewed or str(unresolved) != stated
            or int(handoff[2]) != reviewed or int(fixed[1]) != total
            or Decimal(ceiling[1]) != request.secondary_limit_pct):
        return {}
    deliveries = {r["delivery_id"]: r for r in evidence["deliveries"]}
    ads = {r["ad_id"]: r for r in evidence["ads"]}
    scopes = {r["scope_id"]: r for r in evidence["scopes"]}
    matches = {}
    for arm in evidence["comparisons"]:
        delivery = deliveries.get(arm["delivery_id"])
        change = arm["changed_element"] or ""
        if not delivery or "treatment" not in change.lower() or "from english to spanish" not in change.lower():
            continue
        copy = ads[delivery["ad_id"]]["ad_copy"] or ""
        scope = scopes[delivery["scope_id"]]
        opening = re.search(r"caption opens with “([^”]+)”", change)
        if ((scope["language"] or "").lower().split("-")[0] == "es" and opening
                and copy.startswith(opening[1].rstrip("…"))):
            matches[arm["delivery_id"]] = arm["comparison_id"]
    if len(matches) != 1:
        return {}
    delivery_id, comparison_id = next(iter(matches.items()))
    rows = [r for r in evidence["secondary"] if r["delivery_id"] == delivery_id
            and r["metric"] == request.secondary_metric]
    if len(rows) != 1 or rows[0]["numerator"] is not None or rows[0]["denominator"] != total:
        return {}
    maximum = Fraction(request.secondary_limit_pct) * total // 100
    best, worst = Fraction(100 * observed, total), Fraction(100 * (observed + unresolved), total)
    room = max(0, maximum - observed)
    if worst <= request.secondary_limit_pct:
        rule = (f"Even if all {unresolved} unresolved checkouts misroute, the ceiling holds. "
                f"Reopen only if a corrected audit exceeds {maximum}/{total} or changes the cohort.")
    elif observed <= maximum:
        rule = (f"Defer until a signed audit establishes at most {room} more misroutes "
                f"among the {unresolved} unresolved checkouts ({maximum}/{total} overall).")
    else:
        rule = f"Already above the ceiling. Only a corrected audit at or below {maximum}/{total} could qualify."
    return {delivery_id: {
        "status": "pending", "method": "fixed_denominator", "denominator": total,
        "adjudicated": reviewed, "unresolved": unresolved, "observed_misroutes": observed,
        "best_case_rate_pct": number(best, 6), "worst_case_rate_pct": number(worst, 6),
        "max_total_misroutes": maximum, "max_additional_misroutes": room,
        "window_days": rows[0]["window_days"], "settles_on": rows[0].get("settles_on"),
        "worst_case_meets_limit": worst <= request.secondary_limit_pct,
        "decision_rule": rule,
        "source_ids": [request.case_id, comparison_id, delivery_id, rows[0]["report_id"]],
    }}
