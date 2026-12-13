"""Firebase ID-token verification. Tokens are checked server-side on every request."""

import hashlib
import math
import os
import time
from threading import Lock

import google.auth.transport.requests as google_requests
import requests
from fastapi import Header, HTTPException
from google.oauth2 import id_token

PROJECT_ID = os.environ.get("FIREBASE_PROJECT_ID", "reachlens-ai")
_session = requests.Session()
_transport = google_requests.Request(session=_session)
_cache: dict[str, tuple[float, dict]] = {}
_lock = Lock()


def verify_token(token: str) -> dict:
    """Return verified claims or raise ValueError. Verified tokens are cached until they expire."""
    if not token or len(token) > 16384 or any(c.isspace() for c in token):
        raise ValueError("invalid token format")
    now = time.time()
    # The cache never needs to retain a reusable bearer token.
    key = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with _lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    claims = id_token.verify_firebase_token(token, _transport, audience=PROJECT_ID)
    subject = claims.get("sub")
    expiry = float(claims["exp"])
    if (claims.get("iss") != f"https://securetoken.google.com/{PROJECT_ID}"
            or claims.get("aud") != PROJECT_ID or not isinstance(subject, str)
            or not subject.strip() or len(subject) > 128
            or not math.isfinite(expiry) or expiry <= time.time()):
        raise ValueError("invalid Firebase claims")
    with _lock:
        if len(_cache) > 1000:
            _cache.clear()
        _cache[key] = (expiry, claims)
    return claims


def current_user(authorization: str | None = Header(default=None)) -> dict:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "missing_token")
    try:
        return verify_token(token.strip())
    except Exception:  # signature, audience, expiry, certificate fetch: all deny
        raise HTTPException(401, "invalid_token") from None
