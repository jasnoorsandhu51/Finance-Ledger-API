"""Database access: one engine per process, and one way to run a transaction."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from psycopg import errors as pg_errors
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.exc import OperationalError

from ledger.config import Settings
from ledger.errors import LockTimeoutError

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
            # Without it, connecting to an unreachable host waits for the OS TCP timeout.
            connect_args={"connect_timeout": settings.db_connect_timeout_s},
        )
        return cls(engine, settings.db_lock_timeout_ms, settings.db_statement_timeout_ms)

    @contextmanager
    def transaction(self) -> Iterator[Connection]:
        """BEGIN; SET LOCAL timeouts; yield; COMMIT, or ROLLBACK if the block raises.

        A lock wait that hits lock_timeout becomes LockTimeoutError (503, Retry-After).
        """
        try:
            with self.engine.begin() as conn:
                self._set_timeouts(conn, self.statement_timeout_ms)
                yield conn
        except OperationalError as exc:
            if isinstance(exc.orig, pg_errors.LockNotAvailable):
                raise LockTimeoutError() from exc
            raise

    @contextmanager
    def snapshot(self) -> Iterator[Connection]:
        """A read-only REPEATABLE READ transaction: every statement sees the same data.

        For whole-ledger reads (reconciliation) that must be consistent while writes go
        on. No statement timeout: a full scan may take a while, and it blocks no writer.
        """
        with self.engine.connect() as conn:
            conn = conn.execution_options(isolation_level="REPEATABLE READ")
            with conn.begin():
                conn.execute(text("SET TRANSACTION READ ONLY"))
                self._set_timeouts(conn, 0)  # 0 = no limit
                yield conn  # read-only, so the COMMIT on exit only releases the snapshot

    def _set_timeouts(self, conn: Connection, statement_timeout_ms: int) -> None:
        conn.execute(
            _SET_TIMEOUTS,
            {
                "lock_timeout": f"{self.lock_timeout_ms}ms",
                "statement_timeout": f"{statement_timeout_ms}ms",
            },
        )
