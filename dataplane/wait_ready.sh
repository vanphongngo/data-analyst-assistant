#!/bin/bash
# Gate a service behind the boot-time restore: Grafana and db-api must not
# touch Postgres until bootstrap.sh has finished (restoring into databases
# with live connections would fail / corrupt Grafana's view of its schema).
until [ -f /run/dp-ready ]; do sleep 0.5; done
exec "$@"
