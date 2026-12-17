"""Database access: one engine per process, and one way to run a transaction."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy import Connection, Engine, create_engine, text

from ledger.config import Settings

# set_config(..., is_local => true) is SET LOCAL, but accepts bind parameters.
_SET_TIMEOUTS = text(
    "SELECT set_config('lock_timeout', :lock_timeout, true),"
    " set_config('statement_timeout', :statement_timeout, true)"
)


@dataclass(frozen=True)
class Database:
    engine: Engine
    lock_timeout_ms: int
    statement_timeout_ms: int

    @classmethod
    def from_settings(cls, settings: Settings) -> "Database":
        engine = create_engine(
            settings.database_url.get_secret_value(),
            isolation_level="READ COMMITTED",
            pool_pre_ping=True,
        )
        return cls(engine, settings.db_lock_timeout_ms, settings.db_statement_timeout_ms)

    @contextmanager
    def transaction(self) -> Iterator[Connection]:
        """BEGIN; SET LOCAL timeouts; yield; COMMIT, or ROLLBACK if the block raises."""
        with self.engine.begin() as conn:
            conn.execute(
                _SET_TIMEOUTS,
                {
                    "lock_timeout": f"{self.lock_timeout_ms}ms",
                    "statement_timeout": f"{self.statement_timeout_ms}ms",
                },
            )
            yield conn
