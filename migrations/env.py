from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from ledger.config import MigrationSettings

config = context.config

# Only the CLI sets cmd_opts. When tests run alembic in-process, leave their logging alone.
if config.cmd_opts is not None and config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def database_url() -> str:
    # Tests pass the URL in explicitly; everyone else uses LEDGER_OWNER_DATABASE_URL.
    explicit = config.get_main_option("sqlalchemy.url")
    if explicit:
        return explicit
    return MigrationSettings().owner_database_url.get_secret_value()


def run_migrations_offline() -> None:
    """`alembic upgrade head --sql`: print the SQL instead of running it."""
    context.configure(url=database_url(), literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(database_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        # Postgres DDL is transactional: all pending migrations commit together or not at all.
        context.configure(connection=connection)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
