"""Migrations reuse a supplied connection; credentials are never in alembic.ini."""

from alembic import context

from app.config import load_settings
from app.database import build_engine
from app.models import Base


def migrate(connection):
    context.configure(connection=connection, target_metadata=Base.metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    context.configure(dialect_name="postgresql", literal_binds=True, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
elif context.config.attributes.get("connection") is not None:
    migrate(context.config.attributes["connection"])
else:
    engine = build_engine(load_settings())
    try:
        with engine.begin() as connection:
            migrate(connection)
    finally:
        engine.dispose()
