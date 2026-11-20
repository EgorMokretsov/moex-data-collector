"""Explicit SQLAlchemy engine creation; importing this module does not connect."""

from pathlib import Path

from sqlalchemy import Engine, create_engine, text

from app.config import Settings

SCHEMA_REVISION = "0001_initial"


def build_engine(settings: Settings) -> Engine:
    """Prepare a PostgreSQL engine; the first connection is opened on use."""
    if not settings.database_url:
        raise ValueError("Set DATABASE_URL in .env before using PostgreSQL.")
    return create_engine(settings.database_url, pool_pre_ping=True)


def initialize_schema(engine: Engine) -> None:
    """Apply versioned migrations in one PostgreSQL transaction."""
    from alembic import command
    from alembic.config import Config

    if engine.dialect.name != "postgresql":
        raise ValueError("This collector requires PostgreSQL.")
    config = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    with engine.begin() as connection:
        connection.execute(text("SELECT pg_advisory_xact_lock(1457780824, 1)"))
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
