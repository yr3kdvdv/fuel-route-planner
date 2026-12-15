#!/bin/sh
# ADR 0001: one PostgreSQL server, five databases, one owner role each.
# Runs once, on an empty data volume. Passwords come from the environment (lab2/.env).
set -eu

for svc in import catalog vehicle planner trip; do
  var="$(echo "$svc" | tr a-z A-Z)_DB_PASSWORD"
  eval "pw=\${$var:?$var is not set}"
  psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
       -v role="${svc}_svc" -v db="${svc}_db" -v pw="$pw" <<'SQL'
CREATE ROLE :"role" LOGIN PASSWORD :'pw' NOSUPERUSER NOCREATEDB NOCREATEROLE CONNECTION LIMIT 10;
CREATE DATABASE :"db" OWNER :"role";
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE :"db" TO :"role";
SQL
  # Schema public belongs to the service role; nobody else may use it.
  psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "${svc}_db" -v role="${svc}_svc" <<'SQL'
ALTER SCHEMA public OWNER TO :"role";
REVOKE ALL ON SCHEMA public FROM PUBLIC;
SQL
done

# PostGIS only where it is needed (catalog), created by the superuser.
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname catalog_db \
     -c "CREATE EXTENSION IF NOT EXISTS postgis;"
# The maintenance database is not for services either.
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
     -c "REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;"
echo "frp: 5 databases and roles created"
