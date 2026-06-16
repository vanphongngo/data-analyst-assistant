"""SQL-over-HTTP gateway for the analytics Postgres.

AgentBase runtime endpoints only proxy HTTP, so other runtimes cannot speak
the Postgres wire protocol to this container. This API is the bridge:
the analyst agent loads data and runs queries through it. All routes require
the X-API-Key header (DB_API_KEY env).
"""

import datetime
import decimal
import os
import re
import uuid

import psycopg2
import psycopg2.extras
import psycopg2.pool
from fastapi import Depends, FastAPI, HTTPException, Header
from pydantic import BaseModel

DB_API_KEY = os.environ.get("DB_API_KEY", "")
DSN = "dbname=analytics user=analytics host=127.0.0.1 port=5432"
IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")

pool = psycopg2.pool.SimpleConnectionPool(1, 5, DSN)
app = FastAPI(title="Analytics DB API")


def require_key(x_api_key: str = Header(default="")):
    if not DB_API_KEY or x_api_key != DB_API_KEY:
        raise HTTPException(status_code=401, detail="invalid or missing X-API-Key")


def jsonable(v):
    if isinstance(v, (datetime.datetime, datetime.date, datetime.time)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, (bytes, memoryview)):
        return "<binary>"
    return v


def run(fn):
    conn = pool.getconn()
    try:
        result = fn(conn)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        pool.putconn(conn)


@app.on_event("startup")
def init_meta():
    def _init(conn):
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS _data_dictionary (
                    table_name text PRIMARY KEY,
                    description text,
                    columns_json jsonb DEFAULT '{}'::jsonb,
                    updated_at timestamptz DEFAULT now()
                );
                CREATE TABLE IF NOT EXISTS _dashboards (
                    uid text PRIMARY KEY,
                    title text,
                    spec jsonb,
                    updated_at timestamptz DEFAULT now()
                );
            """)
    run(_init)


@app.get("/healthz")
def healthz():
    def _ping(conn):
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            return cur.fetchone()[0]
    return {"status": "ok", "db": run(_ping)}


class QueryReq(BaseModel):
    sql: str
    max_rows: int = 500


@app.post("/query", dependencies=[Depends(require_key)])
def query(req: QueryReq):
    """Read-only query. Enforced by a READ ONLY transaction, not regex."""
    def _q(conn):
        with conn.cursor() as cur:
            cur.execute("BEGIN TRANSACTION READ ONLY")
            try:
                cur.execute(req.sql)
                cols = [d[0] for d in cur.description] if cur.description else []
                rows = cur.fetchmany(req.max_rows) if cur.description else []
                return {
                    "columns": cols,
                    "rows": [[jsonable(v) for v in r] for r in rows],
                    "row_count": len(rows),
                }
            finally:
                cur.execute("ROLLBACK")
    try:
        return run(_q)
    except psycopg2.Error as e:
        raise HTTPException(status_code=400, detail=str(e).strip())


class ExecReq(BaseModel):
    sql: str
    params: list | None = None


@app.post("/exec", dependencies=[Depends(require_key)])
def exec_sql(req: ExecReq):
    """Write/DDL statement (internal use by the analyst agent)."""
    def _e(conn):
        with conn.cursor() as cur:
            cur.execute(req.sql, req.params)
            return {"status": "ok", "rowcount": cur.rowcount}
    try:
        return run(_e)
    except psycopg2.Error as e:
        raise HTTPException(status_code=400, detail=str(e).strip())


class LoadReq(BaseModel):
    table: str
    columns: list[str]
    rows: list[list]


@app.post("/load", dependencies=[Depends(require_key)])
def load(req: LoadReq):
    """Bulk insert rows into an existing table."""
    if not IDENT_RE.match(req.table):
        raise HTTPException(status_code=400, detail=f"invalid table name: {req.table}")
    for c in req.columns:
        if not IDENT_RE.match(c):
            raise HTTPException(status_code=400, detail=f"invalid column name: {c}")

    def _load(conn):
        with conn.cursor() as cur:
            cols = ", ".join(f'"{c}"' for c in req.columns)
            psycopg2.extras.execute_values(
                cur,
                f'INSERT INTO "{req.table}" ({cols}) VALUES %s',
                req.rows,
                page_size=1000,
            )
            return {"status": "ok", "inserted": len(req.rows)}
    try:
        return run(_load)
    except psycopg2.Error as e:
        raise HTTPException(status_code=400, detail=str(e).strip())


@app.get("/schema", dependencies=[Depends(require_key)])
def schema():
    """User tables with columns, row counts, and data-dictionary notes."""
    def _s(conn):
        with conn.cursor() as cur:
            cur.execute("""
                SELECT table_name, column_name, data_type
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name NOT LIKE '\\_%%'
                ORDER BY table_name, ordinal_position
            """)
            tables: dict[str, list] = {}
            for t, c, d in cur.fetchall():
                tables.setdefault(t, []).append({"name": c, "type": d})

            counts = {}
            for t in tables:
                cur.execute(f'SELECT count(*) FROM "{t}"')
                counts[t] = cur.fetchone()[0]

            cur.execute("SELECT table_name, description, columns_json FROM _data_dictionary")
            dictionary = {r[0]: {"description": r[1], "columns": r[2]} for r in cur.fetchall()}

        return {
            "tables": [
                {
                    "name": t,
                    "columns": cols,
                    "row_count": counts[t],
                    "dictionary": dictionary.get(t),
                }
                for t, cols in tables.items()
            ]
        }
    return run(_s)
