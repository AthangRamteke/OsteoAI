"""
security.py
=======================================================================
Deployment hardening for the OsteoAI API (v1.1 hardening, R3/R4/R5/R7/R11/R12).
R5 rate limiting lives in app/rate_limit.py and is wired in install().

Run mode
--------
OSTEOAI_ENV selects the mode. Anything other than "development"/"dev"
(including unset) means PRODUCTION, so a forgotten setting fails safe.

    production   - CORS: only the exact production Vercel origins
                   (or CORS_ORIGINS, which must be exact https origins)
                 - /docs, /redoc, /openapi.json disabled
    development  - CORS additionally allows http://localhost:<port> and
                   http://127.0.0.1:<port> (Vite picks the next free port)
                 - interactive API docs available

Nothing here changes predictions, request/response schemas or the
status codes of existing successful requests.
=======================================================================
"""

from __future__ import annotations

import logging
import os
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger("osteoai.errors")

# ---------------------------------------------------------------------
# Mode
# ---------------------------------------------------------------------


def app_env() -> str:
    raw = os.getenv("OSTEOAI_ENV", "").strip().lower()
    return "development" if raw in {"development", "dev"} else "production"


def is_development() -> bool:
    return app_env() == "development"


# ---------------------------------------------------------------------
# R3 - CORS
# ---------------------------------------------------------------------

# Verified production Vercel origins (project "osteo-ai").
PRODUCTION_ORIGINS = (
    "https://osteo-ai-ten.vercel.app",
    "https://osteo-ai-osteo-ai.vercel.app",
)

# Development only: any port on the local machine.
DEV_ORIGIN_REGEX = r"http://(localhost|127\.0\.0\.1)(:\d+)?"


def _exact_https_origins(raw: str) -> list[str]:
    """Parse CORS_ORIGINS; keep only exact https origins (no wildcard, no path)."""

    origins: list[str] = []

    for item in raw.split(","):
        origin = item.strip().rstrip("/")

        if not origin:
            continue

        if (
            not origin.startswith("https://")
            or "*" in origin
            or "/" in origin[len("https://"):]
        ):
            logging.getLogger("osteoai").warning(
                "Ignoring CORS_ORIGINS entry %r: must be an exact https origin.", origin
            )
            continue

        origins.append(origin)

    return origins


def cors_settings() -> dict:
    configured = _exact_https_origins(os.getenv("CORS_ORIGINS", ""))
    origins = configured or list(PRODUCTION_ORIGINS)

    return {
        "allow_origins": origins,
        "allow_origin_regex": DEV_ORIGIN_REGEX if is_development() else None,
    }


# ---------------------------------------------------------------------
# R4 - interactive docs
# ---------------------------------------------------------------------


def docs_settings() -> dict:
    if is_development():
        return {}  # FastAPI defaults: /docs, /redoc, /openapi.json

    return {"docs_url": None, "redoc_url": None, "openapi_url": None}


# ---------------------------------------------------------------------
# R7 - request body size cap
# ---------------------------------------------------------------------

MAX_BODY_BYTES = 1 * 1024 * 1024          # 1 MiB for JSON endpoints
MAX_UPLOAD_BYTES = 11 * 1024 * 1024       # document upload (app limit is 10 MB)
UPLOAD_PATHS = ("/api/extract-document",)
DRAIN_CEILING_BYTES = 64 * 1024 * 1024    # above this the connection is just answered and closed
# Same wording the app already shows for files over 10 MB.
UPLOAD_TOO_LARGE_DETAIL = "The document is too large. Please choose a file smaller than 10 MB."


class BodySizeLimitMiddleware:
    """
    Rejects request bodies above the limit with 413 before the app reads
    them. Checks Content-Length up front and also counts streamed bytes,
    so a chunked request cannot bypass the cap.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = (
            MAX_UPLOAD_BYTES
            if scope.get("path", "") in UPLOAD_PATHS
            else MAX_BODY_BYTES
        )

        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    await _send_json(send, 400, {"detail": "Invalid Content-Length header."})
                    return

                if declared > limit:
                    # Discard (never buffer) a moderately oversized body first, so the
                    # browser can read the 413 instead of seeing a reset connection.
                    if declared <= DRAIN_CEILING_BYTES:
                        while True:
                            message = await receive()
                            if message["type"] != "http.request" or not message.get("more_body"):
                                break
                    detail = (
                        UPLOAD_TOO_LARGE_DETAIL
                        if limit == MAX_UPLOAD_BYTES
                        else "Request body is too large."
                    )
                    await _send_json(send, 413, {"detail": detail})
                    return

        received = 0
        response_started = False

        async def limited_receive():
            nonlocal received
            message = await receive()

            if message["type"] == "http.request":
                received += len(message.get("body", b""))

                if received > limit:
                    raise _BodyTooLarge()

            return message

        async def tracking_send(message):
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _BodyTooLarge:
            if not response_started:
                await _send_json(send, 413, {"detail": "Request body is too large."})


class _BodyTooLarge(HTTPException):
    """
    Raised while the app streams the body. FastAPI's body parser re-raises
    HTTPException unchanged, so the client gets a normal 413 JSON response
    (with CORS headers). The middleware catches it only as a fallback.
    """

    def __init__(self):
        super().__init__(status_code=413, detail="Request body is too large.")


async def _send_json(send, status: int, body: dict, extra_headers: list | None = None) -> None:
    import json

    payload = json.dumps(body).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
                *(extra_headers or []),
                *_SECURITY_HEADERS,
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


# ---------------------------------------------------------------------
# R11 - safe generic errors, private server-side diagnostics
# ---------------------------------------------------------------------


def _attach_error_file_log() -> None:
    """
    Private diagnostics file (backend/logs/errors.log, git-ignored, rotated
    5 x 1 MB): reference id, location, exception type and traceback only -
    never request bodies. Errors still also reach the console via the
    "osteoai" logger. Failure to open the file never breaks the app.
    """

    from logging.handlers import RotatingFileHandler
    from pathlib import Path

    if any(isinstance(h, RotatingFileHandler) for h in logger.handlers):
        return

    try:
        log_dir = Path(__file__).resolve().parents[1] / "logs"
        log_dir.mkdir(exist_ok=True)
        handler = RotatingFileHandler(log_dir / "errors.log", maxBytes=1_000_000,
                                      backupCount=5, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        handler.setLevel(logging.WARNING)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    except OSError:
        pass


_attach_error_file_log()


def error_reference() -> str:
    return uuid.uuid4().hex[:12]


def log_internal_error(where: str, exc: BaseException) -> str:
    """Log the full exception server-side and return a reference id for the client."""

    ref = error_reference()
    logger.error("Internal error ref=%s in %s: %s", ref, where, type(exc).__name__, exc_info=exc)
    return ref


def generic_error_detail(message: str, ref: str) -> str:
    return f"{message} Please try again. (Reference: {ref})"


async def _unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
    ref = log_internal_error(f"{request.method} {request.url.path}", exc)
    return JSONResponse(
        status_code=500,
        content={"detail": generic_error_detail("An internal error occurred.", ref)},
    )


# ---------------------------------------------------------------------
# R12 - security headers on every API response
# ---------------------------------------------------------------------

_SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"cross-origin-resource-policy", b"cross-origin"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
]
# The API only returns JSON / NDJSON, so it needs no scripts, styles or frames.
_API_CSP = (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'")
# Responses that can contain account or health data must not be cached.
_NO_STORE_PREFIXES = ("/auth", "/api/history", "/api/predict", "/api/simulate",
                      "/api/agent", "/api/extract-document")
_DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")


class SecurityHeadersMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")

        async def add_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}

                for name, value in _SECURITY_HEADERS:
                    if name not in present:
                        headers.append((name, value))

                # Swagger/ReDoc pages (development only) load scripts and styles.
                if not path.startswith(_DOCS_PATHS) and _API_CSP[0] not in present:
                    headers.append(_API_CSP)

                if path.startswith(_NO_STORE_PREFIXES) and b"cache-control" not in present:
                    headers.append((b"cache-control", b"no-store"))

                message = {**message, "headers": headers}

            await send(message)

        await self.app(scope, receive, add_headers)


# ---------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------


def install(app: FastAPI) -> None:
    """
    Register the error handler and hardening middleware.
    Call BEFORE adding CORSMiddleware, so CORS stays outermost and the
    frontend can read 413/4xx/5xx error bodies.
    """

    from app.rate_limit import RateLimitMiddleware

    app.add_exception_handler(Exception, _unhandled_exception)
    # R5: innermost, so 429s still get the body-size check, security headers and CORS.
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
