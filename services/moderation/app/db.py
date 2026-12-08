from collections.abc import Generator

from sqlalchemy import Column, create_engine, inspect, literal, text, update
from sqlalchemy.engine import Engine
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


def _scalar_default(column: Column):
    """Plain (non-callable) Python default of a model column, or None."""
    default = column.default
    if default is None or not getattr(default, "is_scalar", False):
        return None
    return default.arg


def ensure_columns(bind: Engine) -> list[str]:
    """Additive ALTER for columns models gained after create_all first ran."""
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
                ddl = (
                    f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" '
                    f"{column.type.compile(bind.dialect)}"
                )
                default = _scalar_default(column)
                if default is not None:
                    # Existing rows get the model default instead of NULL (J1: hard_block on old rows).
                    ddl += " DEFAULT " + str(
                        literal(default, type_=column.type).compile(
                            dialect=bind.dialect, compile_kwargs={"literal_binds": True}
                        )
                    )
                conn.execute(text(ddl))
                if default is not None:
                    conn.execute(
                        update(table).where(table.c[column.name].is_(None)).values({column.name: default})
                    )
                added.append(f"{table.name}.{column.name}")
    return added
