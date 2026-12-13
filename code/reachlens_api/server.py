"""Read-only local API. All campaign decisions go through CampaignAnalyzer."""

from collections import Counter
from functools import lru_cache
from pathlib import Path
import sqlite3

from fastapi import FastAPI, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from reachlens.analysis import CampaignAnalyzer
from reachlens.models import DatasetError, MarketingRequest
from reachlens.repository import DATABASES, DatasetRepository, load_requests
from reachlens.validation import validate_analysis
from reachlens.runtime import capture

from .schemas import (
    Analysis, AnalyzeInput, CampaignList, CampaignView, ErrorResponse, Health, RequestList, RequestView, Source,
)


DATASET = Path(__file__).resolve().parents[2] / "demo_inputs"


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


def create_app(dataset: str | Path = DATASET) -> FastAPI:
    directory = Path(dataset).resolve()
    app = FastAPI(title="ReachLens AI", version="1.0.0", responses={
        422: {"model": ErrorResponse, "description": "Invalid request"},
        500: {"model": ErrorResponse, "description": "Execution or validation failed"},
        503: {"model": ErrorResponse, "description": "Dataset unavailable"},
    })

    @lru_cache(maxsize=2)
    def requests(source: Source) -> dict[str, MarketingRequest]:
        filename = "sample_marketing_requests.csv" if source == "samples" else "marketing_requests.csv"
        return {request.case_id: request for request in load_requests(directory / filename)}

    @app.exception_handler(RequestValidationError)
    async def invalid_input(_, exc):
        return _error(422, "invalid_request", "Check the request fields, source, identifiers and pagination.")

    @app.exception_handler(HTTPException)
    async def http_error(_, exc):
        return _error(exc.status_code, "http_error", "This route or method is unavailable.")

    async def unavailable(_, exc):
        return _error(503, "dataset_unavailable", "The requested dataset is missing or invalid.")

    for error_type in (DatasetError, OSError, sqlite3.Error, UnicodeError):
        app.add_exception_handler(error_type, unavailable)

    @app.exception_handler(Exception)
    async def unexpected(_, exc):
        return _error(500, "execution_failed", "The operation could not be completed.")

    @app.get("/health")
    def health() -> Health:
        """Check the local evidence files without running an analysis or calling a model."""
        paths = ["marketing_requests.csv", *(name + ".sqlite" for name in DATABASES)]
        if not all((directory / path).is_file() for path in paths) or not (directory / "campaign_briefs").is_dir():
            raise DatasetError("Incomplete dataset")
        return Health(status="ok", version=app.version, service=app.title)

    @app.get("/campaigns")
    def campaigns(source: Source = "scored") -> CampaignList:
        """Campaigns with requests in this source, in campaign ID order."""
        counts = Counter(r.campaign_id for r in requests(source).values())
        items = []
        with DatasetRepository(directory) as repository:
            for campaign_id, count in sorted(counts.items()):
                brief = repository.get_brief(campaign_id)
                heading = brief["text"].splitlines()[0].removeprefix("# ").strip()
                brand, _, title = heading.partition(" · ")
                items.append(CampaignView(campaign_id=campaign_id, brand=brand, title=title or heading,
                                          request_count=count, brief_source_id=brief["source_id"]))
        return CampaignList(source=source, total=len(items), items=items)

    @app.get("/requests")
    def list_requests(source: Source = "scored", campaign_id: str | None = None,
                      offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)) -> RequestList:
        """Filter first, then paginate in the original request CSV order."""
        rows = [r for r in requests(source).values() if campaign_id is None or r.campaign_id == campaign_id]
        return RequestList(source=source, total=len(rows), offset=offset, limit=limit,
                           items=[RequestView.from_request(r) for r in rows[offset:offset + limit]])

    @app.post("/analyze", response_model=Analysis, response_model_exclude_unset=True,
              responses={404: {"model": ErrorResponse, "description": "Unknown case in this source"}})
    def analyze(body: AnalyzeInput):
        """Analyze one known request using its original cutoff, terms and budget."""
        request = requests(body.source).get(body.case_id)
        if request is None:
            return _error(404, "case_not_found", "No request with that case ID exists in the selected source.")
        # Keep connections within one sync worker. Never cache or share SQLite handles.
        with capture() as runtime, DatasetRepository(directory) as repository:
            result = CampaignAnalyzer(repository).analyze(request)
            errors = validate_analysis(request, result, repository)
        if errors:
            return _error(500, "validation_failed", "The proposed analysis failed a source or budget check.")
        if not body.include_trace:
            result.pop("retrieval_trace", None)
        else:
            result["runtime"] = runtime
        return Analysis(source=body.source, request=RequestView.from_request(request),
                        constraint_errors=errors, **result)

    return app
