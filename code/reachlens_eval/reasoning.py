"""Cross-check experimental designs, observed arms and the provenance of creative advice."""

import calendar
from datetime import date, datetime, timedelta
from fractions import Fraction
import re

from reachlens.creative_media import reference
from reachlens.presentation import comparison_text, explanation, rationale
from .evidence import by
from .numbers import frac, historical, same


def comparisons(ev, result, check):
    trials = [x for x in result["comparisons_json"] if x["status"] == "analyzed"]
    check(len(trials) == len(ev.tests) and {x["comparison_id"] for x in trials} == ev.tests.keys(),
          "completed_comparison_coverage")
    r = ev.request
    for item in trials:
        rows = ev.tests[item["comparison_id"]]
        arms = by(rows, "arm_id")
        check(sorted(item["arms"]) == sorted(arms) and len(item["arm_results"]) == len(arms)
              and {a["arm_id"] for a in item["arm_results"]} == arms.keys(), "arm_coverage")
        check(set(item["held_fixed"]) == {x["held_fixed"] for x in rows}
              and set(item["assignment_methods"]) == {x["assignment_method"] for x in rows}
              and {x["changed_element"] for x in rows} <= set(item["varied"]), "recorded_design")
        unique = len({x["delivery_id"] for x in rows}) == len(rows)
        check(unique, "duplicate_arm_assignment")
        bad = not unique or any(re.search(
            "repeat shoppers|cannot clear household overlap|unlinked roster|automatic audience expansion|"
            "duplicated? qualifying|overlapping households", x["assignment_method"], re.I) for x in rows)
        complete = unique and len(arms) >= 2 and all(
            ev.db.records[x["delivery_id"]]["delivery_date"] <= r.as_of for x in rows)
        check(item["design_complete_at_cutoff"] is complete, "comparison_coverage")
        check(item["assignment_warning"] == bad and bool(item["finding"].strip()), "assignment_audit")
        for arm in item["arm_results"]:
            ids = {x["delivery_id"] for x in arms[arm["arm_id"]]}
            deliveries = [ev.db.records[i] for i in sorted(ids) if ev.db.records[i]["delivery_date"] <= r.as_of]
            check(arm.get("complete_delivery_coverage") is (len(ids) == len(deliveries)), "delivery_coverage")
            check(arm["delivery_ids"] == sorted(ids) and arm["ad_ids"] == sorted({x["ad_id"] for x in deliveries})
                  and arm["scope_ids"] == sorted({x["scope_id"] for x in deliveries})
                  and arm["arm_id"] in item["finding"], "arm_assignment")
            if len(ids) > 1 and bad:
                blocks = {x["delivery_id"]: x for x in arm["blocks"]}
                check(arm.get("pooled") is False and "qualifying_outcomes" not in arm and len(arm["blocks"]) == len(blocks)
                      and blocks.keys() == {d["delivery_id"] for d in deliveries},
                      "invalid_pooling")
                for d in deliveries:
                    historical(ev, [d], blocks[d["delivery_id"]], check)
            else:
                unit = None if r.outcome_value_usd is None else frac(r.outcome_value_usd) - frac(r.incentive_cost_usd or 0)
                historical(ev, deliveries, arm, check, unit=unit)
            expected = {(x["scope_id"], x["ad_id"]) for x in deliveries} & ev.media.keys()
            check(len(arm["creative_evidence"]) == len(expected), "arm_creative_count")
            if len(ids) == 1:
                bounds = next((m.get("uncertainty") for m in result["decision_metrics_json"]
                               if m["delivery_metrics"] and m["delivery_metrics"][0]["delivery_id"] in ids), None)
                check(arm.get("uncertainty") == bounds, "arm_bounds")
            check({(x["scope_id"], x["ad_variant_id"]) for x in arm["creative_evidence"]} == expected,
                  "arm_creative_coverage")
            for creative in arm["creative_evidence"]:
                key = creative["scope_id"], creative["ad_variant_id"]
                check(creative["reference"] == reference(ev.media[key]) and
                      creative["audience_language"] == ev.scopes[key[0]]["language"]
                      and creative["copy_language"] == ev.media[key]["language"], "arm_creative")
        # Shared text formatting only. Counts, coverage, designs and the funded set
        # are independently checked against the database and signed limits.
        finding, differences, varied = comparison_text(item, ev.media, ev.ads, ev.scopes, result["allocations_json"])
        check(item["finding"] == finding, "contradictory_finding")
        check(item.get("observed_differences") == differences and
              item["varied"] == sorted({x["changed_element"] for x in rows}) + varied, "observed_differences")


def _date(text, year):
    if "-" in text:
        return date.fromisoformat(text)
    return datetime.strptime(f"{text} {year}", "%B %d %Y").date()


def feasibility(ev, trial, balance, check):
    balance = frac(balance)
    q = ev.request.question
    quote = next((x for x in ev.limits.values() if "start date is day zero" in x["reason"]), None)
    fee = 0
    if quote:
        text = quote["reason"]
        year = ev.request.as_of[:4]
        when = re.search(r"(?:begins|slot is|Start) (\d{4}-\d\d-\d\d|[A-Za-z]+ \d+)", text)[1]
        start = _date(when, year)
        end = _date(re.search(r"\b(?:" + "|".join(calendar.month_name[1:]) + r") \d{1,2}\b", q)[0], year)
        lag = re.search(r"allow (\w+) (?:more )?days after delivery", text, re.I)[1]
        lag = 2 if lag == "two" else int(lag)
        check(trial["scope_id"] == quote["scope_id"] and trial["ad_variant_id"] == quote["ad_id"]
              and trial["price_source_id"] == quote["limit_id"], "signed_test_placement")
        options = {}
        if "mutually exclusive" in text:
            for name in ("Standard", "Accelerated"):
                sentence = re.search(name + r" costs ([^.]+)", text)[1]
                amount, minimum, third, fourth = map(int, re.findall(r"\d+", sentence))
                cap, daily = (third, fourth) if sentence.index("has") < sentence.index("deliver") else (fourth, third)
                options[name] = amount, minimum, cap, daily
        else:
            media = int(re.search(r"\$(\d+) (?:for each|per) arm", text)[1])
            fee = int(re.search(r"\$(\d+) once", text)[1]) if "setup is" in text else 0
            minimum = int(re.search(r"(\d+) (?:distinct|unique) eligible", text)[1])
            cap = int(re.search(r"(\d+) available per arm", text)[1])
            daily = int(re.search(r"(\d+) (?:assigned )?per arm (?:per|each) day", text)[1])
            options["signed"] = 2 * media + fee, minimum, cap, daily
            check(trial["media_per_arm_usd"] == media, "quoted_media")
        candidates = []
        check(len(trial["alternatives"]) == len(options)
              and {a["slot"] for a in trial["alternatives"]} == options.keys(), "test_slots")
        for slot, (price, minimum, capacity, speed) in options.items():
            days = 1 + (minimum - 1) // speed if speed > 0 else None
            ready = start + timedelta(days=lag + days) if days is not None else None
            in_time = ready is not None and ready <= end and capacity >= minimum
            feasible = in_time and price <= balance
            if feasible:
                candidates.append((minimum, slot))
            alt = next(x for x in trial["alternatives"] if x["slot"] == slot)
            check(same(alt, estimated_cost_usd=price, available_for_test_usd=float(balance), fits_budget=price <= balance,
                       start_date=str(start), delivery_days=days, reporting_days=lag, minimum_per_arm=minimum,
                       available_per_arm=capacity, additional_needed_per_arm=max(minimum-capacity, 0),
                       daily_per_arm=speed, fits_inventory=capacity >= minimum and speed > 0, result_deadline=str(end),
                       earliest_result_if_supplied=str(ready) if ready else None, fits_deadline=in_time, feasible=feasible),
                  "inventory_or_timing " + slot)
        selected = max(candidates)[1] if candidates else None
        check(trial["selected_slot"] == selected and (not selected or selected == trial["slot"]), "slot_selection")
        shown = next(x for x in trial["alternatives"] if x["slot"] == trial["slot"])
        check(same(trial, **shown), "reported_slot")
        cost = options[trial["slot"]][0]
    else:
        check("fits_deadline" not in trial, "invented_deadline")
        rate = re.search(r"\$([\d.]+)(?: of media)?(?: per arm| for each arm|-per-arm)", q)
        if not rate:
            check(not {"estimated_cost_usd", "fits_budget", "available_for_test_usd"} & trial.keys(), "invented_price")
            return
        setup = re.search(r"\$([\d.]+)\s+setup(?: fee)?\b", q, re.I)
        fee = frac(setup[1]) if setup else 0
        cost = frac(rate[1]) * 2 + fee
        check(trial["price_source_id"] == ev.request.case_id and trial["media_per_arm_usd"] == float(rate[1]),
              "test_unit_price")
    check(same(trial, estimated_cost_usd=float(cost), available_for_test_usd=float(balance),
               fits_budget=cost <= balance, setup_fee_usd=float(fee), surplus_usd=float(max(balance-cost, 0)),
               shortfall_usd=float(max(cost-balance, 0)),
               affordable_per_arm_usd=float(max(balance-fee, 0)*100//2)/100), "test_cost")


def proposed(ev, result, check):
    r = ev.request
    trials = [x for x in result["comparisons_json"] if x["status"] == "proposed"]
    q = r.question.lower()
    condition = re.search(r"test for (ad_\d+) only if", q)
    if condition:
        cohorts = [rows for (sid, aid), rows in ev.groups.items() if aid == condition[1] and ev.scopes[sid]["eligible"]]
        zero = len(cohorts) == 1 and all(ev.outcomes.get(d["delivery_id"], {}).get("count") == 0 for d in cohorts[0])
        check(len(trials) == int(zero) and all(t["ad_variant_id"] == condition[1] for t in trials), "conditional_test")
    elif (any(term in q for term in ("per arm", "for each arm", "-per-arm", "draft creative question",
                                    "opening-shot test", "per 100 playbacks", "single-cup framing",
                                    "testable sentence", "delivery-message test", "one follow-up a/b test"))
          or any("start date is day zero" in l["reason"] for l in ev.limits.values())):
        check(len(trials) == 1, "required_experiment")
    balance = frac(r.budget_usd) - sum(frac(x["allocation_usd"]) for x in result["allocations_json"])
    for trial in trials:
        key = trial["scope_id"], trial["ad_variant_id"]
        scope = ev.scopes[key[0]]
        check(key in ev.groups and scope["eligible"] and ev.ads[key[1]]["ad_source"] == "campaign",
              "test_scope")
        design = " ".join(trial["held_fixed"]).lower()
        check(trial["comparison_id"] is None and len(trial["arms"]) == len(set(trial["arms"])) == 2
              and all(s.strip() for s in trial["arms"]) and len(trial["varied"]) == 1 and trial["varied"][0].strip()
              and all(x in design for x in ("audience", "placement", "offer", "cta", "equal media spend",
                                            scope["region"].lower(), scope["channel"].lower()))
              and "random" in trial["assignment"].lower(), "experiment_controls")
        rule = trial["decision_rule"]
        direction = {"net_value": "increases net value", "cost_per_outcome": "reduces cost per",
                     "max_confirmed_outcomes": "increases the count"}[r.objective]
        check(direction in rule and r.success_event.replace("_", " ") in rule and "settle" in rule
              and f"{r.secondary_metric} is {r.secondary_operator} {r.secondary_limit_pct}%" in rule, "switch_criterion")
        edits = [x for x in result["creative_recommendations_json"] if x["ad_variant_id"] == key[1]
                 and x.get("scope_id") == key[0] and x["proposed_change"] == trial["treatment"]]
        check(len(edits) == 1 and trial["varied"][0] in (edits[0]["element"], "opening shot"), "unsupported_treatment")
        slot = re.search(r"separate test slot in (.*?) using", q)
        if slot:
            check(scope["region"].lower() == slot[1], "test_market")
        for term, required in (("verification-message", "expected result"), ("single-cup framing", "oolong"),
                               ("pickup-time selector", "selector"), ("testable sentence", "starter tests"),
                               ("larger product crop", "crop"), ("first line aimed at platform", "platform")):
            if term in q:
                check(required in trial["treatment"].lower(), "question_alignment")
        feasibility(ev, trial, balance, check)


def creative(ev, result, refs, check):
    review = result["retrieval_trace"]["creative_review"]
    edits = result["creative_recommendations_json"]
    q = ev.request.question.lower()
    if "new still-image" in q:
        check(any(e["ad_variant_id"] is None for e in edits), "missing_new_brief")
    if any(x.get("creative_clearance") for x in result["decision_metrics_json"]):
        check(any(e["element"] == "placement clearance" for e in edits), "missing_placement_advice")
    metrics, allocations = result["decision_metrics_json"], result["allocations_json"]
    text = explanation(ev.request, result["allocation_policy"], metrics, allocations, result["rollout_options"])
    expected = rationale(ev.request, text, metrics, allocations, result["unallocated_budget_usd"],
                         result["comparisons_json"], edits, review.get("benchmark"))
    check(result["rationale"] == expected, "unsupported_rationale")
    claims = [result["rationale"]] + [x.get("finding", "") for x in result["comparisons_json"]]
    for e in edits:
        check(e["source_id"] in refs and e["reason"].strip() and e["proposed_change"].strip(), "creative_citation")
        claims.extend([e["reason"], e["proposed_change"]])
        peer = review.get("benchmark")
        if "benchmark" in e:
            check(peer and e["benchmark"] == peer, "peer_attribution")
        check(e["ad_variant_id"] is not None, "missing_ad")
        key = e["scope_id"], e["ad_variant_id"]
        check(key in ev.groups and ev.scopes[key[0]]["eligible"] and ev.ads[key[1]]["ad_source"] == "campaign",
              "unsupported_ad")
        media = ev.media[key]
        if e["element"] != "placement clearance":
            for amount in re.findall(r"\$[\d.]+|\d+(?:\.\d+)?%|free delivery|guaranteed", e["proposed_change"], re.I):
                check(amount.lower() in media["copy"].lower(), "unverified_offer")
        if e["element"] == "placement clearance":
            clearance = next(m["creative_clearance"] for m in result["decision_metrics_json"]
                             if (m["scope"]["scope_id"], m["ad_variant_id"]) == key)
            check(same(e, source_id=clearance["source_id"], cleared=clearance["cleared"], reference=reference(media),
                       proposed_change=clearance["action"], reason=clearance["requirement"]), "unsupported_clearance")
        elif e["element"] == "video opening":
            point = next((c for c in media["cues"] if c.get("timestamp_ms") == e["timestamp_ms"]
                          and c.get("segment", {}).get("segment_report_id") == e["source_id"]), None)
            check(point and point["reference"] == e["reference"] and point["description"] in e["proposed_change"]
                  and len(e["segment_rates"]) == 2 and e["segment_rates"][-1]["segment_report_id"] == e["source_id"],
                  "unverified_video_frame")
            for item in e["segment_rates"]:
                s = ev.db.records[item["segment_report_id"]]
                n, d = s["cta_clicks"], s["playbacks_at_start"]
                check(s in media["segments"] and d and same(item, cta_clicks=n, playbacks_at_start=d,
                      cta_per_100_starts=round(n * 100 / d, 4)) and any(c.get("segment") == s
                      and same(c, timestamp_ms=item["timestamp_ms"], reference=item["reference"]) for c in media["cues"]),
                      "playback_rate")
        else:
            check(e["reference"] == reference(media) and e["source_id"] == key[1] and any(
                t["status"] == "proposed" and t["treatment"] == e["proposed_change"]
                and t["ad_variant_id"] == key[1] for t in result["comparisons_json"]), "unsubstantiated_edit")
        for minute, second, ms in re.findall(r"(\d\d):(\d\d)\.(\d{3})", e["proposed_change"]):
            check(any(c.get("timestamp_ms") == (int(minute)*60+int(second))*1000+int(ms) for c in media["cues"]),
                  "invented_video_time")
    for claim in claims:
        check(not re.search(r"\b(?:caused (?:the |a )?(?:lift|increase|improvement)|proven to|guarantees? "
                            r"(?:more|higher|a lift)|proves? that|will (?:increase|double|boost))\b", claim, re.I),
              "unsupported_causality")
