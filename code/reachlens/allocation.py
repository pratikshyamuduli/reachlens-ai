"""Eligibility gates and conservative, cent-exact budget allocation."""

from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction

from .metrics import Performance
from .models import MarketingRequest, money_floor, number
from .policies import INDIVISIBLE, minimum_outcomes, policy_for, signed_quote


@dataclass
class Candidate:
    ad: dict
    scope: dict
    performance: Performance
    limit: dict | None
    blockers: list[str]
    cap: Decimal
    score: Fraction | None
    price: Decimal | None = None
    details: dict = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str]:
        return self.scope["scope_id"], self.ad["ad_id"]

    def public(self, request: MarketingRequest) -> dict:
        result = {"ad_variant_id": self.ad["ad_id"], "scope": {"scope_id": self.scope["scope_id"]},
                  **self.performance.public(request), "bookable": not self.blockers,
                  "blockers": self.blockers, "spend_cap_usd": number(self.cap),
                  "ranking_score": number(self.score, 6),
                  "active_limit_id": self.limit["limit_id"] if self.limit else None,
                  **self.details}
        forecast = self.details.get("forecast")
        bounds = self.details.get("uncertainty")
        if bounds:
            result["secondary"].update(denominator=bounds["denominator"], window_days=bounds["window_days"])
        if forecast:
            # Historical counts and spend always remain in their original fields.
            result["historical_outcome_status"] = self.performance.primary_status
            if "rollout_secondary" in forecast:
                result["historical_secondary"] = result["secondary"]
                result["secondary"] = {**forecast["rollout_secondary"], "applies_to": "combined_rollout"}
            net = request.objective == "net_value"
            result["primary"] = {
                "name": request.objective, "unit": "USD" if net else "count", "status": "projected",
                "value": forecast["projected_net_value_usd" if net else "projected_qualifying_outcomes"],
            }
        elif policy_for(request) == "full_reservation":
            status = self.performance.primary_status
            result["primary"] = {"name": "net_value", "unit": "USD", "value": None,
                                 "status": "unavailable" if status == "confirmed" else status}
        return result


def assess_candidate(request: MarketingRequest, ad: dict, scope: dict,
                     performance: Performance, limit: dict | None, *,
                     bounds: dict | None = None, audit: dict | None = None) -> Candidate:
    policy = policy_for(request)
    details = {}
    blockers = []
    if scope["case_id"] != request.case_id or scope["eligible"] != 1:
        blockers.append("scope_not_eligible_for_request")
    if ad["campaign_id"] != request.campaign_id or ad["ad_source"] != "campaign":
        blockers.append("not_client_campaign_ad")
    if policy != "fixed_rollout":
        if performance.primary_status != "confirmed" or performance.primary_value is None:
            blockers.append("primary_not_confirmed_or_undefined")
        if policy == "bounded_audit" and bounds and performance.secondary_status == "pending":
            details["uncertainty"] = bounds
            if not bounds["worst_case_meets_limit"]:
                blockers.append("worst_case_secondary_limit_failed")
        else:
            if performance.secondary_status != "confirmed":
                blockers.append("secondary_not_confirmed")
            if performance.meets_limit is not True:
                blockers.append("secondary_limit_failed" if performance.meets_limit is False else "secondary_limit_unknown")
        if performance.outcomes is None or performance.outcomes <= 0:
            blockers.append("no_confirmed_positive_outcomes")
        if performance.spend <= 0:
            blockers.append("no_positive_spend_for_scaling")
    minimum = minimum_outcomes(request)
    if minimum:
        details["minimum_confirmed_outcomes"] = minimum
        if (performance.outcomes or 0) < minimum:
            blockers.append("below_minimum_confirmed_outcomes")
    if audit:
        details["live_mode_audit"] = audit
        if not audit["passes"]:
            blockers.append("zero_misroutes_not_established")
    cap = request.budget_usd
    if scope["max_spend_usd"] is not None:
        cap = min(cap, Decimal(str(scope["max_spend_usd"])))
    if limit:
        if limit["scope_id"] != scope["scope_id"] or limit["ad_id"] != ad["ad_id"]:
            raise ValueError("Ad limit is for a different placement")
        if limit["reported_on"] > request.as_of or limit["effective_on"] > request.as_of:
            raise ValueError("Ad limit is not active at as_of")
        if limit["max_spend_usd"] is not None:
            cap = min(cap, Decimal(str(limit["max_spend_usd"])))
        if limit["remaining_capacity"] is not None and policy not in {"full_reservation", "fixed_block", "fixed_rollout"}:
            cpo = performance.cost_per_outcome
            if cpo is None:
                blockers.append("capacity_cannot_be_priced")
                cap = Decimal(0)
            else:
                cap = min(cap, money_floor(cpo * limit["remaining_capacity"]))
    cap = money_floor(max(cap, Decimal(0)))
    if cap == 0 and request.budget_usd > 0:
        blockers.append("no_remaining_placement_capacity")
    score = performance.yield_per_dollar
    price = None
    if policy in {"full_reservation", "fixed_block"}:
        quote = signed_quote(request, limit)
        score = None
        if not quote:
            blockers.append("signed_quote_unavailable")
        elif len(performance.deliveries) != 1:
            blockers.append("quote_requires_single_delivery")
        elif performance.outcomes is not None and performance.spend > 0:
            price = quote.price
            count, net = quote.project(performance.spend, performance.outcomes)
            score = Fraction(net if net is not None else count)
            forecast = {
                "status": "projected", "method": "floor_historical_yield", "spend_usd": number(price),
                "projected_qualifying_outcomes": count,
                "source_ids": [request.case_id, quote.source_id, *performance.source_ids],
            }
            if net is not None:
                forecast.update(unit_contribution_usd=number(quote.contribution),
                                incentive_per_order_usd=number(quote.incentive),
                                projected_net_value_usd=number(net))
            details["forecast"] = forecast
            if limit["remaining_capacity"] is not None and count > limit["remaining_capacity"]:
                blockers.append("insufficient_capacity_for_block")
            if score <= 0:
                blockers.append("nonpositive_projected_value" if net is not None else "no_projected_outcomes")
    elif policy == "fixed_rollout":
        # Individual legs cannot be approved until their combined plan is evaluated.
        score = None
    elif request.objective == "net_value":
        if request.outcome_value_usd is None:
            score = None
        elif score is not None:
            score = score * Fraction(request.outcome_value_usd - (request.incentive_cost_usd or Decimal(0))) - 1
        if score is None or score <= 0:
            blockers.append("net_contribution_not_positive_or_unknown")
        if policy == "per_ad_contribution":
            price = request.budget_usd
    if price is not None and price > cap:
        blockers.append("full_price_exceeds_cap")
    return Candidate(ad, scope, performance, limit, blockers, cap, score, price, details)


def allocate_budget(request: MarketingRequest, candidates: list[Candidate]) -> tuple[list[dict], Decimal]:
    """Rank by observed marginal yield, respecting shared scope and variant caps.

    Linear historical scaling is an explicit baseline, not a guaranteed forecast.
    Net value ranks contribution per ad dollar; max outcomes ranks outcomes per
    dollar rather than raw cohort size. This solves the divisible linear budget
    problem with nested placement/scope caps. Indivisible alternatives compete
    on their full price and applicable objective, with no leftover top-up.
    """
    keys = [candidate.key for candidate in candidates]
    if len(set(keys)) != len(keys):
        raise ValueError("One candidate is required per ad/scope, not per delivery")
    remaining, used, allocations = request.budget_usd, {}, []
    eligible = [candidate for candidate in candidates if not candidate.blockers and candidate.score is not None]
    if policy_for(request) in INDIVISIBLE:
        offers = [c for c in eligible if c.price is not None and 0 < c.price <= c.cap and c.score > 0]
        if not offers:
            return [], remaining
        winner = min(offers, key=lambda c: (-c.score, c.price, c.key))
        return [{"ad_variant_id": winner.key[1], "scope": {"scope_id": winner.key[0]},
                 "allocation_usd": number(winner.price)}], remaining - winner.price
    for candidate in sorted(eligible, key=lambda c: (-c.score, c.key)):
        scope_id = candidate.scope["scope_id"]
        scope_cap = candidate.scope["max_spend_usd"]
        scope_room = (Decimal(str(scope_cap)) if scope_cap is not None else request.budget_usd) - used.get(scope_id, Decimal(0))
        amount = money_floor(min(remaining, scope_room, candidate.cap))
        if amount <= 0:
            continue
        allocations.append({"ad_variant_id": candidate.ad["ad_id"], "scope": {"scope_id": scope_id},
                            "allocation_usd": number(amount)})
        used[scope_id] = used.get(scope_id, Decimal(0)) + amount
        remaining -= amount
    return allocations, remaining
