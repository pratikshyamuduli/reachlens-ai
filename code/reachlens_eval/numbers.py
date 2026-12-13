"""Recalculate historical cohorts and monetary decisions independently of the planner."""

from collections import defaultdict
from fractions import Fraction
import operator
import re

from reachlens.clearance import check_clearance
from reachlens.rollout import rollout_options


OPS = {"<=": operator.le, ">=": operator.ge, "<": operator.lt, ">": operator.gt,
       "=": operator.eq, "==": operator.eq}


def frac(value):
    return Fraction(str(value))


def display(value, scale=2):
    if value is None:
        return None
    return float(round(Fraction(value), scale))


def same(row, **expected):
    return all(k in row and row[k] == v and isinstance(row[k], bool) == isinstance(v, bool)
               for k, v in expected.items())


def status(values):
    if values and set(values) == {"confirmed"}:
        return "confirmed"
    if "confirmed" in values or "partial_window" in values:
        return "partial_window"
    return "pending" if "pending" in values else "unavailable"


def conflicting_cohort(ev, deliveries):
    ids = {d["delivery_id"] for d in deliveries}
    for rows in ev.tests.values():
        if len(ids & {row["delivery_id"] for row in rows}) < 2:
            continue
        method = " ".join(x["assignment_method"] for x in rows).lower()
        if re.search("duplicated? qualifying|automatic audience expansion|unlinked roster", method):
            return True
        if (re.search("repeat shoppers|cannot clear household overlap|overlapping households", method)
                and not re.search("distinct eligible keys across the entire experiment|counted each eligible event once|"
                                  "independently verified transactions", method)):
            return True
    return False


def historical(ev, deliveries, actual, check, *, unit=None, projected=False, bounded=False, placement=False):
    r = ev.request
    label = ",".join(d["delivery_id"] for d in deliveries)
    spend = sum((frac(d["spend_usd"]) for d in deliveries), Fraction())
    count = numerator = denominator = 0
    windows, sources = set(), set()
    prim, sec = [], []
    details = {d["delivery_id"]: d for d in actual["delivery_metrics"]}
    for d in deliveries:
        did = d["delivery_id"]
        sources.add(did)
        p = ev.outcomes.get(did)
        s = ev.secondary.get((did, r.secondary_metric))
        a = b = "unavailable"
        if p:
            sources.add(p["report_id"])
            if p["count"] is None:
                a = "pending"
            elif (p.get("settles_on") or "") > r.as_of and "confirmed early" not in (p["measurement_definition"] or "").lower():
                a = "partial_window"
            elif re.search("partial export|final day is incomplete|provisional", p["measurement_definition"] or "", re.I):
                a = "partial_window"
            else:
                a = "confirmed"
                count += p["count"]
        if s:
            sources.add(s["report_id"])
            if s["numerator"] is None:
                b = "pending"
            elif (s.get("settles_on") or "") > r.as_of:
                b = "partial_window"
            elif (s["denominator"] or 0) > 0:
                b = "confirmed"
                numerator += s["numerator"]
                denominator += s["denominator"]
                windows.add(s["window_days"])
        prim.append(a)
        sec.append(b)
        check(same(details.get(did, {}), outcome_report_id=p and p["report_id"], secondary_report_id=s and s["report_id"],
                   qualifying_outcomes=p and p["count"], outcome_status=a, secondary_status=b,
                   spend_usd=d["spend_usd"], outcome_settles_on=p and p.get("settles_on"),
                   secondary_settles_on=s and s.get("settles_on"), measurement_definition=p and p.get("measurement_definition")),
              "delivery_snapshot " + did)
    check(sorted(actual["source_ids"]) == sorted(sources) and len(details) == len(deliveries)
          and len(actual["delivery_metrics"]) == len(details), "metric_sources " + label)
    conflicting = placement and conflicting_cohort(ev, deliveries)
    primary_status = "unavailable" if conflicting else status(prim)
    count = count if primary_status == "confirmed" else None
    cost = spend / count if count else None
    check(same(actual, spend_usd=display(spend), qualifying_outcomes=count, cost_per_outcome_usd=display(cost)),
          "spend_or_outcomes " + label)
    name = r.objective
    value = count
    if name == "cost_per_outcome":
        value = cost
    if name == "net_value":
        value = unit * count - spend if count is not None and unit is not None else None
    if value is None and primary_status == "confirmed":
        primary_status = "unavailable"
    if projected:
        expected_history = "confirmed" if name == "net_value" and count is not None else primary_status
        check(actual.get("historical_outcome_status") == expected_history, "forecast_history " + label)
    else:
        check(same(actual["primary"], name=name, value=display(value), status=primary_status,
                   unit="count" if name == "max_confirmed_outcomes" else "USD"), "primary " + label)
    secondary_status = "partial_window" if len(windows) > 1 else status(sec)
    if conflicting:
        secondary_status = "unavailable"
    rate = Fraction(numerator * 100, denominator) if secondary_status == "confirmed" else None
    meets = OPS[r.secondary_operator](rate, r.secondary_limit_pct) if rate is not None else None
    second = actual.get("historical_secondary", actual["secondary"])
    den = denominator if rate is not None else None
    window = next(iter(windows)) if len(windows) == 1 else None
    if bounded:
        den, window = s["denominator"], s["window_days"]
    check(same(second, name=r.secondary_metric, numerator=numerator if rate is not None else None,
               denominator=den, value=display(rate), status=secondary_status, unit="percent",
               operator=r.secondary_operator, limit=float(r.secondary_limit_pct), meets_limit=meets,
               window_days=window), "secondary " + label)
    return spend, count, value, meets


def policy(request):
    q = request.question.lower()
    if "bundle overlaps" in q or "fixed booking options" in q:
        return "fixed_rollout"
    if "full-budget alternatives" in q:
        return "full_reservation"
    if "one complete block" in q or "no partial blocks" in q:
        return "fixed_block"
    if "worst-case rate" in q:
        return "bounded_audit"
    if request.objective == "net_value" and ("signed contribution terms" in q or request.outcome_value_usd is None):
        return "per_ad_contribution"
    return "divisible"


def _bound(ev, key, deliveries, metric, check):
    r = ev.request
    did = deliveries[0]["delivery_id"]
    audit = ev.secondary.get((did, r.secondary_metric))
    relevant = (policy(r) == "bounded_audit" and audit and audit["numerator"] is None
                and ev.scopes[key[0]]["language"].startswith("es") and ev.media[key]["language"] == "Spanish")
    check(bool(metric.get("uncertainty")) == bool(relevant), "unexpected_or_missing_bounds")
    if not relevant:
        return None
    total, done = map(int, re.search(r"fixed (\d+)-checkout cohort: (\d+) have been adjudicated", r.question).groups())
    observed = int(re.search(r"handoff records (\d+) misroute", r.question)[1])
    upper = Fraction(100 * (total - done + observed), total)
    cap = int(total * r.secondary_limit_pct // 100)
    allowed = upper <= r.secondary_limit_pct
    check(audit["denominator"] == total and same(metric["uncertainty"], denominator=total,
          observed_misroutes=observed, adjudicated=done, unresolved=total-done, status="pending",
          max_total_misroutes=cap, max_additional_misroutes=max(0, cap-observed),
          best_case_rate_pct=display(Fraction(100*observed, total), 6), worst_case_rate_pct=display(upper, 6),
          worst_case_meets_limit=allowed), "audit_range")
    return allowed


def _rollout(ev, actual, metrics, check, allowed):
    r = ev.request
    # Share only the decoder for signed text. Re-evaluate every option and
    # the combined denominator without using the planner's blocker/score fields.
    data = dict(scopes=list(ev.scopes.values()), ads=list(ev.ads.values()), deliveries=list(ev.deliveries.values()))
    options = rollout_options(r, data)
    summaries = {x["option"]: x for x in actual["rollout_options"]}
    check(bool(options) and len(options) == len(summaries) == len(actual["rollout_options"]), "option_coverage")
    feasible = []
    for option in options:
        summary = summaries[option.name]
        spent = sum(frac(x.price) for x in option.legs)
        orders = sum(x.orders for x in option.legs)
        den = sum(x.installs for x in option.legs)
        num = sum(x.uninstalls for x in option.legs)
        rate = Fraction(100*num, den)
        clears = rate <= r.secondary_limit_pct
        valid = spent <= r.budget_usd and clears and orders > 0
        check(same(summary, status="projected", spend_usd=display(spent), projected_qualifying_outcomes=orders,
                   market_limit_pct=display(option.market_cap)) and len(summary["markets"]) == len(option.legs)
              and same(summary["secondary"], name=r.secondary_metric, numerator=num, denominator=den,
                       operator=r.secondary_operator, limit=float(r.secondary_limit_pct), status="projected",
                       value=display(rate, 6), meets_limit=clears), "rollout_total " + option.name)
        for leg, market in zip(option.legs, summary["markets"]):
            scope, limit = ev.scopes[leg.scope_id], ev.limits.get(leg.key, {})
            local = Fraction(leg.uninstalls * 100, leg.installs)
            valid &= (leg.key in allowed and scope["eligible"] == 1 and ev.ads[leg.ad_id]["ad_source"] == "campaign"
                      and all(x is None or frac(x) >= leg.price for x in (scope["max_spend_usd"], limit.get("max_spend_usd")))
                      and (limit.get("remaining_capacity") is None or limit["remaining_capacity"] >= leg.orders)
                      and (option.market_cap is None or local <= option.market_cap))
            check(same(market, status="projected", scope={"scope_id": leg.scope_id}, ad_variant_id=leg.ad_id,
                       allocation_usd=display(leg.price), projected_qualifying_outcomes=leg.orders,
                       installs=leg.installs, uninstalls=leg.uninstalls, uninstall_rate_pct=display(local, 6)),
                  "market_projection " + leg.ad_id)
        check(bool(summary["blockers"]) == (not valid), "option_eligibility " + option.name)
        if valid:
            feasible.append((-orders, spent, option.name, option))
    best = min(feasible)[-1] if feasible else None
    winners = {x.key: frac(x.price) for x in best.legs} if best else {}
    for name, info in summaries.items():
        check(info["selected"] == bool(best and name == best.name), "rollout_selection")
    available = {leg.key for _, _, _, option in feasible for leg in option.legs}
    for key, m in metrics.items():
        check(m["bookable"] is (key in available) and bool(m["blockers"]) == (key not in available),
              "rollout_bookability " + key[1])
        check(bool(m.get("forecast")) == (key in winners), "rollout_projection_coverage")
        if key in winners:
            leg = next(x for x in best.legs if x.key == key)
            summary = summaries[best.name]
            check(same(m["primary"], name=r.objective, status="projected", value=leg.orders, unit="count")
                  and m["secondary"] == dict(summary["secondary"], applies_to="combined_rollout")
                  and same(m["forecast"], option=best.name, status="projected", selected=True,
                           installs=leg.installs, uninstalls=leg.uninstalls, projected_qualifying_outcomes=leg.orders,
                           rollout_secondary=summary["secondary"], allocation_usd=display(leg.price)), "rollout_forecast")
    return winners


def decision(ev, result, check, numbers, creative):
    r = ev.request
    mode = policy(r)
    check(result["allocation_policy"] == mode, "policy")
    metrics = {(m["scope"]["scope_id"], m["ad_variant_id"]): m for m in result["decision_metrics_json"]}
    numbers(len(metrics) == len(result["decision_metrics_json"]) and metrics.keys() == ev.groups.keys(), "placement_coverage")
    budget = frac(r.budget_usd)
    assigned = {}
    for a in result["allocations_json"]:
        key = a["scope"]["scope_id"], a["ad_variant_id"]
        price = frac(a["allocation_usd"])
        check(key not in assigned and key in ev.groups and price > 0 and (price * 100).denominator == 1, "invalid_allocation")
        assigned[key] = price
    check(sum(assigned.values()) <= budget and budget - sum(assigned.values()) == frac(result["unallocated_budget_usd"]),
          "budget_reconciliation")
    minimum = re.search(r"require at least (\d+) confirmed outcomes", r.question, re.I)
    units = {ad: frac(value) for value, ad in re.findall(r"\$([\d.]+)(?: per qualifying unit)? for (ad_\d+)", r.question)}
    if mode == "per_ad_contribution":
        date = re.search(r"effective on ([\d-]+)", r.question)
        check(date and date[1] <= r.as_of and len(units) == 2, "signed_schedule")
    candidates, allowed = [], set()
    if mode == "divisible":
        check(not any(re.search("indivisible booking|full block price|finance terms for this full|no partial placement",
                                lim.get("reason") or "", re.I) for lim in ev.limits.values()), "unparsed_booking")
    for key, deliveries in ev.groups.items():
        scope, ad, lim = ev.scopes[key[0]], ev.ads[key[1]], ev.limits.get(key, {})
        m = metrics[key]
        for field in ("forecast", "uncertainty", "live_mode_audit"):
            if field in m:
                ids = m[field].get("source_ids", [])
                missing = field == "live_mode_audit" and m[field]["passes"] is False
                numbers((ids or missing) and set(ids) <= {ref["source_id"] for ref in result["evidence_refs_json"]},
                        "unverified_policy_sources " + field)
        check(m["active_limit_id"] == lim.get("limit_id"), "active_limit " + str(key))
        eligible = scope["eligible"] == 1 and ad["ad_source"] == "campaign"
        clearance = check_clearance(r, lim or None, ev.media[key])
        creative(m.get("creative_clearance") == clearance, "clearance " + str(key))
        if clearance and not clearance["cleared"]:
            eligible = False
        if "footage that actually played" in (lim.get("reason") or "").lower():
            exposed = {s["delivery_id"] for s in ev.segments if (s["playbacks_at_start"] or 0) > 0}
            if any(d["delivery_id"] not in exposed for d in deliveries):
                creative(clearance and not clearance["cleared"], "missing_playback_evidence")
                eligible = False
        bounded = _bound(ev, key, deliveries, m, numbers)
        unit = None if r.outcome_value_usd is None else frac(r.outcome_value_usd) - frac(r.incentive_cost_usd or 0)
        if mode == "per_ad_contribution":
            unit = units.get(key[1])
            if unit is not None:
                numbers(same(m["economic_terms"], unit_contribution_usd=display(unit), source_id=r.case_id,
                             effective_on=date[1], offer_credits_included=True), "signed_unit")
        if mode == "full_reservation":
            unit = None
        block = mode in ("full_reservation", "fixed_block")
        quote = re.findall(r"\$(\d+(?:\.\d+)?)", lim.get("reason", "")) if block else []
        record = ev.outcomes.get(deliveries[0]["delivery_id"], {})
        projected = bool(quote and len(deliveries) == 1 and record.get("count") is not None
                         and ((record.get("settles_on") or "") <= r.as_of
                              or "confirmed early" in (record.get("measurement_definition") or "").lower())
                         and not re.search("partial export|final day is incomplete|provisional",
                                           record.get("measurement_definition") or "", re.I))
        spend, count, value, passed = historical(ev, deliveries, m, numbers, unit=unit,
                                             projected=projected or (mode == "fixed_rollout" and key in assigned),
                                             bounded=bounded is not None, placement=True)
        if minimum and (count or 0) < int(minimum[1]):
            eligible = False
        if "require zero live-mode misroutes" in r.question.lower():
            rows = [ev.secondary.get((d["delivery_id"], "live_mode_misrouting_rate")) for d in deliveries]
            valid = all(x and x["numerator"] == 0 and (x["denominator"] or 0) > 0
                        and (x.get("settles_on") or "") <= r.as_of for x in rows)
            audit = m["live_mode_audit"]
            check(audit["passes"] is valid and sorted(audit["source_ids"]) ==
                  sorted(x["report_id"] for x in rows if x), "live_mode_gate")
            eligible &= valid
        cap = min([budget] + [frac(x["max_spend_usd"]) for x in (lim, scope) if x.get("max_spend_usd") is not None])
        if mode == "fixed_rollout":
            if eligible and cap > 0:
                allowed.add(key)
            numbers(same(m, ranking_score=None, spend_cap_usd=display(cap)), "rollout_ranking_score")
            continue
        numbers("historical_secondary" not in m and bool(m.get("forecast")) == projected, "forecast_coverage")
        if bounded is not None:
            passed = bounded
        eligible = bool(eligible and passed and count and spend > 0 and (projected or value is not None))
        capacity = lim.get("remaining_capacity")
        score = Fraction(count or 0) / spend if spend else 0
        if r.objective == "net_value" and not block:
            score = value / spend if value is not None and spend else 0
        price = budget if mode == "per_ad_contribution" else None
        if block:
            eligible &= projected
            if projected:
                price = frac(quote[0])
                orders = price * count // spend
                score = orders
                forecast = m["forecast"]
                numbers(price == frac(lim["max_spend_usd"]) and same(forecast, status="projected",
                        method="floor_historical_yield", spend_usd=display(price), selected=key in assigned,
                        projected_qualifying_outcomes=orders), "forecast " + key[1])
                if mode == "full_reservation":
                    score = orders * (frac(quote[1]) - frac(r.incentive_cost_usd)) - price
                    numbers(price == budget and same(forecast, projected_net_value_usd=display(score),
                            unit_contribution_usd=display(frac(quote[1])), incentive_per_order_usd=float(r.incentive_cost_usd)),
                            "forecast_value " + key[1])
                numbers(same(m["primary"], name=r.objective, value=display(score), status="projected",
                             unit="USD" if mode == "full_reservation" else "count"), "projected_primary")
                eligible &= capacity is None or orders <= capacity
        elif capacity is not None:
            cap = min(cap, capacity * spend / count if count else Fraction(0))
        cap = (cap * 100 // 1) * Fraction(1, 100)
        check(m["spend_cap_usd"] == display(cap), "placement_cap " + key[1])
        rank = score if count is not None and spend > 0 else None
        if (block and not projected) or (r.objective == "net_value" and not block and unit is None):
            rank = None
        numbers(same(m, ranking_score=display(rank, 6)), "ranking_score " + key[1])
        if mode == "per_ad_contribution" and unit is not None:
            numbers(same(m["economic_terms"], net_per_ad_dollar=display(rank, 6)), "economic_ranking_score")
        valid = eligible and score > 0 and (price is None or price <= cap) and cap > 0
        if budget > 0:
            check(m["bookable"] is bool(valid) and bool(m["blockers"]) != bool(valid),
                  "bookability " + key[1])
        if key in assigned:
            check(valid and assigned[key] <= cap, "ineligible_or_over_cap " + key[1])
        if valid:
            candidates.append((-score, price, key, cap))
    expected = {}
    if mode == "fixed_rollout":
        expected = _rollout(ev, result, metrics, numbers, allowed)
    elif mode in ("fixed_block", "full_reservation", "per_ad_contribution"):
        if candidates:
            _, price, key, _ = min(candidates)
            expected[key] = price
    else:
        used, remaining = defaultdict(Fraction), budget
        for _, _, key, cap in sorted(candidates):
            shared = ev.scopes[key[0]]["max_spend_usd"]
            room = (budget if shared is None else frac(shared)) - used[key[0]]
            take = min(cap, room, remaining)
            if take > 0:
                expected[key] = take
                used[key[0]] += take
                remaining -= take
    check(assigned == expected, "objective_or_constraints")
    return expected
