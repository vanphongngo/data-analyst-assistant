#!/bin/bash
# Continuous persistence: every BACKUP_INTERVAL seconds dump both databases
# and, when the content actually changed, push to the registry as the OCI
# artifact <repo>:latest. The previous backup is re-tagged :prev first, so one
# bad push never destroys the last good state. RPO = BACKUP_INTERVAL.
source /opt/dataplane/backup_lib.sh
INTERVAL="${BACKUP_INTERVAL:-180}"

if [ -z "$REG" ] || [ -z "$REG_USER" ] || [ -z "$REG_PASS" ]; then
  blog "no registry credentials — persistence disabled"; sleep infinity
fi
until [ -f "$STATUS_FILE" ]; do sleep 2; done
if [ "$(cat "$STATUS_FILE")" = "failed" ]; then
  blog "bootstrap could not verify the existing backup — pushes DISABLED to protect it"
  sleep infinity
fi

last_key=""
while :; do
  sleep "$INTERVAL"
  key=$(change_key) || { blog "change-key failed"; continue; }
  [ "$key" = "$last_key" ] && continue
  make_dump /tmp/backup.tar || { blog "dump failed"; continue; }
  digest="sha256:$(sha256sum /tmp/backup.tar | cut -d' ' -f1)"
  size=$(stat -c%s /tmp/backup.tar)

  token=$(reg_token push,pull) || { blog "token failed"; continue; }

  # keep the previous backup reachable as :prev (manifest re-tag, blobs shared)
  prev=$(reg_manifest "$token" latest 2>/dev/null) \
    && { echo "$prev" > /tmp/prev-manifest.json; reg_push_manifest "$token" prev /tmp/prev-manifest.json \
         || blog "warn: prev re-tag failed"; }

  printf '{}' > /tmp/cfg.json
  cfg_digest="sha256:$(sha256sum /tmp/cfg.json | cut -d' ' -f1)"
  if ! reg_push_blob "$token" /tmp/backup.tar "$digest" \
     || ! reg_push_blob "$token" /tmp/cfg.json "$cfg_digest"; then
    blog "blob push failed"; rm -f /tmp/backup.tar; continue
  fi
  cat > /tmp/manifest.json <<MAN
{"schemaVersion": 2,
 "mediaType": "application/vnd.oci.image.manifest.v1+json",
 "config": {"mediaType": "application/vnd.oci.empty.v1+json", "digest": "$cfg_digest", "size": 2},
 "layers": [{"mediaType": "application/gzip", "digest": "$digest", "size": $size,
             "annotations": {"org.opencontainers.image.title": "dataplane-backup.tar",
                             "org.opencontainers.image.created": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"}}]}
MAN
  if reg_push_manifest "$token" latest /tmp/manifest.json; then
    blog "pushed backup $digest ($((size / 1024)) KiB)"
    last_key="$key"
  else
    blog "manifest push failed"
  fi
  rm -f /tmp/backup.tar
done
