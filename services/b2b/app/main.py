from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.db import Base, engine
from app.outbox import start_outbox_relay, stop_outbox_relay
from app.routes import router


@asynccontextmanager
async def lifespan(_app: FastAPI):
    Base.metadata.create_all(bind=engine)
    start_outbox_relay()
    try:
        yield
    finally:
        stop_outbox_relay()


app = FastAPI(title="NeoMarket B2B API", version="0.1.0", lifespan=lifespan)
app.include_router(router)

# Keep create_all for import-time / TestClient paths that skip lifespan startup.
Base.metadata.create_all(bind=engine)


def _field_names(errors: list[dict]) -> set[str]:
    names: set[str] = set()
    for err in errors:
        loc = err.get("loc") or ()
        for part in loc:
            if part not in {"body", "query", "path", "header"}:
                names.add(str(part))
    return names


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = exc.errors()
    fields = _field_names(errors)
    path = request.url.path.rstrip("/")
    if request.method == "POST" and path.endswith(("/moderation/events", "/events/moderation")):
        return JSONResponse(
            status_code=400,
            content={"code": "VALIDATION_ERROR", "message": f"Invalid moderation event: {sorted(fields)}"},
        )
    # Canon/DoD: product create remaps a few field issues → 400 INVALID_REQUEST.
    # Invalid image bodies stay 422 (OpenAPI request validation; mentor feedback on PR #14).
    if request.method == "POST" and path.endswith("/api/v1/products"):
        # description / images schema failures are plain 422.
        if not (fields & {"description", "images"}) and fields & {"category_id", "title"}:
            if "category_id" in fields:
                message = "category_id must be a valid UUID"
            else:
                message = "Invalid request"
            return JSONResponse(
                status_code=400,
                content={"code": "INVALID_REQUEST", "message": message},
            )
    # SKU create: OpenAPI lists only 201/403/422 — invalid images stay 422.
    return JSONResponse(
        status_code=422,
        content={"code": "validation_error", "message": str(errors)},
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(_: Request, exc: HTTPException):
    detail = exc.detail
    if isinstance(detail, dict):
        return JSONResponse(status_code=exc.status_code, content=detail)
    return JSONResponse(status_code=exc.status_code, content={"code": "error", "message": str(detail)})


@app.exception_handler(Exception)
async def unhandled_exception_handler(_: Request, exc: Exception):
    if isinstance(exc, HTTPException):
        return await http_exception_handler(_, exc)
    return JSONResponse(
        status_code=500,
        content={"code": "INTERNAL_ERROR", "message": "Internal server error"},
    )
