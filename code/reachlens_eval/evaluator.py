"""Case verdicts use independent source checks, never a self-reported agent verdict."""

from decimal import Decimal
from time import perf_counter

from .evidence import Evidence, Sources
from .numbers import decision
from .reasoning import comparisons, creative, proposed


class Evaluator:
    def __init__(self, dataset):
        self.db = Sources(dataset)

    def evaluate(self, request, result):
        start = perf_counter()
        steps = {name: {"checks": 0, "errors": []} for name in (
            "evidence", "metrics", "decision", "creative", "comparisons", "experiments")}

        def checker(section):
            def check(ok, reason):
                steps[section]["checks"] += 1
                if not ok:
                    steps[section]["errors"].append(reason)
            return check

        def examine(section, function):
            try:
                return function()
            except (LookupError, ValueError, TypeError, AttributeError, ArithmeticError, StopIteration):
                checker(section)(False, "missing_or_malformed_" + section)
                return None

        identity = checker("evidence")
        identity(all(result.get(k) == getattr(request, k) for k in ("case_id", "campaign_id", "as_of")), "identity")
        identity(not result.get("constraint_errors") and not result.get("unsupported_request_features"), "unresolved_request")
        ev = examine("evidence", lambda: Evidence(self.db, request))
        summary = f"Cutoff {request.as_of}"
        if ev:
            refs = examine("evidence", lambda: ev.verify(result, identity))
            expected = examine("decision", lambda: decision(ev, result, checker("decision"),
                                                         checker("metrics"), checker("creative")))
            examine("comparisons", lambda: comparisons(ev, result, checker("comparisons")))
            examine("experiments", lambda: proposed(ev, result, checker("experiments")))
            examine("creative", lambda: creative(ev, result, refs or {}, checker("creative")))
            counts = [(len(ev.deliveries), "delivery", "deliveries"),
                      (len(ev.outcomes), "qualifying report", "qualifying reports"),
                      (len(ev.secondary_ids()), "secondary report", "secondary reports"),
                      (len(ev.tests), "recorded comparison", "recorded comparisons"),
                      (len(result.get("creative_recommendations_json") or []), "recommendation", "recommendations"),
                      (sum(t.get("status") == "proposed" for t in result.get("comparisons_json") or []
                           if isinstance(t, dict)), "proposed test", "proposed tests")]
            summary += ", " + ", ".join(f"{n} {one if n == 1 else many}" for n, one, many in counts) + "."
            summary += (f" Checked {request.objective} with {request.secondary_metric} {request.secondary_operator} "
                        f"{request.secondary_limit_pct:g}%.")
            if expected is not None:
                bookings = ", ".join(f"{k[1]} in {ev.scopes[k[0]]['region']} ({k[0]}) ${float(v):.2f}"
                                     for k, v in expected.items())
                left = request.budget_usd - sum(Decimal(v.numerator)/v.denominator for v in expected.values())
                summary += f" Expected {bookings or 'no spend'}, ${left:.2f} left."
                for key in expected:
                    ids = [d["delivery_id"] for d in ev.groups[key]]
                    values = [ev.outcomes.get(did, {}).get("count") for did in ids]
                    reports = [ev.secondary.get((did, request.secondary_metric)) for did in ids]
                    if all(n is not None for n in values) and all(s and s["numerator"] is not None for s in reports):
                        num = sum(s["numerator"] for s in reports)
                        den = sum(s["denominator"] for s in reports)
                        summary += (f" Historical {', '.join(ids)} had {sum(values)} qualifying outcomes "
                                    f"and secondary counts {num}/{den}.")
        for name, step in steps.items():
            step["status"] = "fail" if step["errors"] else ("pass" if step["checks"] else "not applicable")
        issues = [f"{k} — {x}" for k, step in steps.items() for x in step["errors"]]
        return {"case_id": request.case_id, "verdict": "fail" if issues else "pass",
                "reason": summary + (" " + " / ".join(issues) if issues else " All applicable checks passed."),
                "steps": steps, "errors": issues, "elapsed_ms": round(1000*(perf_counter()-start), 3)}
