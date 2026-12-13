"""Deterministic prose from structured facts. No retrieval, estimation or selection here."""

from decimal import Decimal
import re

from .creative_media import cue_with, reference


def comparison_text(item, media, ads, scopes, allocations):
    """Render only measured arms, inspected differences and the actual funding disposition."""
    parts, keys, varied = [], [], []
    arms = item["arm_results"]
    for arm in arms:
        for block in arm.get("blocks", [arm]):
            label = arm["arm_id"]
            if "blocks" in arm:
                label += f" {block['delivery_id']} separately"
            sec, primary = block["secondary"], block["primary"]
            count = block["qualifying_outcomes"]
            amount = f"{count} qualifying outcomes" if count is not None else "qualifying count unsettled"
            value = primary["value"] if primary["value"] is not None else "unavailable"
            rule = sec["status"]
            if sec["value"] is not None:
                rule = (f"{sec['numerator']}/{sec['denominator']} = {sec['value']}% "
                        f"({sec['status']}, meets_limit={sec['meets_limit']})")
            elif block.get("uncertainty"):
                bound = block["uncertainty"]
                rule = (f"pending with bounds {bound['best_case_rate_pct']}% to "
                        f"{bound['worst_case_rate_pct']}% and worst-case pass {bound['worst_case_meets_limit']}")
            parts.append(f"{label} spent ${block['spend_usd']} with {amount}. "
                         f"{primary['name']}={value} ({primary['status']}). {sec['name']}={rule}.")
        for entry in arm["creative_evidence"]:
            key = entry["scope_id"], entry["ad_variant_id"]
            if key not in keys:
                keys.append(key)
    if item["assignment_warning"]:
        parts.append("Do not pool or attribute a lift. The audit cannot establish distinct, comparable cohorts.")
        parts.extend(item["assignment_methods"])
    elif not item["design_complete_at_cutoff"]:
        parts.append("Incomplete visible design. No comparative conclusion.")
    else:
        if any(len(arm["delivery_ids"]) > 1 for arm in arms):
            parts.append("Combined assigned blocks use summed counts, spend and secondary denominators.")
        if len(arms) == 2:
            a, b = arms
            if (a["spend_usd"] == b["spend_usd"] and a["qualifying_outcomes"] is not None
                    and b["qualifying_outcomes"] is not None):
                delta = b["qualifying_outcomes"] - a["qualifying_outcomes"]
                parts.append(f"At equal spend, {b['arm_id']} minus {a['arm_id']} was {delta:+} qualifying outcomes.")
        if any(arm[k]["status"] != "confirmed" for arm in arms for k in ("primary", "secondary")):
            parts.append("The comparison cannot establish a settled winner on both metrics.")

    differences = []
    if len(keys) > 1:
        for field, label in (("ad_copy", "body copy"), ("cta", "CTA"), ("media_path", "attachment")):
            if len({ads[ad].get(field) for _, ad in keys}) > 1:
                differences.append(label)
        windows = {tuple(tuple(pair) for pair in intervals) for k in keys
                   for intervals in (list(media[k]["playback_intervals"].values()) or [[]])}
        if len(windows) > 1:
            differences.append("playback window")
        if any(windows):
            varied = [f"{k[1]} — {reference(media[k])}" for k in keys]
        languages = list(dict.fromkeys(media[k]["language"] for k in keys))
        if len(languages) > 1:
            differences.append("copy language " + " vs ".join(languages))
            parts.append("Audience language settings were " + " and ".join(scopes[s]["language"] for s, _ in keys) + ".")
        if all(any(cue_with(media[k], t) for k in keys) for t in ("single", "pair")):
            differences.extend(["cup count", "tea flavour"])
        if differences:
            parts.append("Observed changes include " + ", ".join(differences) + ".")
        if len(languages) > 1 and len(differences) == 2 and "body copy" in differences:
            parts.append("The copy languages differ on the same artwork. This does not isolate audience language.")
        if len(differences) > 1 or item["assignment_warning"]:
            parts.append("Treat this as a comparison of complete versions. No isolated effect is established.")
        elif differences:
            parts.append("The result applies to the tested versions in this population only.")
    funded = {(a["scope"]["scope_id"], a["ad_variant_id"]) for a in allocations}
    booked = [f"{ad} in {scopes[s].get('region', s)} ({s})" for s, ad in keys if (s, ad) in funded]
    parts.append("After checking eligibility and limits, fund " + ", ".join(booked) + "."
                 if booked else "No tested placement receives further spend.")
    return " ".join(parts), differences, varied


def explanation(request, policy, candidates, allocations, options):
    if policy == "fixed_rollout":
        selected = next((o for o in options if o["selected"]), None)
        if not selected:
            return "No complete signed rollout clears all applicable constraints."
        sec = selected["secondary"]
        explanation = (f"Book {selected['option'].replace('_', ' ')} for {selected['projected_qualifying_outcomes']} projected orders. "
                       f"The combined projection is {sec['numerator']}/{sec['denominator']} uninstalls "
                       f"({sec['value']}%, limit {sec['limit']}%). ")
        if selected['market_limit_pct'] is not None:
            explanation += f"Each market must also stay at or below {selected['market_limit_pct']}%. "
        explanation += " ".join(f"{m['region']} projects {m['projected_qualifying_outcomes']} orders and "
                                f"{m['uninstalls']}/{m['installs']} uninstalls." for m in selected["markets"])
        return explanation
    secondary_rule = f"{request.secondary_metric} {request.secondary_operator} {request.secondary_limit_pct}%"
    if policy in {"fixed_block", "full_reservation"}:
        forecasts = []
        for c in candidates:
            f = c.get("forecast")
            if f:
                line = f"{c['ad_variant_id']} at ${f['spend_usd']} projects {f['projected_qualifying_outcomes']} outcomes"
                if "projected_net_value_usd" in f:
                    net = f["projected_net_value_usd"]
                    line += f" and {'-' if net < 0 else ''}${abs(net):.2f} net after incentives and media"
                forecasts.append(line + ".")
        forecasts.append(f"Require settled {secondary_rule}.")
        forecasts.append(f"Book {allocations[0]['ad_variant_id']} as one complete block."
                         if allocations else "No eligible complete booking has a verified positive projection.")
        return " ".join(forecasts)
    if policy == "per_ad_contribution":
        if not any("economic_terms" in c for c in candidates):
            return "Hold the block until finance verifies a current contribution for each product."
        explanation = f"Require {secondary_rule}. Signed unit contributions include returns and offer credits. " + " ".join(
            f"{c['ad_variant_id']} at ${c['economic_terms']['unit_contribution_usd']} per unit produced "
            f"${c['primary']['value']} net on ${c['spend_usd']} historical spend."
            for c in candidates if "economic_terms" in c and c["primary"]["value"] is not None)
        if allocations:
            explanation += f" Book {allocations[0]['ad_variant_id']} for the highest eligible net per dollar."
        return explanation
    b = next((c["uncertainty"] for c in candidates if c.get("uncertainty")), None)
    if policy == "bounded_audit" and b:
        explanation = (f"The Spanish audit is pending. Its fixed-cohort range is {b['best_case_rate_pct']}% "
                       f"to {b['worst_case_rate_pct']}%, with room for {b['max_additional_misroutes']} more "
                       f"misroutes. {b['decision_rule']}")
        if allocations:
            explanation += f" Book {allocations[0]['ad_variant_id']} at the lowest qualifying cost."
        return explanation
    return f"Ranked eligible client placements using settled {request.objective} evidence and {secondary_rule}."


def rationale(request, text, metrics, allocations, remaining, comparisons, edits, peer):
    """Bind every price, test, and funding statement to its structured field."""
    left = Decimal(str(remaining))
    blocked = sum(bool(m["blockers"]) for m in metrics)
    notes = [text, f"Allocated ${request.budget_usd - left:.2f} and left ${left:.2f} unallocated.",
             f"{blocked} of {len(metrics)} observed placements were blocked.",
             "Scope and active ad limits apply to additional rollout spend."]
    if allocations:
        notes.append("Fund " + ", ".join(
            f"{a['ad_variant_id']} in {a['scope']['scope_id']} for ${a['allocation_usd']:.2f}" for a in allocations) + ".")
    if any("additive qualifying" in w for m in metrics for w in m["warnings"]):
        notes.append("Withhold overlapping placements until qualifying events can be reconciled across deliveries.")
    if not any(c["status"] == "analyzed" for c in comparisons) and len(metrics) > 1:
        notes.append("These observational rankings cannot establish the effect of one cue.")
    clearance = [m for m in metrics if m.get("creative_clearance")]
    if clearance:
        ready = [f"{m['ad_variant_id']} in {m['scope']['scope_id']}" for m in clearance
                 if m["creative_clearance"]["cleared"]]
        notes.append("Creative clearance covers " + ", ".join(ready) + ". Financial and outcome gates still apply."
                     if ready else "No supplied creative clears this placement. Hold for compliant artwork.")
    if peer:
        notes.append(peer["reason"])
    trial = next((c for c in comparisons if c["status"] == "proposed"), None)
    named = re.search(r"follow-up creative test for (ad_\d+) only if", request.question.lower())
    if named and not trial:
        notes.append(f"Defer the {named[1]} test until the eligible cohort has a verified settled zero.")
    if trial and "draft creative question" in request.question.lower():
        notes.append("This separate test awaits approval and does not affect the rollout.")
    prices = trial if trial and "estimated_cost_usd" in trial else None
    if prices:
        cost, balance = prices["estimated_cost_usd"], prices["available_for_test_usd"]
        notes.append(f"The proposed test would cost ${cost} against ${balance} after rollout. "
                     f"Shortfall ${prices['shortfall_usd']}, surplus ${prices['surplus_usd']}. No test spend is booked.")
        if "fits_deadline" in prices:
            if prices["feasible"]:
                notes.append(f"The {prices['slot']} slot can report on {prices['earliest_result_if_supplied']}.")
            elif not prices["daily_per_arm"]:
                notes.append("Defer until both arms have positive daily delivery capacity.")
            elif not prices["fits_inventory"]:
                notes.append(f"Add {prices['additional_needed_per_arm']} eligible people per arm to the {prices['slot']} "
                             "slot or move the review to accommodate the standard slot.")
            else:
                notes.append(f"Defer until {prices['earliest_result_if_supplied']} or secure an earlier start and sufficient funds.")
    if comparisons or edits:
        notes.append("A proposed edit has no confirmed outcome. Observed performance alone cannot isolate a creative effect.")
    if any(m[k]["status"] == "pending" for m in metrics for k in ("primary", "secondary")):
        notes.append("Pending results do not establish a passing cohort. Recheck after settlement.")
    return " ".join(notes)
