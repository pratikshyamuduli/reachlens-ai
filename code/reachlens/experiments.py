"""Prospective comparisons. No changes to rollout allocations or settled counts."""

import calendar
from datetime import date, timedelta
from decimal import Decimal, ROUND_DOWN
import re

from .models import number


def _date(text, year):
    if re.fullmatch(r"\d{4}-\d\d-\d\d", text):
        return date.fromisoformat(text)
    month, day = text.split()
    return date(year, list(calendar.month_name).index(month), int(day))


def _price(available, total, fee=0):
    cost, setup = Decimal(total), Decimal(fee)
    affordable = (max(available - setup, Decimal(0)) / 2).quantize(Decimal(".01"), rounding=ROUND_DOWN)
    return {"estimated_cost_usd": number(cost), "available_for_test_usd": number(available),
            "fits_budget": cost <= available, "setup_fee_usd": number(setup),
            "affordable_per_arm_usd": number(affordable),
            "shortfall_usd": number(max(cost - available, 0)),
            "surplus_usd": number(max(available - cost, 0))}


def _slot(name, start, deadline, review, available, total, minimum, capacity, daily, fee=0):
    days = (minimum + daily - 1) // daily if daily > 0 else None
    ready = start + timedelta(days=days + review) if days is not None else None
    cost = _price(available, total, fee)
    fits = minimum <= capacity and daily > 0
    return {**cost, "slot": name, "start_date": str(start), "result_deadline": str(deadline),
            "minimum_per_arm": minimum, "available_per_arm": capacity,
            "additional_needed_per_arm": max(0, minimum - capacity),
            "daily_per_arm": daily, "delivery_days": days, "reporting_days": review,
            "earliest_result_if_supplied": str(ready) if ready else None, "fits_inventory": fits,
            "fits_deadline": fits and ready <= deadline,
            "feasible": fits and ready <= deadline and cost["fits_budget"]}


def signed_inventory(request, limits, available):
    for limit in limits:
        note = limit["reason"]
        if "start date is day zero" not in note:
            continue
        start = re.search(r"(?:slot is |begins |Start )([A-Z][a-z]+ \d+|\d{4}-\d\d-\d\d)", note)
        end = re.search(r"\b(" + "|".join(calendar.month_name[1:]) + r") \d{1,2}\b", request.question)
        lag = re.search(r"allow (\d+|two) (?:more )?days after delivery", note, re.I)
        if not (start and end and lag):
            continue
        year = date.fromisoformat(request.as_of).year
        common = (_date(start[1], year), _date(end[0], year),
                  int(lag[1].replace("two", "2")), available)
        options = []
        if "mutually exclusive" in note:
            for name, total, minimum, inventory in re.findall(
                    r"(\w+) costs \$(\d+) total, needs (\d+)([^.]+)", note):
                cap = re.search(r"has (\d+)", inventory)
                daily = re.search(r"deliver(?:s)? (\d+) per arm per day", inventory)
                if cap and daily:
                    options.append(_slot(name, *common, int(total), int(minimum), int(cap[1]), int(daily[1])))
        else:
            amount = re.search(r"\$(\d+) (?:for each|per) arm", note)
            setup = re.search(r"setup is \$(\d+) once", note)
            size = re.search(r"(?:book|takes) (\d+) (?:distinct|unique)", note)
            capacity = re.search(r"with (\d+) available per arm", note)
            daily = re.search(r"(\d+) (?:assigned )?per arm (?:per|each) day", note)
            if amount and size and capacity and daily and (setup or "no setup" in note):
                fee = int(setup[1]) if setup else 0
                options.append(_slot("signed", *common, 2 * int(amount[1]) + fee,
                                     int(size[1]), int(capacity[1]), int(daily[1]), fee))
                options[0]["media_per_arm_usd"] = int(amount[1])
        if options:
            best = max((o for o in options if o["feasible"]), key=lambda o: o["minimum_per_arm"], default=None)
            # If all fail, show the nearest alternative, explicitly unselected.
            shown = best or min(options, key=lambda o: o["earliest_result_if_supplied"] or "9999-12-31")
            return limit, {**shown, "selected_slot": best["slot"] if best else None,
                           "alternatives": options, "price_source_id": limit["limit_id"]}
    return None, {}


def pricing(request, remaining):
    amount = re.search(r"\$(\d+(?:\.\d+)?) (?:of media )?(?:for each|per) arm|\$(\d+)-per-arm", request.question)
    if not amount:
        return {}
    fee = re.search(r"\$(\d+(?:\.\d{1,2})?) setup\b", request.question, re.I)
    setup = Decimal(fee[1]) if fee else Decimal(0)
    media = Decimal(amount[1] or amount[2])
    return {**_price(remaining, 2 * media + setup, setup), "media_per_arm_usd": number(media),
            "price_source_id": request.case_id}


def propose(request, candidate, recommendation, design, prices):
    control, treatment, factor, fixed = design
    scope = candidate.scope
    direction = "reduces cost per" if request.objective == "cost_per_outcome" else (
        "increases net value from" if request.objective == "net_value" else "increases the count of")
    decision = (f"After both arms settle, switch only if the edit {direction} "
                f"{request.success_event.replace('_', ' ')} at equal spend and its "
                f"{request.secondary_metric} is {request.secondary_operator} {request.secondary_limit_pct}%. "
                "Keep the approved version on a tie or inconclusive result. Require fresh clearance before rollout.")
    return {"status": "proposed", "comparison_id": None, "arms": [control, treatment],
            "ad_variant_id": recommendation["ad_variant_id"], "scope_id": scope["scope_id"],
            "assignment": "Randomize distinct eligible participants 1:1 before exposure. Exclude crossovers.",
            "varied": [factor], "held_fixed": [f"{scope['region']} audience ({scope['language']})",
                f"{scope['channel']} placement", "offer", "destination", f"CTA {candidate.ad['cta'] or 'unchanged (no button)'}",
                "equal media spend", "delivery dates and measurement windows", *fixed],
            "treatment": recommendation["proposed_change"], "decision_rule": decision, **prices}
