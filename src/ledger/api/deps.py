from typing import Annotated

from fastapi import Depends, Request

from ledger.db import Database


def get_db(request: Request) -> Database:
    db: Database = request.app.state.db
    return db


DatabaseDep = Annotated[Database, Depends(get_db)]
