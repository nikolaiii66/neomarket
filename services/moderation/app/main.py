from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.db import Base, SessionLocal, engine, ensure_columns
from app.models import seed_blocking_reasons
from app.routes import router
from app.services import backfill_outbound_hard_block

app = FastAPI(title="NeoMarket Moderation API", version="0.1.0")
app.include_router(router)

Base.metadata.create_all(bind=engine)
ensure_columns(engine)
with SessionLocal() as session:
    seed_blocking_reasons(session)
    backfill_outbound_hard_block(session)


def _human_validation_message(errors: list) -> str:
    """Flat human message: loc + msg only — no pydantic input/ctx repr."""
    parts: list[str] = []
    for err in errors:
        loc_parts = [str(x) for x in err.get("loc", ()) if x != "body"]
        loc = ".".join(loc_parts)
        msg = str(err.get("msg") or "Invalid value")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) if parts else "Invalid request"


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_: Request, exc: RequestValidationError):
    # protocols moderation/openapi.yaml tickets/* — 400 BadRequest only.
    return JSONResponse(
        status_code=400,
        content={"code": "VALIDATION_ERROR", "message": _human_validation_message(exc.errors())},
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
