FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl wget gnupg nginx supervisor \
    postgresql postgresql-contrib \
    python3 python3-venv \
    adduser libfontconfig1 musl \
    && rm -rf /var/lib/apt/lists/*

ARG GRAFANA_VERSION=11.5.2
RUN wget -q https://dl.grafana.com/oss/release/grafana_${GRAFANA_VERSION}_amd64.deb -O /tmp/grafana.deb \
    && apt-get update && apt-get install -y --no-install-recommends /tmp/grafana.deb \
    && rm /tmp/grafana.deb && rm -rf /var/lib/apt/lists/*

COPY dbapi-requirements.txt /opt/dbapi/requirements.txt
RUN python3 -m venv /opt/dbapi/venv \
    && /opt/dbapi/venv/bin/pip install --no-cache-dir -r /opt/dbapi/requirements.txt
COPY db_api.py /opt/dbapi/db_api.py

# Bake an initialized Postgres cluster (roles + databases) into the image.
COPY pg_init.sh /tmp/pg_init.sh
RUN bash /tmp/pg_init.sh && rm /tmp/pg_init.sh

COPY provisioning/datasources/analytics.yaml /etc/grafana/provisioning/datasources/analytics.yaml
COPY nginx.conf /etc/nginx/nginx.conf
COPY supervisord.conf /etc/supervisor/conf.d/dataplane.conf

# Persistence layer: boot-time restore from the container registry + periodic
# dump-and-push daemon (the registry is the only durable store on AgentBase).
COPY backup_lib.sh bootstrap.sh backup_loop.sh wait_ready.sh /opt/dataplane/
RUN chmod +x /opt/dataplane/*.sh

ENV GF_SERVER_HTTP_PORT=3000 \
    GF_SERVER_HTTP_ADDR=127.0.0.1 \
    GF_DATABASE_TYPE=postgres \
    GF_DATABASE_HOST=127.0.0.1:5432 \
    GF_DATABASE_NAME=grafana \
    GF_DATABASE_USER=grafana \
    GF_DATABASE_SSL_MODE=disable \
    GF_AUTH_ANONYMOUS_ENABLED=true \
    GF_AUTH_ANONYMOUS_ORG_ROLE=Viewer \
    GF_SECURITY_ALLOW_EMBEDDING=true \
    GF_USERS_ALLOW_SIGN_UP=false \
    GF_ANALYTICS_REPORTING_ENABLED=false \
    GF_PATHS_DATA=/var/lib/grafana \
    GF_PATHS_LOGS=/var/log/grafana \
    GF_PATHS_PLUGINS=/var/lib/grafana/plugins \
    GF_PATHS_PROVISIONING=/etc/grafana/provisioning

EXPOSE 8080
CMD ["/usr/bin/supervisord", "-n", "-c", "/etc/supervisor/supervisord.conf"]
