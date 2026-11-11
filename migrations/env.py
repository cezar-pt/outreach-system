from alembic import context
from app.schema import metadata
from app.config import Settings
from app.db import make_engine


def run(connection):
    context.configure(connection=connection, target_metadata=metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


if context.config.attributes.get("connection") is not None:
    run(context.config.attributes["connection"])
else:
    engine = make_engine(Settings.load().database_url)
    with engine.begin() as connection:
        run(connection)
    engine.dispose()
