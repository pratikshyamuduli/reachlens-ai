"""HTTP contract shared by the FastAPI server and strict batch reader."""

from dataclasses import asdict
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from reachlens.models import MarketingRequest


Source = Literal["scored", "samples"]
Numeric = int | float
Identifier = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")]


class Schema(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False, extra="forbid")


class AnalyzeInput(Schema):
    case_id: Identifier
    source: Source = "scored"
    include_trace: bool = False


class RequestView(Schema):
    case_id: Identifier
    campaign_id: Identifier
    question: str
    as_of: str
    decision_deadline: str
    budget_usd: Numeric
    objective: str
    success_event: str
    outcome_value_usd: Numeric | None
    incentive_cost_usd: Numeric | None
    secondary_metric: str
    secondary_operator: str
    secondary_limit_pct: Numeric

    @classmethod
    def from_request(cls, request: MarketingRequest) -> "RequestView":
        # Convert only at the HTTP boundary. The analyzer uses the original Decimals.
        return cls(**{k: float(v) if isinstance(v, Decimal) else v for k, v in asdict(request).items()})


class CampaignView(Schema):
    campaign_id: Identifier
    brand: str
    title: str
    brief_source_id: str
    request_count: int


class CampaignList(Schema):
    source: Source
    total: int
    items: list[CampaignView]


class RequestList(Schema):
    source: Source
    total: int
    offset: int
    limit: int
    items: list[RequestView]


class Health(Schema):
    status: Literal["ok"]
    version: str
    service: str


class ErrorDetail(Schema):
    code: str
    message: str


class ErrorResponse(Schema):
    error: ErrorDetail


class Detail(Schema):
    # Preserve the core's policy-specific evidence and future creative fields.
    model_config = ConfigDict(extra="allow")


class Scope(Detail):
    scope_id: Identifier


class Allocation(Detail):
    ad_variant_id: Identifier
    scope: Scope
    allocation_usd: Numeric = Field(gt=0)


class Metric(Detail):
    name: str
    status: Literal["confirmed", "pending", "unavailable", "partial_window", "projected"]
    unit: str
    value: Numeric | None

    @model_validator(mode="after")
    def check_status(self):
        if self.status in {"pending", "unavailable"} and self.value is not None:
            raise ValueError("An unknown metric cannot have a numeric value")
        if self.status in {"confirmed", "projected"} and self.value is None:
            raise ValueError("A measured or projected metric must have a numeric value")
        return self


class Secondary(Metric):
    operator: str
    limit: Numeric
    meets_limit: bool | None

    @model_validator(mode="after")
    def check_limit(self):
        if self.status in {"pending", "unavailable"} and self.meets_limit is not None:
            raise ValueError("An unknown rate cannot establish a measured limit verdict")
        return self


class DecisionMetric(Detail):
    ad_variant_id: Identifier
    scope: Scope
    primary: Metric
    secondary: Secondary
    spend_usd: Numeric
    qualifying_outcomes: int | None
    bookable: bool
    blockers: list[str]
    forecast: dict[str, Any] | None = None
    uncertainty: dict[str, Any] | None = None


class Creative(Detail):
    ad_variant_id: Identifier | None
    element: str = Field(min_length=1)
    proposed_change: str = Field(min_length=1)
    reference: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    timestamp_ms: int | None = Field(default=None, ge=0)
    scope_id: Identifier | None = None
    cleared: bool | None = None


class Comparison(Detail):
    comparison_id: Identifier | None
    status: Literal["analyzed", "proposed"]
    arms: list[str]
    varied: list[str]
    held_fixed: list[str]
    finding: str | None = None
    decision_rule: str | None = None
    estimated_cost_usd: Numeric | None = None
    available_for_test_usd: Numeric | None = None
    fits_budget: bool | None = None
    fits_deadline: bool | None = None

    @model_validator(mode="after")
    def check_comparison(self):
        if self.status == "analyzed":
            if not self.comparison_id or not self.finding:
                raise ValueError("A recorded comparison needs its ID and result")
        elif (self.comparison_id is not None or len(set(self.arms)) != 2
              or not self.decision_rule or not self.varied or not self.held_fixed):
            raise ValueError("A proposed test needs two arms, a design and a decision rule")
        if self.estimated_cost_usd is not None:
            if (self.estimated_cost_usd < 0 or self.available_for_test_usd is None
                    or self.fits_budget != (self.estimated_cost_usd <= self.available_for_test_usd)):
                raise ValueError("The experiment budget check is inconsistent")
        return self


class EvidenceRef(Detail):
    source_id: str
    detail: str


class Runtime(Schema):
    started_at: str
    elapsed_ms: Numeric = Field(ge=0)
    model_calls: list[dict[str, Any]]


class Analysis(Schema):
    source: Source
    request: RequestView
    case_id: Identifier
    campaign_id: Identifier
    as_of: str
    stage: str
    submission_ready: bool
    allocation_policy: str
    allocations_json: list[Allocation]
    unallocated_budget_usd: Numeric = Field(ge=0)
    decision_metrics_json: list[DecisionMetric]
    creative_recommendations_json: list[Creative]
    comparisons_json: list[Comparison]
    evidence_refs_json: list[EvidenceRef]
    rationale: str = Field(min_length=1)
    rollout_options: list[dict[str, Any]]
    constraint_errors: list[str]
    unsupported_request_features: list[str]
    limitations: list[str]
    retrieval_trace: dict[str, Any] | None = None
    runtime: Runtime | None = None
