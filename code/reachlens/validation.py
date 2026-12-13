"""Independent allocation safety checks for the in-process API."""

from collections import Counter, defaultdict
from decimal import Decimal
from fractions import Fraction

from .clearance import check_clearance
from .creative_media import inspect_creatives
from .experiments import pricing, signed_inventory
from .metrics import nonadditive, outcome_status
from .models import MarketingRequest, OPERATORS, number
from .policies import INDIVISIBLE, live_audit, minimum_outcomes, policy_for, routing_bounds, signed_quote, signed_units, unrecognized_booking
from .repository import DatasetRepository
from .rollout import rollout_options


def validate_analysis(request: MarketingRequest, result: dict, repository: DatasetRepository) -> list[str]:
    """Recheck funded placements against source counts, not their claimed gates."""
    errors = []
    if result["case_id"] != request.case_id:
        errors.append("case_id does not match request")
    evidence = repository.case_evidence(request)
    media = inspect_creatives(repository, evidence)
    policy = policy_for(request)
    if unrecognized_booking(request, evidence["limits"]):
        errors.append("unrecognized whole booking")
    if result.get("allocation_policy") != policy:
        errors.append("allocation policy does not match the request")
    bounds = routing_bounds(request, evidence)
    units = signed_units(request) if policy == "per_ad_contribution" else {}
    metrics = {(m["scope"]["scope_id"], m["ad_variant_id"]): m for m in result["decision_metrics_json"]}
    if len(metrics) != len(result["decision_metrics_json"]):
        errors.append("duplicate placement metrics")
    citations = {item["source_id"] for item in result["evidence_refs_json"]}
    errors.extend(_validate_creatives(request, result, media, evidence, citations))
    for key, metric in metrics.items():
        for field in ("forecast", "uncertainty", "live_mode_audit"):
            if field in metric:
                sources = metric[field].get("source_ids", [])
                missing = (field == "live_mode_audit" and metric[field].get("passes") is False
                           and not any(r["metric"] == "live_mode_misrouting_rate" and
                                       r["delivery_id"] in media[key]["expected_delivery_ids"] for r in evidence["secondary"]))
                if (not sources and not missing) or not set(sources) <= citations:
                    errors.append(f"{key}: missing {field} evidence references")
        if "economic_terms" in metric and metric["economic_terms"].get("source_id") not in citations:
            errors.append(f"{key}: missing signed terms reference")
    scopes = {row["scope_id"]: row for row in evidence["scopes"]}
    ads = {row["ad_id"]: row for row in evidence["ads"]}
    limits = {(row["scope_id"], row["ad_id"]): row for row in evidence["limits"]}
    total, scope_spend, funded = Decimal(0), defaultdict(Decimal), {}
    for allocation in result["allocations_json"]:
        scope_id, ad_id = allocation["scope"]["scope_id"], allocation["ad_variant_id"]
        key = scope_id, ad_id
        amount = Decimal(str(allocation["allocation_usd"]))
        if not amount.is_finite() or amount <= 0 or amount != amount.quantize(Decimal(".01")):
            errors.append(f"{key}: allocation must be positive whole cents")
            continue
        if key in funded:
            errors.append(f"{key}: duplicate allocation")
        funded[key] = amount
        total += amount
        scope_spend[scope_id] += amount
        scope, ad, limit = scopes.get(scope_id), ads.get(ad_id), limits.get(key)
        clearance = check_clearance(request, limit, media[key]) if key in media else None
        if clearance and not clearance["cleared"]:
            errors.append(f"{key}: creative not cleared")
        if key not in metrics:
            errors.append(f"{key}: missing funded placement metric")
        if scope is None or scope["eligible"] != 1 or scope["case_id"] != request.case_id:
            errors.append(f"{key}: scope not eligible")
        if ad is None or ad["ad_source"] != "campaign" or ad["campaign_id"] != request.campaign_id:
            errors.append(f"{key}: not a client campaign ad")
        if limit and limit["max_spend_usd"] is not None and amount > Decimal(str(limit["max_spend_usd"])):
            errors.append(f"{key}: ad spend cap exceeded")
    if policy == "fixed_rollout":
        errors.extend(_validate_rollout(request, result, evidence, metrics, media))
    # Reconstruct all competing complete bookings, including rejected alternatives.
    offers = []
    keys = set(funded) if policy != "fixed_rollout" else set()
    if policy in INDIVISIBLE or policy == "bounded_audit":
        keys.update((d["scope_id"], d["ad_id"]) for d in evidence["deliveries"]
                    if scopes[d["scope_id"]]["eligible"] == 1 and ads[d["ad_id"]]["ad_source"] == "campaign")
    if policy == "per_ad_contribution" and set(units) != {k[1] for k in keys}:
        units = {}
    for key in sorted(keys):
        scope_id, ad_id = key
        scope, limit = scopes.get(scope_id), limits.get(key)
        amount = funded.get(key, Decimal(0))
        metric = metrics.get(key, {})
        counts, spend, single, failures, differences = _review_cohort(request, evidence, key, metric, bounds)
        errors.extend(differences)
        if policy in {"full_reservation", "fixed_block"}:
            price, score = _review_quote(request, key, metric, limit, amount, counts, spend,
                                         single, failures, errors)
        else:
            price, score = _review_historical_value(request, key, metric, limit, amount, counts, spend,
                                                    units, failures, errors)
        if policy in INDIVISIBLE:
            if amount and amount != price:
                failures.append("partial or repriced booking")
            if (scope and score is not None and score > 0 and 0 < price <= request.budget_usd
                    and not failures and all(not row or row["max_spend_usd"] is None
                                             or price <= Decimal(str(row["max_spend_usd"])) for row in (scope, limit))):
                offers.append((-score, price, key))
        if key in funded:
            errors.extend(f"{key}: {failure}" for failure in failures)
    if policy in INDIVISIBLE:
        winner = min(offers) if offers else None
        if funded != ({winner[2]: winner[1]} if winner else {}):
            errors.append("does not select the best feasible positive whole booking")
    for scope_id, spend in scope_spend.items():
        scope = scopes.get(scope_id)
        if scope and scope["max_spend_usd"] is not None and spend > Decimal(str(scope["max_spend_usd"])):
            errors.append(f"{scope_id}: combined scope cap exceeded")
    unallocated = Decimal(str(result["unallocated_budget_usd"]))
    if not unallocated.is_finite() or unallocated < 0 or total + unallocated != request.budget_usd:
        errors.append("allocation plus unallocated budget does not reconcile")
    for metric in result["decision_metrics_json"]:
        if not any(row["scope_id"] == metric["scope"]["scope_id"] for row in evidence["scopes"]):
            errors.append("decision metric is outside the request scopes")
    return errors


def _validate_creatives(request, result, media, evidence, citations):
    errors = []
    for edit in result["creative_recommendations_json"]:
        source = edit.get("source_id")
        if source not in citations or not edit.get("reference"):
            errors.append("missing creative citation")
        key = edit.get("scope_id"), edit["ad_variant_id"]
        if key[1] is not None and key not in media:
            errors.append("unknown creative placement")
        if "timestamp_ms" in edit:
            cues = media.get(key, {}).get("cues", [])
            if not any(c.get("timestamp_ms") == edit["timestamp_ms"]
                       and c.get("segment", {}).get("segment_report_id") == source
                       and c["reference"] == edit["reference"] for c in cues):
                errors.append("unverified creative timestamp")
    for trial in result["comparisons_json"]:
        if trial["status"] != "proposed":
            continue
        if (trial.get("comparison_id") is not None or len(set(trial["arms"])) != 2
                or not trial["varied"] or not trial["held_fixed"] or not trial.get("decision_rule")):
            errors.append("incomplete proposed design")
        balance = request.budget_usd - sum(Decimal(str(a["allocation_usd"])) for a in result["allocations_json"])
        _, quote = signed_inventory(request, evidence["limits"], balance)
        quote = quote or pricing(request, balance)
        if any(trial.get(k) != v for k, v in quote.items()):
            errors.append("experiment conflicts with applicable pricing or inventory")
        if "fits_deadline" in trial and "fits_deadline" not in quote:
            errors.append("unsupported experiment deadline")
    return errors


def _review_cohort(request, evidence, key, metric, bounds):
    """Rebuild a cohort directly from the selected source rows, including pending reports."""
    failures, errors = [], []
    deliveries = [row for row in evidence["deliveries"] if (row["scope_id"], row["ad_id"]) == key]
    delivery_ids = {row["delivery_id"] for row in deliveries}
    outcomes = [row for row in evidence["outcomes"] if row["delivery_id"] in delivery_ids]
    secondary = [row for row in evidence["secondary"] if row["delivery_id"] in delivery_ids and row["metric"] == request.secondary_metric]
    primary_ready = (bool(deliveries) and len(outcomes) == len(deliveries)
                     and not nonadditive(delivery_ids, evidence["comparisons"])
                     and all(outcome_status(row, request.as_of) == "confirmed" for row in outcomes))
    secondary_ready = (len(secondary) == len(deliveries) and bool(deliveries)
                       and all(row["numerator"] is not None and (row["denominator"] or 0) > 0
                               and (row.get("settles_on") or "") <= request.as_of for row in secondary)
                       and len({row["window_days"] for row in secondary}) == 1)
    counts = sum(row["count"] for row in outcomes) if primary_ready else 0
    historical_spend = sum((Decimal(str(row["spend_usd"])) for row in deliveries), Decimal(0))
    if not primary_ready or counts <= 0 or historical_spend <= 0:
        failures.append("no settled positive outcome/spend support")
    if counts < minimum_outcomes(request):
        failures.append("confirmed outcome minimum failed")
    audit = live_audit(request, evidence["secondary"], delivery_ids)
    if audit and not audit["passes"]:
        failures.append("separate zero-misroute review failed")
    bound = bounds.get(deliveries[0]["delivery_id"]) if len(deliveries) == 1 else None
    if bound:
        reported = metric.get("secondary", {})
        if (metric.get("uncertainty") != bound or reported.get("status") != "pending"
                or reported.get("denominator") != bound["denominator"]
                or reported.get("value") is not None or reported.get("meets_limit") is not None):
            errors.append(f"{key}: incorrect uncertainty bounds or pending status")
        if not bound["worst_case_meets_limit"]:
            failures.append("worst-case secondary limit failed")
    elif not secondary_ready:
        failures.append("secondary metric not settled and comparable")
    else:
        rate = Fraction(sum(row["numerator"] for row in secondary) * 100, sum(row["denominator"] for row in secondary))
        if not OPERATORS[request.secondary_operator](rate, Fraction(request.secondary_limit_pct)):
            failures.append("secondary limit failed")
    return counts if primary_ready else None, historical_spend, len(deliveries) == 1, failures, errors


def _review_quote(request, key, metric, limit, amount, counts, historical_spend, single_delivery, failures, errors):
    price, score = amount, None
    policy = policy_for(request)
    capacity = limit["remaining_capacity"] if limit else None
    quote = signed_quote(request, limit)
    if not quote or not single_delivery:
        failures.append("no applicable signed booking")
    elif counts is not None and historical_spend > 0:
        price = quote.price
        projected = Fraction(price) * counts // Fraction(historical_spend)
        score = projected
        expected = {"status": "projected", "spend_usd": number(price), "selected": amount > 0,
                    "projected_qualifying_outcomes": projected}
        if policy == "full_reservation":
            score = projected * (quote.contribution - request.incentive_cost_usd) - price
            expected.update(projected_net_value_usd=number(score), unit_contribution_usd=number(quote.contribution),
                            incentive_per_order_usd=number(request.incentive_cost_usd))
        forecast = metric.get("forecast", {})
        if (any(forecast.get(k) != v for k, v in expected.items())
                or quote.source_id not in forecast.get("source_ids", [])
                or metric.get("historical_outcome_status") != "confirmed"
                or metric.get("primary", {}).get("status") != "projected"
                or metric.get("primary", {}).get("value") != number(score)
                or metric.get("qualifying_outcomes") != counts or metric.get("spend_usd") != number(historical_spend)):
            errors.append(f"{key}: forecast or historical cohort mismatch")
        if score <= 0 or capacity is not None and projected > capacity:
            failures.append("nonpositive projection or insufficient capacity")
    return price, score


def _review_historical_value(request, key, metric, limit, amount, counts, historical_spend, units, failures, errors):
    price, score = amount, None
    policy = policy_for(request)
    ad_id = key[1]
    capacity = limit["remaining_capacity"] if limit else None
    if counts is None:
        return price, score
    if request.objective == "net_value":
        unit = request.outcome_value_usd
        incentive = request.incentive_cost_usd or 0
        if policy == "per_ad_contribution":
            price, incentive = request.budget_usd, 0
            unit = units.get(ad_id, {}).get("unit_value")
        if unit is None or (unit - incentive) * counts <= historical_spend:
            failures.append("positive net contribution not established")
        if unit is not None and historical_spend > 0:
            net = (unit - incentive) * counts - historical_spend
            score = Fraction(net) / Fraction(historical_spend)
            if (policy == "per_ad_contribution" and (
                    metric.get("economic_terms", {}).get("unit_contribution_usd") != number(unit)
                    or metric.get("primary", {}).get("value") != number(net)
                    or metric.get("primary", {}).get("status") != "confirmed")):
                errors.append(f"{key}: signed historical economics mismatch")
    if capacity is not None and historical_spend > 0:
        if Fraction(price) * counts / Fraction(historical_spend) > capacity:
            failures.append("observed-rate capacity cap exceeded")
    return price, score


def _allocation_map(rows: list[dict]) -> dict:
    return {(row["scope"]["scope_id"], row["ad_variant_id"]): Decimal(str(row["allocation_usd"])) for row in rows}


def _validate_rollout(request, result, evidence, metrics, media):
    errors = []
    options = rollout_options(request, evidence)
    allowed = set()
    limits = {(l["scope_id"], l["ad_id"]): l for l in evidence["limits"]}
    scopes = {s["scope_id"]: s for s in evidence["scopes"]}
    for key, placement in media.items():
        ids = set(placement["expected_delivery_ids"])
        audit = live_audit(request, evidence["secondary"], ids)
        gate = check_clearance(request, limits.get(key), placement)
        counts = [o for o in evidence["outcomes"] if o["delivery_id"] in ids
                  and outcome_status(o, request.as_of) == "confirmed"]
        minimum = minimum_outcomes(request)
        if minimum and (len(counts) != len(ids) or nonadditive(ids, evidence["comparisons"])
                        or sum(o["count"] for o in counts) < minimum):
            continue
        if (scopes[key[0]]["eligible"] and (not gate or gate["cleared"]) and (not audit or audit["passes"])
                and all(x.get("max_spend_usd") != 0 for x in (limits.get(key, {}), scopes[key[0]]))):
            allowed.add(key)
    summaries = [o.summary(request, evidence, allowed) for o in options]
    eligible = [o for o, s in zip(options, summaries) if not s["blockers"] and o.orders > 0]
    winner = min(eligible, key=lambda o: (-o.orders, o.price, o.name), default=None)
    for option, summary in zip(options, summaries):
        summary["selected"] = option == winner
    if summaries != result.get("rollout_options"):
        errors.append("signed rollout options or projected constraints differ from evidence")
    expected = {leg.key: leg.price for leg in winner.legs} if winner else {}
    if _allocation_map(result["allocations_json"]) != expected:
        errors.append("not the optimal complete signed rollout")
    if winner:
        secondary = next(s["secondary"] for s in summaries if s["selected"])
        for leg in winner.legs:
            metric = metrics.get(leg.key, {})
            forecast = metric.get("forecast", {})
            if (metric.get("primary", {}).get("status") != "projected"
                    or metric.get("primary", {}).get("value") != leg.orders
                    or forecast.get("status") != "projected" or forecast.get("option") != winner.name
                    or metric.get("secondary") != {**secondary, "applies_to": "combined_rollout"}
                    or forecast.get("rollout_secondary") != secondary
                    or forecast.get("projected_qualifying_outcomes") != leg.orders
                    or forecast.get("installs") != leg.installs or forecast.get("uninstalls") != leg.uninstalls):
                errors.append(f"{leg.key}: incorrect signed projection")
    return errors
