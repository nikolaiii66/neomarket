"""Background retry of CANCEL_PENDING unreserve when B2B recovers (OpenAPI worker backoff)."""

from __future__ import annotations

import logging
import threading
import time

from sqlalchemy.orm import Session, sessionmaker

from app.b2b_client import get_b2b_client
from app.db import engine
from app.services import process_pending_cancel_retries, process_pending_reserve_releases

logger = logging.getLogger(__name__)

_stop = threading.Event()
_thread: threading.Thread | None = None
_lock = threading.Lock()

# Short interval in tests; production can raise via env later.
DEFAULT_INTERVAL_SECONDS = 2.0


def run_cancel_retry_once(db: Session | None = None) -> list[str]:
    """Synchronously retry unreserve for every CANCEL_PENDING order. Returns cancelled order ids."""
    own_session = db is None
    if own_session:
        SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        db = SessionLocal()
    try:
        b2b = get_b2b_client()
        cancelled = process_pending_cancel_retries(db, b2b)
        dangling = process_pending_reserve_releases(db, b2b)
        if dangling:
            logger.info("cancel worker released dangling reserves for %s", dangling)
        return cancelled
    finally:
        if own_session:
            db.close()


def _loop(interval: float) -> None:
    while not _stop.wait(interval):
        try:
            cancelled = run_cancel_retry_once()
            if cancelled:
                logger.info("cancel worker finished unreserve for %s", cancelled)
        except Exception:
            logger.exception("cancel worker tick failed")


def start_cancel_worker(*, interval_seconds: float = DEFAULT_INTERVAL_SECONDS) -> None:
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _stop.clear()
        _thread = threading.Thread(target=_loop, args=(interval_seconds,), name="cancel-unreserve", daemon=True)
        _thread.start()


def stop_cancel_worker() -> None:
    global _thread
    with _lock:
        _stop.set()
        thread = _thread
        _thread = None
    if thread is not None:
        thread.join(timeout=5)
