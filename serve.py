"""Single Render service. Only the authenticated gateway and the Flutter directory are public."""
import os
from pathlib import Path

from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from starlette.staticfiles import StaticFiles

from gateway.auth import PROJECT_ID

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"


def browser_options():
    key = os.environ.get("FIREBASE_WEB_API_KEY", "").strip()
    app_id = os.environ.get("FIREBASE_WEB_APP_ID", "").strip()
    parts = app_id.split(":")
    if not PROJECT_ID or not key or len(parts) != 4 or parts[0] != "1" or not parts[1].isdigit() or parts[2] != "web" or not parts[3]:
        raise RuntimeError("Set FIREBASE_WEB_API_KEY and FIREBASE_WEB_APP_ID for the configured Firebase project.")
    return {"apiKey": key, "appId": app_id, "messagingSenderId": parts[1],
            "projectId": PROJECT_ID, "authDomain": f"{PROJECT_ID}.firebaseapp.com"}


# Fail at boot on a partial deploy rather than presenting a broken login.
CONFIG = browser_options()
for name in ("index.html", "main.dart.js", "flutter_bootstrap.js", "canvaskit/canvaskit.wasm"):
    if not (WEB / name).is_file():
        raise RuntimeError("Incomplete Flutter bundle")
if not (ROOT / "demo_inputs" / "case_scopes.sqlite").is_file():
    raise RuntimeError("Run python build_demo.py before starting the web service.")

from gateway.app import app, DATASET, SOURCES
from reachlens.repository import load_requests

for filename in SOURCES.values():
    load_requests(DATASET / filename)


@app.get("/firebase-config.json")
def firebase_config():
    # These are the public web SDK fields. Never serialize the server environment.
    return JSONResponse(CONFIG, headers={"Cache-Control": "no-store"})


class FlutterFiles(StaticFiles):
    """File lookup is confined to web/. Never turn an API error or a missing asset into HTML."""

    async def get_response(self, path, scope):
        parts = Path(path).parts
        if any(part.startswith(".") for part in parts):
            raise HTTPException(404)
        if not parts or (parts[0] in {"login", "signup", "reset", "workspace", "campaign", "request"}
                         and not Path(path).suffix):
            path = "index.html"
        response = await super().get_response(path, scope)
        # Flutter writes stable filenames, so revalidate on each release.
        response.headers["Cache-Control"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return response


# Routes above this mount always take precedence. Never mount the internal ASGI application.
app.mount("/", FlutterFiles(directory=WEB), name="flutter")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.environ.get("BIND_HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "10000")), access_log=False)
