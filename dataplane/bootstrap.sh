#!/bin/bash
# Boot-time restore. Every pod starts from the EMPTY cluster baked into the
# image, so: if the registry holds a backup, restore it BEFORE Grafana and
# db-api are allowed to start (they wait for /run/dp-ready). nginx is NOT
# gated — its static /health keeps the platform health check green while a
# large restore runs.
#
# Outcome is recorded in /run/dp-restore-status:
#   restored  — backup pulled and applied; pushes allowed
#   no-backup — registry reachable, no backup exists (fresh start); pushes allowed
#   failed    — could not determine/apply → serve empty BUT NEVER PUSH
#               (pushing would clobber the good backup with an empty database)
source /opt/dataplane/backup_lib.sh

finish() { echo "$1" > "$STATUS_FILE"; touch "$READY_FILE"; blog "bootstrap: $1"; exit 0; }

until su postgres -c "pg_isready -q"; do sleep 1; done
blog "postgres is up"

[ -n "$REG" ] && [ -n "$REG_USER" ] && [ -n "$REG_PASS" ] || finish no-backup

for attempt in 1 2 3 4 5; do
  token=$(reg_token pull) || { blog "token attempt $attempt failed"; sleep 5; continue; }
  manifest=$(reg_manifest "$token" latest 2>/dev/null)
  rc=$?
  if [ $rc -ne 0 ]; then
    # distinguish 404 (no backup yet) from transport errors
    code=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $token" \
      -H "Accept: application/vnd.oci.image.manifest.v1+json" \
      "https://$REG/v2/$BACKUP_REPO/manifests/latest")
    [ "$code" = "404" ] && finish no-backup
    blog "manifest attempt $attempt -> HTTP $code"; sleep 5; continue
  fi
  digest=$(echo "$manifest" | python3 -c "import sys,json;print(json.load(sys.stdin)['layers'][0]['digest'])") || { sleep 5; continue; }
  blog "restoring backup $digest"
  if reg_pull_blob "$token" "$digest" /tmp/restore.tar && restore_dump /tmp/restore.tar; then
    rm -f /tmp/restore.tar
    finish restored
  fi
  blog "restore attempt $attempt failed"
  rm -f /tmp/restore.tar
  sleep 5
done
finish failed
