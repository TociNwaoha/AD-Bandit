from alembic import context
from sqlalchemy import create_engine, pool

from adbandit.config import get_settings
from adbandit.models import Base

# Migrations run as the database owner, not as the restricted role the application uses.
engine = create_engine(get_settings().database_url, poolclass=pool.NullPool)
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
