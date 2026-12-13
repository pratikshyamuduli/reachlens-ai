"""Bind request-specific policy to the historical cohorts and compare alternatives."""

from collections import defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal

from .allocation import Candidate, allocate_budget, assess_candidate
from .clearance import check_clearance
from .metrics import calculate_performance
from .models import MarketingRequest, number
from .policies import live_audit, policy_for, routing_bounds, signed_units, unrecognized_booking
from .presentation import explanation
from .rollout import rollout_options


@dataclass
class Plan:
    policy: str
    candidates: list[Candidate]
    allocations: list[dict]
    remaining: Decimal
    explanation: str
    unsupported: list[str]
    options: list[dict]


def _rollout(request, evidence, candidates, unsupported):
    options = rollout_options(request, evidence)
    allowed = {c.key for c in candidates if not c.blockers}
    summaries = [option.summary(request, evidence, allowed) for option in options]
    if not options:
        unsupported.append("The fixed market bookings could not be reconciled with the request and scopes.")
    feasible = [o for o, s in zip(options, summaries) if not s["blockers"] and o.orders > 0]
    winner = min(feasible, key=lambda o: (-o.orders, o.price, o.name), default=None)
    for option, summary in zip(options, summaries):
        summary["selected"] = option == winner
    selected = next((s for s in summaries if s["selected"]), None)
    available = {leg.key for option in feasible for leg in option.legs}
    for candidate in candidates:
        if candidate.key not in available:
            candidate.blockers.append("no_feasible_signed_option")
        if not selected:
            continue
        for market in selected["markets"]:
            if candidate.key != (market["scope"]["scope_id"], market["ad_variant_id"]):
                continue
            candidate.details["forecast"] = {
                **market, "option": winner.name, "method": "signed_rollout", "selected": True,
                "rollout_secondary": selected["secondary"], "market_limit_pct": number(winner.market_cap),
                "source_ids": selected["source_ids"],
            }
    if not winner:
        return Plan("fixed_rollout", candidates, [], request.budget_usd,
                    "No complete signed rollout clears all applicable constraints.", unsupported, summaries)
    text = explanation(request, "fixed_rollout", [], [], summaries)
    return Plan("fixed_rollout", candidates, [leg.allocation() for leg in winner.legs],
                request.budget_usd - winner.price, text, unsupported, summaries)


def plan_campaign(request: MarketingRequest, evidence: dict) -> Plan:
    policy = policy_for(request)
    scopes = {row["scope_id"]: row for row in evidence["scopes"]}
    ads = {row["ad_id"]: row for row in evidence["ads"]}
    limits = {(row["scope_id"], row["ad_id"]): row for row in evidence["limits"]}
    cohorts = defaultdict(list)
    for delivery in evidence["deliveries"]:
        cohorts[delivery["scope_id"], delivery["ad_id"]].append(delivery)
    units = signed_units(request) if policy == "per_ad_contribution" else {}
    bounds = routing_bounds(request, evidence)
    unsupported, candidates = [], []
    unknown_booking = unrecognized_booking(request, evidence["limits"])
    if unknown_booking:
        unsupported.append("Unrecognized whole-booking terms. Verify authorization and price before spending.")
    if policy == "per_ad_contribution":
        observed = {ad for scope, ad in cohorts if scopes[scope]["eligible"] == 1 and ads[ad]["ad_source"] == "campaign"}
        if not units or set(units) != observed:
            units = {}
            unsupported.append("Missing, ambiguous or out-of-date signed product schedule.")
    if policy == "bounded_audit" and not bounds:
        unsupported.append("The fixed audit handoff could not be matched to a unique pending treatment.")
    for key, deliveries in sorted(cohorts.items()):
        scope_id, ad_id = key
        local = request
        if policy == "per_ad_contribution":
            local = replace(request, outcome_value_usd=units.get(ad_id, {}).get("unit_value"),
                            incentive_cost_usd=None)  # Signed units are already net of offer credits.
        # Reservation-only terms cannot establish historical dollar contribution.
        historical = replace(local, objective="max_confirmed_outcomes") if policy == "full_reservation" else local
        performance = calculate_performance(historical, deliveries, evidence["outcomes"], evidence["secondary"],
                                            assignments=evidence.get("comparisons", ()))
        ids = {d["delivery_id"] for d in deliveries}
        candidate = assess_candidate(
            local, ads[ad_id], scopes[scope_id], performance, limits.get(key),
            bounds=bounds.get(deliveries[0]["delivery_id"]) if len(ids) == 1 else None,
            audit=live_audit(request, evidence["secondary"], ids))
        if unknown_booking:
            candidate.blockers.append("unrecognized_booking")
        media = evidence.get("creative_media", {}).get(key)
        if media:
            clearance = check_clearance(request, limits.get(key), media)
            if clearance:
                candidate.details["creative_clearance"] = clearance
                if not clearance["cleared"]:
                    candidate.blockers.append("creative_not_cleared")
        if ad_id in units:
            terms = units[ad_id]
            candidate.details["economic_terms"] = {
                "source_id": terms["source_id"], "effective_on": terms["effective_on"],
                "unit_contribution_usd": number(terms["unit_value"]), "offer_credits_included": True,
                "net_per_ad_dollar": number(candidate.score, 6),
            }
        if (scopes[scope_id]["eligible"] == 1 and ads[ad_id]["ad_source"] == "campaign"
                and ("signed_quote_unavailable" in candidate.blockers or "quote_requires_single_delivery" in candidate.blockers)):
            unsupported.append(f"No unique, verified signed booking for {scope_id}/{ad_id}.")
        candidates.append(candidate)

    if policy == "fixed_rollout":
        return _rollout(request, evidence, candidates, unsupported)
    allocations, remaining = allocate_budget(request, candidates)
    booked = {(a["scope"]["scope_id"], a["ad_variant_id"]) for a in allocations}
    for candidate in candidates:
        if "forecast" in candidate.details:
            candidate.details["forecast"]["selected"] = candidate.key in booked
    text = explanation(request, policy, [c.public(request) for c in candidates], allocations, [])
    return Plan(policy, candidates, allocations, remaining, text, unsupported, [])
