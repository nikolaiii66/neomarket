from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.db import Base, engine
from app.routes import router

app = FastAPI(title="NeoMarket B2B API", version="0.1.0")
app.include_router(router)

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
    # Canon/DoD: product/SKU create field issues → 400 INVALID_REQUEST.
    if request.method == "POST" and path.endswith("/api/v1/products"):
        # Missing/invalid description stays a plain 422 (mentor feedback on US-B2B-01).
        if "description" not in fields and fields & {"category_id", "images", "title"}:
            if "category_id" in fields:
                message = "category_id must be a valid UUID"
            elif "images" in fields:
                message = "Invalid images"
            else:
                message = "Invalid request"
            return JSONResponse(
                status_code=400,
                content={"code": "INVALID_REQUEST", "message": message},
            )
    if request.method == "POST" and path.endswith("/api/v1/skus"):
        if "images" in fields:
            return JSONResponse(
                status_code=400,
                content={"code": "INVALID_REQUEST", "message": "At least one image is required"},
            )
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
