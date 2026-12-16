#!/bin/sh
# Runs once, as the bootstrap superuser, when the Postgres data volume is first created
# (docker-entrypoint-initdb.d). The same script bootstraps the test containers.
#
#   ledger_owner  owns the database and every table; runs migrations
#   ledger_app    what the API connects as; migrations grant it only what it needs
set -eu

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
    --set=owner_password="$LEDGER_OWNER_PASSWORD" \
    --set=app_password="$LEDGER_APP_PASSWORD" \
    --set=dbname="$POSTGRES_DB" <<'SQL'
CREATE ROLE ledger_owner LOGIN PASSWORD :'owner_password';
CREATE ROLE ledger_app LOGIN PASSWORD :'app_password';
ALTER DATABASE :"dbname" OWNER TO ledger_owner;
SQL
