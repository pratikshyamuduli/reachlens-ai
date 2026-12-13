"""Authenticated gateway for the ReachLens UI.

The internal analyzer uses only generated demo records. Its ASGI transport never
listens on a public port. Each data request requires a verified Firebase ID token.
"""

from contextlib import asynccontextmanager, closing
import sqlite3
import sys
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, Query
from fastapi.responses import JSONResponse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "code"))

from reachlens.repository import load_requests  # noqa: E402
from reachlens_api.server import create_app  # noqa: E402
from reachlens_eval.evaluator import Evaluator  # noqa: E402

from .auth import current_user  # noqa: E402

DATASET = ROOT / "demo_inputs"
SOURCES = {"scored": "marketing_requests.csv", "samples": "sample_marketing_requests.csv"}


def create_gateway(core=None) -> FastAPI:
    core = core or create_app(DATASET)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=core, raise_app_exceptions=False),
                               base_url="http://core", trust_env=False)

    @asynccontextmanager
    async def lifespan(app):
        async with client:
            yield

    app = FastAPI(lifespan=lifespan, title="ReachLens gateway", version="1.0.0", docs_url=None, redoc_url=None, openapi_url=None)
    # Validate all input tables at startup and reuse the read-only evidence index.
    evaluator = Evaluator(DATASET)

    def relay(response: httpx.Response) -> JSONResponse:
        return JSONResponse(status_code=response.status_code, content=response.json())

    @app.middleware("http")
    async def private_responses(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.get("/health")
    def health():
        if not (ROOT / "web/index.html").is_file() or not (ROOT / "web/main.dart.js").is_file():
            return JSONResponse({"status": "unavailable"}, status_code=503)
        try:
            with closing(sqlite3.connect((DATASET / "case_scopes.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("SELECT 1 FROM case_scopes LIMIT 1").fetchone():
                    return {"status": "ok", "mode": "synthetic"}
        except sqlite3.Error:
            pass
        return JSONResponse({"status": "unavailable"}, status_code=503)

    @app.get("/api/campaigns")
    async def campaigns(source: str = "scored", user=Depends(current_user)):
        return relay(await client.get("/campaigns", params={"source": source}))

    @app.get("/api/requests")
    async def requests_(source: str = "scored", campaign_id: str | None = None,
                        offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200),
                        user=Depends(current_user)):
        params = {"source": source, "offset": offset, "limit": limit}
        if campaign_id:
            params["campaign_id"] = campaign_id
        return relay(await client.get("/requests", params=params))

    @app.post("/api/analyze")
    async def analyze(body: dict, user=Depends(current_user)):
        case_id, source = body.get("case_id"), body.get("source", "scored")
        if not isinstance(source, str) or source not in SOURCES or not isinstance(case_id, str):
            return JSONResponse(status_code=422, content={"error": {"code": "invalid_request",
                                                                    "message": "Choose a source and case ID."}})
        response = await client.post("/analyze", json={"case_id": case_id, "source": source, "include_trace": True})
        if response.status_code != 200:
            return relay(response)
        analysis = response.json()
        request = next((r for r in load_requests(DATASET / SOURCES[source]) if r.case_id == case_id), None)
        verdict = evaluator.evaluate(request, analysis) if request else None
        analysis.pop("retrieval_trace", None)
        return {"analysis": analysis, "evaluation": verdict}

    return app


app = create_gateway()
