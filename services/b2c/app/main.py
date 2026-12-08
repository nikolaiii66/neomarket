from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.cancel_worker import start_cancel_worker, stop_cancel_worker
from app.db import Base, engine, ensure_columns
from app.routes import router


@asynccontextmanager
async def lifespan(_app: FastAPI):
    from app.config import settings

    if settings.cancel_worker_enabled:
        start_cancel_worker(interval_seconds=settings.cancel_worker_interval_seconds)
    try:
        yield
    finally:
        stop_cancel_worker()


app = FastAPI(title="NeoMarket B2C API", version="0.1.0", lifespan=lifespan)
app.include_router(router)

Base.metadata.create_all(bind=engine)
ensure_columns(engine)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    path = request.url.path.rstrip("/")
    if request.method in {"POST", "PATCH"} and (path == "/api/v1/cart/items" or path.startswith("/api/v1/cart/items/")):
        return JSONResponse(
            status_code=400,
            content={"code": "INVALID_REQUEST", "message": "Invalid cart item request"},
        )
    if request.method == "POST" and path == "/api/v1/auth/login":
        return JSONResponse(
            status_code=400,
            content={"code": "INVALID_REQUEST", "message": "email and password are required"},
        )
    # OpenAPI BadRequest (400 Error) for malformed bodies; cart/business problems stay 422.
    if request.method == "POST" and path == "/api/v1/orders":
        return JSONResponse(
            status_code=400,
            content={"code": "INVALID_REQUEST", "message": "Invalid order request body"},
        )
    return JSONResponse(
        status_code=422,
        content={"code": "validation_error", "message": str(exc.errors())},
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(_: Request, exc: HTTPException):
    detail = exc.detail
    if isinstance(detail, dict):
        return JSONResponse(status_code=exc.status_code, content=jsonable_encoder(detail))
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": "error", "message": str(detail)},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(_: Request, exc: Exception):
    if isinstance(exc, HTTPException):
        return await http_exception_handler(_, exc)
    return JSONResponse(
        status_code=500,
        content={"code": "INTERNAL_ERROR", "message": "Internal server error"},
    )
