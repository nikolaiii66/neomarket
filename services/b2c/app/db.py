from collections.abc import Generator

from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings


class Base(DeclarativeBase):
    pass


engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False} if settings.database_url.startswith("sqlite") else {},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def reset_db() -> None:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def ensure_columns(bind: Engine) -> list[str]:
    """Adds columns that models gained after a table was first created (create_all never alters tables).

    Only additive changes: a missing column is added as NULL-able, or with the model's scalar default when
    the model says NOT NULL, so rows that already exist (e.g. old orders) stay readable.
    """
    added: list[str] = []
    inspector = inspect(bind)
    existing_tables = set(inspector.get_table_names())
    with bind.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if table.name not in existing_tables:
                continue
            present = {c["name"] for c in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in present:
                    continue
                ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {column.type.compile(bind.dialect)}'
                default = getattr(column.default, "arg", None) if column.default is not None else None
                if not column.nullable and isinstance(default, (int, float, str, bool)):
                    literal = int(default) if isinstance(default, bool) else default
                    ddl += " NOT NULL DEFAULT " + (f"'{literal}'" if isinstance(literal, str) else str(literal))
                conn.execute(text(ddl))
                added.append(f"{table.name}.{column.name}")
    return added
