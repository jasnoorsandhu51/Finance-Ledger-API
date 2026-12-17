"""ledger.tables must mirror what the migrations actually built."""

import pytest
from sqlalchemy import MetaData, Table, create_engine
from sqlalchemy.dialects import postgresql

from ledger.tables import metadata
from tests.pg import PgServer


@pytest.mark.parametrize("table", metadata.sorted_tables, ids=lambda t: t.name)
def test_table_definition_matches_database(clean_db: PgServer, table: Table) -> None:
    engine = create_engine(clean_db.sqlalchemy_url("ledger_owner"))
    try:
        actual = Table(table.name, MetaData(), autoload_with=engine)
    finally:
        engine.dispose()

    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]

    def shape(t: Table) -> dict[str, tuple[str, bool, bool]]:
        return {
            c.name: (c.type.compile(dialect=dialect), c.nullable is True, c.primary_key)
            for c in t.columns
        }

    assert shape(table) == shape(actual)
