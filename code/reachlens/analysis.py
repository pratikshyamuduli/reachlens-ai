"""Orchestrate retrieval, deterministic metrics, comparison review, and allocation."""

from collections import defaultdict

from .metrics import assignment_warning, calculate_performance
from .creative import advise
from .creative_media import inspect_creatives
from .models import MarketingRequest, number
from .presentation import rationale
from .planning import plan_campaign
from .repository import DatasetRepository
from .snapshots import latest_snapshots, qualifying_snapshots


class CampaignAnalyzer:
    def __init__(self, repository: DatasetRepository):
        self.repository = repository

    def analyze(self, request: MarketingRequest) -> dict:
        evidence = self.repository.case_evidence(request)
        evidence["creative_media"] = inspect_creatives(self.repository, evidence)
        plan = plan_campaign(request, evidence)
        candidates, unallocated = plan.candidates, plan.remaining
        bounds = {c.performance.deliveries[0]["delivery_id"]: c.details["uncertainty"]
                  for c in candidates if "uncertainty" in c.details}
        comparisons = self._comparisons(request, evidence["comparisons"], bounds)
        refs = self._references(request, evidence, candidates, comparisons)
        edits, refs, limitations, peer = advise(
            self.repository, request, evidence, plan, comparisons, refs)
        metrics = [candidate.public(request) for candidate in candidates]
        audit_ids = {source for c in candidates for source in c.details.get("live_mode_audit", {}).get("source_ids", [])}
        return {
            "case_id": request.case_id, "campaign_id": request.campaign_id, "as_of": request.as_of,
            "stage": "deterministic_core", "submission_ready": False,
            "allocation_policy": plan.policy, "rollout_options": plan.options,
            "allocations_json": plan.allocations, "unallocated_budget_usd": number(unallocated),
            "decision_metrics_json": metrics,
            "creative_recommendations_json": edits, "comparisons_json": comparisons,
            "evidence_refs_json": refs,
            "rationale": rationale(request, plan.explanation, metrics, plan.allocations, number(unallocated),
                                   comparisons, edits, peer),
            "unsupported_request_features": plan.unsupported,
            "limitations": [
                *limitations,
                "Synthetic demo. Only the fictional ad text is reviewed. Proposed tests are unbooked.",
                "Projected counts are planning estimates. Only explicitly supported signed terms and audit handoffs are parsed.",
                "Divisible spend and capacity pricing assume linear historical yield where applicable.",
            ],
            "retrieval_trace": {
                "brief": evidence["brief"], "scopes": evidence["scopes"],
                "deliveries": evidence["deliveries"], "comparison_records": evidence["comparisons"],
                "creative_catalog": evidence["ads"], "active_ad_limits": evidence["limits"],
                "selected_outcome_report_ids": [row["report_id"] for row in evidence["outcomes"]],
                "selected_secondary_report_ids": [row["report_id"] for row in evidence["secondary"]
                    if row["metric"] == request.secondary_metric or row["report_id"] in audit_ids],
                "rejected_outcome_reports": evidence["rejected_reports"],
                "video_segments": evidence["segments"],
                "creative_review": {"method": "local_hash_verified", "model_calls": 0,
                                    "placements": [{"scope_id": k[0], "ad_id": k[1], **m}
                                                   for k, m in evidence["creative_media"].items()],
                                    "benchmark": peer},
            },
        }

    def _comparisons(self, request: MarketingRequest, records: list[dict], bounds: dict) -> list[dict]:
        comparisons = defaultdict(list)
        for record in records:
            comparisons[record["comparison_id"]].append(record)
        result = []
        for comparison_id, rows in sorted(comparisons.items()):
            arms = defaultdict(list)
            for row in rows:
                arms[row["arm_id"]].append(row)
            deliveries = self.repository.comparison_deliveries(sorted({row["delivery_id"] for row in rows}), request.as_of)
            delivery_ids = [row["delivery_id"] for row in deliveries]
            outcomes, rejected = qualifying_snapshots(self.repository.get_outcomes(delivery_ids, request.as_of), request.success_event, request.as_of)
            secondary = latest_snapshots(self.repository.get_secondary_reports(delivery_ids, request.as_of), ("delivery_id", "metric"), request.as_of)
            arm_results = []
            contaminated = assignment_warning(rows)
            for arm_id, design in sorted(arms.items()):
                ids = {row["delivery_id"] for row in design}
                cohort = [row for row in deliveries if row["delivery_id"] in ids]
                if contaminated and len(ids) > 1:
                    # The same person can appear in both blocks. Keep the refill
                    # separate even if its observed conversion rate is attractive.
                    blocks = [{"delivery_id": d["delivery_id"],
                               **calculate_performance(request, [d], outcomes, secondary).public(request)}
                              for d in cohort]
                    arm_results.append({"arm_id": arm_id, "delivery_ids": sorted(ids),
                                        "ad_ids": sorted({d["ad_id"] for d in cohort}),
                                        "scope_ids": sorted({d["scope_id"] for d in cohort}),
                                        "complete_delivery_coverage": len(ids) == len(cohort),
                                        "pooled": False, "blocks": blocks,
                                        "source_ids": [s for b in blocks for s in b["source_ids"]]})
                    continue
                performance = calculate_performance(request, cohort, outcomes, secondary)
                observed = {"arm_id": arm_id, "delivery_ids": sorted(ids),
                            "ad_ids": sorted({row["ad_id"] for row in cohort}),
                            "scope_ids": sorted({row["scope_id"] for row in cohort}),
                            **performance.public(request)}
                observed["complete_delivery_coverage"] = len(cohort) == len(ids)
                arm_results.append(observed)
                bound = bounds.get(next(iter(ids))) if len(ids) == 1 else None
                if bound:
                    observed["uncertainty"] = bound
            design_complete = (len(arms) >= 2 and len({r["delivery_id"] for r in rows}) == len(rows)
                               and all(row["complete_delivery_coverage"] for row in arm_results))
            result.append({
                "status": "analyzed", "comparison_id": comparison_id, "arms": sorted(arms),
                "varied": sorted({row["changed_element"] for row in rows}),
                "held_fixed": sorted({row["held_fixed"] for row in rows}),
                "assignment_methods": sorted({row["assignment_method"] for row in rows}),
                "assignment_warning": contaminated,
                "design_complete_at_cutoff": design_complete,
                "arm_results": arm_results, "rejected_outcome_reports": rejected,
            })
        return result

    @staticmethod
    def _references(request: MarketingRequest, evidence: dict, candidates: list, comparisons: list[dict]) -> list[dict]:
        refs = {
            request.case_id: "Request objective, remaining budget, success event, secondary rule, and evidence cutoff.",
            evidence["brief"]["source_id"]: f"Shared qualifying outcome definition for {request.campaign_id}; request budget controls this decision.",
        }
        for field, label in (("economic_terms", "Signed contribution schedule including offer credits"),
                             ("uncertainty", "Fixed cohort, adjudicated count and worst-case authorization"),
                             ("forecast", "Signed booking and projection rules")):
            if any(field in c.details for c in candidates):
                refs[request.case_id] += f" {label}."
        for candidate in candidates:
            refs[candidate.ad["ad_id"]] = "Catalog identity, campaign ownership, caption and CTA."
            refs[candidate.scope["scope_id"]] = "Exact case audience, market, channel, device, eligibility and shared scope cap."
            if candidate.limit:
                refs[candidate.limit["limit_id"]] = "Latest published and effective variant spend/capacity limit at as_of."
                if candidate.details.get("forecast", {}).get("method") == "floor_historical_yield":
                    refs[candidate.limit["limit_id"]] += " " + candidate.limit["reason"]
            for audit_id in candidate.details.get("live_mode_audit", {}).get("source_ids", []):
                refs[audit_id] = "Separate zero-misroute check for this delivery."
            for detail in candidate.performance.deliveries:
                refs[detail["delivery_id"]] = "Historical spend and delivery cohort used in the metric denominator."
                if detail["outcome_report_id"]:
                    refs[detail["outcome_report_id"]] = f"Selected {request.success_event} snapshot; status={detail['outcome_status']}."
                if detail["secondary_report_id"]:
                    refs[detail["secondary_report_id"]] = f"Selected {request.secondary_metric} counts/window; status={detail['secondary_status']}."
        for comparison in comparisons:
            refs[comparison["comparison_id"]] = "Recorded arm assignments, varied elements, and held-fixed design; findings use both visible arms."
            for arm in comparison["arm_results"]:
                for source_id in arm["source_ids"]:
                    refs.setdefault(source_id, f"Evidence for {comparison['comparison_id']} {arm['arm_id']}.")
        return [{"source_id": key, "detail": value} for key, value in sorted(refs.items())]
