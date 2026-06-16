#!/bin/bash
# Build-time Postgres setup: create roles/databases and trust localhost.
# The cluster is baked into the image; runtime data is ephemeral by design.
set -euo pipefail

PGVER=$(ls /usr/lib/postgresql | head -1)
pg_ctlcluster "$PGVER" main start

until su postgres -c "pg_isready -q"; do sleep 1; done

su postgres -c "psql -v ON_ERROR_STOP=1 <<'SQL'
CREATE ROLE analytics LOGIN;
CREATE ROLE grafana LOGIN;
CREATE DATABASE analytics OWNER analytics;
CREATE DATABASE grafana OWNER grafana;
SQL"

HBA=$(su postgres -c "psql -tAc 'show hba_file'")
cat > "$HBA" <<'EOF'
local   all   all                 trust
host    all   all   127.0.0.1/32  trust
host    all   all   ::1/128       trust
EOF
chown postgres:postgres "$HBA"

pg_ctlcluster "$PGVER" main stop
echo "$PGVER" > /etc/pg_version
