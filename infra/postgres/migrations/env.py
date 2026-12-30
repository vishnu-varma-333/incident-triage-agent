import os

from alembic import context
from sqlalchemy import create_engine

dsn = os.environ.get("TRIAGE_PG_DSN", "postgresql://triage:triage_local@localhost:5433/triage")
engine = create_engine(dsn.replace("postgresql://", "postgresql+psycopg://", 1))

with engine.connect() as connection:
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()
