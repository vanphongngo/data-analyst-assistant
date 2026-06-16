#!/bin/bash
# Shared registry-transport functions for the persistence layer.
# The container registry is the ONLY durable store reachable from AgentBase
# runtimes (no volumes, no managed DB, no object storage) — backups travel as
# OCI artifacts pushed/pulled with plain curl + the CR robot credentials.

BACKUP_REPO="${BACKUP_REPO:-111480-abp112128/data-plane-backup}"
REG="${BACKUP_REGISTRY_URL:-}"
REG_USER="${BACKUP_REGISTRY_USER:-}"
REG_PASS="${BACKUP_REGISTRY_PASS:-}"
STATUS_FILE=/run/dp-restore-status
READY_FILE=/run/dp-ready

blog() { echo "[backup] $(date -u +%H:%M:%S) $*"; }

reg_token() {  # $1 = scope actions (pull | push,pull)
  local hdr realm service
  hdr=$(curl -fsSI "https://$REG/v2/" 2>/dev/null | grep -i www-authenticate) || return 1
  realm=$(echo "$hdr" | sed -n 's/.*realm="\([^"]*\)".*/\1/p')
  service=$(echo "$hdr" | sed -n 's/.*service="\([^"]*\)".*/\1/p')
  curl -fsS -u "$REG_USER:$REG_PASS" \
    "$realm?service=$service&scope=repository:$BACKUP_REPO:${1:-pull}" \
    | python3 -c "import sys,json;print(json.load(sys.stdin)['token'])"
}

# Fetch manifest JSON for a tag to stdout. Returns 22 (curl -f) on 404.
reg_manifest() {  # $1 = token, $2 = tag
  curl -fsS -H "Authorization: Bearer $1" \
    -H "Accept: application/vnd.oci.image.manifest.v1+json" \
    "https://$REG/v2/$BACKUP_REPO/manifests/$2"
}

reg_pull_blob() {  # $1 = token, $2 = digest, $3 = out file
  curl -fsSL -H "Authorization: Bearer $1" \
    "https://$REG/v2/$BACKUP_REPO/blobs/$2" -o "$3"
}

reg_push_blob() {  # $1 = token, $2 = file, $3 = digest
  local up sep code
  up=$(curl -fsS -D - -o /dev/null -X POST -H "Authorization: Bearer $1" \
       "https://$REG/v2/$BACKUP_REPO/blobs/uploads/" | sed -n 's/^[Ll]ocation: //p' | tr -d '\r')
  [ -n "$up" ] || return 1
  case "$up" in /*) up="https://$REG$up";; esac
  sep="?"; case "$up" in *\?*) sep="&";; esac
  code=$(curl -fsS -o /dev/null -w '%{http_code}' -X PUT -H "Authorization: Bearer $1" \
        -H "Content-Type: application/octet-stream" \
        --data-binary @"$2" "$up${sep}digest=$3")
  [ "$code" = "201" ]
}

reg_push_manifest() {  # $1 = token, $2 = tag, $3 = manifest file
  local code
  code=$(curl -fsS -o /dev/null -w '%{http_code}' -X PUT -H "Authorization: Bearer $1" \
        -H "Content-Type: application/vnd.oci.image.manifest.v1+json" \
        --data-binary @"$3" "https://$REG/v2/$BACKUP_REPO/manifests/$2")
  [ "$code" = "201" ]
}

# Change-detection key: full-dump digests never stabilize because Grafana
# heartbeats (server_lock, auth tokens, sessions) churn constantly. What we
# actually care about preserving is analytics data + Grafana's durable state
# (dashboards, users, datasources, prefs) — hash only those.
GRAFANA_STABLE_TABLES='-t dashboard -t dashboard_version -t dashboard_provisioning -t data_source -t folder -t org -t org_user -t preferences -t star -t "\"user\""'

change_key() {
  # pg_dump emits a RANDOM "\restrict <token>" guard per run — drop those
  # lines or the key never stabilizes (they stay in real backups, where the
  # matching \unrestrict makes them self-consistent).
  {
    su postgres -c "pg_dump -d analytics"
    su postgres -c "pg_dump -d grafana --data-only $GRAFANA_STABLE_TABLES"
  } | sed -e '/^\\restrict /d' -e '/^\\unrestrict /d' | sha256sum | cut -d' ' -f1
}

# Dump of both databases (analytics + grafana — Grafana stores everything in
# Postgres). gzip -n drops timestamps; tar gets fixed metadata.
make_dump() {  # $1 = output .tar
  local d
  d=$(mktemp -d)
  su postgres -c "pg_dump -d analytics" | gzip -n > "$d/analytics.sql.gz" || { rm -rf "$d"; return 1; }
  su postgres -c "pg_dump -d grafana"   | gzip -n > "$d/grafana.sql.gz"   || { rm -rf "$d"; return 1; }
  tar --sort=name --mtime='@0' --owner=0 --group=0 -cf "$1" -C "$d" analytics.sql.gz grafana.sql.gz
  rm -rf "$d"
}

restore_dump() {  # $1 = backup .tar
  local d
  d=$(mktemp -d)
  tar -xf "$1" -C "$d" || { rm -rf "$d"; return 1; }
  [ -s "$d/analytics.sql.gz" ] && [ -s "$d/grafana.sql.gz" ] || { rm -rf "$d"; return 1; }
  su postgres -c "psql -q -c \"DROP DATABASE IF EXISTS analytics WITH (FORCE)\"" \
    && su postgres -c "psql -q -c \"CREATE DATABASE analytics OWNER analytics\"" \
    && gunzip -c "$d/analytics.sql.gz" | su postgres -c "psql -q -d analytics" \
    && su postgres -c "psql -q -c \"DROP DATABASE IF EXISTS grafana WITH (FORCE)\"" \
    && su postgres -c "psql -q -c \"CREATE DATABASE grafana OWNER grafana\"" \
    && gunzip -c "$d/grafana.sql.gz" | su postgres -c "psql -q -d grafana"
  local rc=$?
  rm -rf "$d"
  return $rc
}
