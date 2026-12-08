from collections.abc import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings


class Base(DeclarativeBase):
    pass


_IS_SQLITE = settings.database_url.startswith("sqlite")

engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False} if _IS_SQLITE else {},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

if _IS_SQLITE:
    # BEGIN IMMEDIATE: serialize reserve/unreserve idempotency replay on SQLite (DEFERRED races
    # IntegrityError losers). Other engines rely on row locks + unique constraints instead.
    @event.listens_for(engine, "begin")
    def _sqlite_begin_immediate(conn) -> None:  # pragma: no cover - engine hook
        conn.exec_driver_sql("BEGIN IMMEDIATE")



def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def reset_db() -> None:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
