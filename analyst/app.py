"""Data Analyst Agent — natural language → deep data exploration → Grafana dashboards.

Multi-agent pipeline (each stage uses the model best suited to it):
  PROFILER   on upload (and lazily for unknown tables): computes real column
             stats (distinct counts, ranges, top values) + an LLM-written data
             dictionary. These profiles are injected into every later prompt.
  PLANNER    routes each chat turn (with conversation memory) into
             chat / clarify / answer / analyze / create_dashboard / update_dashboard.
  EXPLORER   a ReAct loop: investigates the data with read-only SQL —
             distributions, ranges, join overlap, testing the aggregations it
             plans to chart — then reports an understanding + concrete findings.
  BUILDER    turns requirement + findings into polished panels: viz, units,
             one-line descriptions, and a "Key Insights" markdown block.
  VALIDATOR  runs every panel's SQL against the live DB; a fixer model
             repairs failures from the error message.
  VERIFIER   reviews the built dashboard (SQL + real result previews + the
             explorer's findings) against the requirement; if rejected, the
             builder revises once before publishing.
  RESPONDER  writes every chat reply naturally (full conversation context,
             user's language, concrete numbers) — no template text.

Conversation history lives in the data-plane Postgres (_conversations),
so context survives both chat turns and agent restarts.

The data plane (Postgres + Grafana + db-api) is a separate AgentBase runtime;
all communication with it is HTTPS because AgentBase endpoints only proxy HTTP.
"""

import asyncio
import contextlib
import contextvars
import csv
import datetime
import hashlib
import html as htmlmod
import hmac
import io
import json
import math
import os
import re
import secrets
import time
import unicodedata
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from core import (jlog, _nice_max, STYLE_GUIDE, strip_emoji, snap_to_brand, _snap_hex,
                  _rebuild_brand_colors)
from confluence import (conf_enabled, conf_doc_context, conf_create_page, conf_update_page,
                        conf_upload_images, conf_page_text, cx_table, cx_info_panel,
                        cx_status, cx_code, cx_expand, cx_callout, cx_kpi_strip,
                        md_to_storage, render_chart_svg, _cx, _cx_inline, _CHARTABLE_VIZ)
from prompts import (DOC_DRAFTER_RULES, DOC_REVIEWER_RULES, PLANNER_RULES,
                     _PLANNER_CONFLUENCE_NOTE, _PLANNER_TRIAGE_NOTE, _PLANNER_DEEP_NOTE,
                     EXPLORER_RULES, BUILDER_RULES,
                     SHOWCASE_BUILDER_NOTE, _DESIGNER_RULES_TMPL, QA_RULES, PROFILER_RULES,
                     STRUCTURE_RULES, CURATOR_RULES, _CURATOR_CONFLUENCE_NOTE,
                     PRODUCT_GUIDE, RESPONDER_RULES, SHOWCASE_QA_NOTE)

DATAPLANE_ENDPOINT = os.environ.get("DATAPLANE_ENDPOINT", "").rstrip("/")
DB_API_KEY = os.environ.get("DB_API_KEY", "")
GRAFANA_ADMIN_USER = os.environ.get("GRAFANA_ADMIN_USER", "admin")
GRAFANA_ADMIN_PASSWORD = os.environ.get("GRAFANA_ADMIN_PASSWORD", "")
GRAFANA_EDITOR_USER = os.environ.get("GRAFANA_EDITOR_USER", "editor")
GRAFANA_EDITOR_PASSWORD = os.environ.get("GRAFANA_EDITOR_PASSWORD", "")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "https://maas-llm-aiplatform-hcm.api.vngcloud.vn/v1")
PORT = int(os.environ.get("PORT", "8080"))

# Fixed test accounts ("user:pass,user:pass" — secrets stay in the env file,
# never in code or version control). No signup by design.
APP_AUTH_SECRET = os.environ.get("APP_AUTH_SECRET", "")
APP_USERS: dict[str, str] = {}
for _acct in os.environ.get("APP_USERS", "").split(","):
    if ":" in _acct:
        _u, _p = _acct.split(":", 1)
        if re.match(r"^[a-zA-Z0-9_-]{1,32}$", _u.strip()) and _p:
            APP_USERS[_u.strip()] = _p

# Self-service accounts created via /api/signup are persisted in the _users
# table (env APP_USERS stays the fixed demo accounts). Loaded into memory at
# boot and kept in sync on signup so the synchronous token check stays O(1);
# a pod restart reloads them in ensure_meta(). Passwords are PBKDF2-hashed.
DB_USERS: dict[str, str] = {}   # username -> pbkdf2$iters$salt$hash


def _hash_pw(pw: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200_000)
    return f"pbkdf2$200000${salt}${dk.hex()}"


def _verify_pw(pw: str, stored: str) -> bool:
    try:
        algo, iters, salt, h = stored.split("$", 3)
        if algo != "pbkdf2":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), int(iters))
        return hmac.compare_digest(dk.hex(), h)
    except Exception:
        return False


_SAFE_USERNAME = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")


async def _db_user_hash(username: str) -> str | None:
    """Stored PBKDF2 hash for a self-service account — from the in-memory cache,
    else the persistent _users table (backfilling the cache). None if unknown.

    DB_USERS is only an O(1) optimization, NOT the source of truth: it is loaded
    at boot and can be stale (a fresh/second pod whose boot-time load raced the
    data plane and was silently swallowed, a reset/restored plane). Falling back
    to the table here is what keeps login and token validation from locking out a
    real self-service user just because the cache missed."""
    h = DB_USERS.get(username)
    if h is not None:
        return h
    if not _SAFE_USERNAME.match(username or ""):   # username already trusted, but keep interpolation safe
        return None
    try:
        r = await dp_query(f"SELECT pw_hash FROM _users WHERE username = '{username}'", max_rows=1)
    except Exception:
        return None
    if r["rows"]:
        DB_USERS[username] = r["rows"][0][0]
        return r["rows"][0][0]
    return None

# Per-task model selection (quality first). Verifier runs on gpt-5 which is
# only reachable through the Anthropic-style /messages endpoint on MaaS.
# Defaults are the 10k-req/day workhorse — NEVER default to the 50-req/day
# preview models, a missing env var would burn their quota in one session.
# Per-task model selection — QUALITY FIRST. The only operable premium models on
# this MaaS key are openai/gpt-5 and gemini/gemini-3.1-pro-preview, both capped at
# ~50 req/day (the gemini-2.5 line, gpt-4o and gpt-oss all 404). Strategy: put the
# premium models on the QUALITY-DEFINING tasks, and keep the HIGH-FREQUENCY tasks
# (planner/explorer/responder/fixer — explorer alone fires up to 12 calls/build) on
# the reliable HIGH-QUOTA workhorse so the app never degrades to weak gemma under
# normal use. gpt-5 has no daily token cap → it takes the large-context reasoning
# tasks; gemini-3.1-pro (100k tok/day) takes the smaller one-shot tasks. Env vars
# in .env.analyst override every default below.
_WORKHORSE = os.environ.get("LLM_MODEL", "minimax/minimax-m2.5")
_PREMIUM_OAI = "openai/gpt-5"                       # top reasoning, ~50/day, /messages
_PREMIUM_GEMINI = "gemini/gemini-3.1-pro-preview"   # top, ~50/day + 100k tok/day
MODELS = {
    # TWO-TIER PLANNER (cascade). The fast workhorse triages EVERY turn first;
    # it only handles trivial, single, confident actions (chat / simple lookup /
    # remember / clarify) and is told to NEVER guess — anything multi-intent,
    # ambiguous, or non-trivial it escalates. The escalation goes to the premium
    # reasoning planner (gemini-3.1-pro) which does the real multi-action plan.
    # So trivial turns stay sub-second; only the hard ones pay gemini's latency.
    "planner": os.environ.get("LLM_MODEL_PLANNER", _WORKHORSE),            # fast triage (first pass)
    "planner_deep": os.environ.get("LLM_MODEL_PLANNER_DEEP", _PREMIUM_GEMINI),  # escalation
    "explorer": os.environ.get("LLM_MODEL_EXPLORER", _WORKHORSE),
    "responder": os.environ.get("LLM_MODEL_RESPONDER", _WORKHORSE),
    "fixer": os.environ.get("LLM_MODEL_FIXER", _WORKHORSE),
    # quality-defining, reasoning / large-context → gpt-5 (no daily token cap)
    "builder": os.environ.get("LLM_MODEL_BUILDER", _PREMIUM_OAI),
    "verifier": os.environ.get("LLM_MODEL_VERIFIER", _PREMIUM_OAI),
    "designer": os.environ.get("LLM_MODEL_DESIGNER", _PREMIUM_OAI),
    "doc_review": os.environ.get("LLM_MODEL_DOC_REVIEW", _PREMIUM_OAI),
    # quality-defining, one-shot / smaller-context → gemini-3.1-pro
    "profiler": os.environ.get("LLM_MODEL_PROFILER", _PREMIUM_GEMINI),  # also the import architect (STRUCTURE_RULES)
    "curator": os.environ.get("LLM_MODEL_CURATOR", _PREMIUM_GEMINI),
    "doc": os.environ.get("LLM_MODEL_DOC", _PREMIUM_GEMINI),
}

# ---- Per-tier fallback chains ---------------------------------------------
# When a role's primary model errors or hits its daily/RPM quota (gemini-3.1-pro
# and gpt-5 both rate-limit readily), we degrade to a SAME-OR-NEAR-TIER peer —
# never straight to a weak floor. Each chain is tried in order until one
# answers. The global FALLBACK_MODEL (defined near llm_chat) is always appended
# as the absolute last resort. All six are real, enabled MaaS models.
_FB_GEMINI   = os.environ.get("LLM_FB_GEMINI",   "gemini/gemini-2.5-pro")               # same-family premium
_FB_CODER    = os.environ.get("LLM_FB_CODER",    "qwen/qwen3-coder-plus")               # SOTA SQL / JSON specs
_FB_STRONG   = os.environ.get("LLM_FB_STRONG",   "qwen/qwen3-235b-a22b-instruct-2507")  # strong general floor
_FB_THINK    = os.environ.get("LLM_FB_THINK",    "qwen/qwen3-235b-a22b-thinking-2507")  # reasoning
_FB_REASON   = os.environ.get("LLM_FB_REASON",   "deepseek/deepseek-v4-pro")            # flagship reasoning
_FB_FLAGSHIP = os.environ.get("LLM_FB_FLAGSHIP", "qwen/qwen3.7-plus")                   # newest flagship

FALLBACKS: dict[str, list[str]] = {
    # Gemini-family roles → same-family premium first, then strong general.
    "planner_deep": [_FB_GEMINI, _FB_FLAGSHIP, _FB_THINK, _FB_STRONG],
    "profiler":     [_FB_GEMINI, _FB_STRONG],
    "curator":      [_FB_GEMINI, _FB_STRONG],
    "doc":          [_FB_GEMINI, _FB_STRONG],
    # GPT-5 (/messages) roles → specialist (coder / reasoner), then strong general.
    "builder":      [_FB_CODER, _FB_REASON, _FB_STRONG],
    "verifier":     [_FB_REASON, _FB_THINK, _FB_STRONG],
    "designer":     [_FB_FLAGSHIP, _FB_STRONG],
    "doc_review":   [_FB_FLAGSHIP, _FB_STRONG],
    # Workhorse roles → coder for SQL paths, strong general otherwise.
    "explorer":     [_FB_CODER, _FB_STRONG],
    "fixer":        [_FB_CODER, _FB_STRONG],
    "planner":      [_FB_STRONG],
    "responder":    [_FB_STRONG],
}
DEFAULT_FALLBACKS = [_FB_STRONG]

MESSAGES_API_MODELS = {
    m.strip() for m in os.environ.get("LLM_MESSAGES_MODELS", "openai/gpt-5").split(",") if m.strip()
}

# Per-task generation parameters, tuned per role: deterministic where output
# is structured (planner/fixer parse as JSON/SQL), warmer where the output is
# human prose (responder), generous tokens where specs get long (builder).
TASK_PARAMS: dict[str, dict] = {
    "planner": {"temperature": 0.1, "max_tokens": 3200},        # fast triage pass
    "planner_deep": {"temperature": 0.1, "max_tokens": 3200},   # escalation: full multi-action plan
    "explorer": {"temperature": 0.15, "max_tokens": 3000},
    "builder": {"temperature": 0.2, "max_tokens": 5000},
    "profiler": {"temperature": 0.3, "max_tokens": 2000},
    "responder": {"temperature": 0.6, "max_tokens": 1400},
    "fixer": {"temperature": 0.0, "max_tokens": 800},
    "curator": {"temperature": 0.2, "max_tokens": 6000},   # returns FULL knowledge docs — avoid truncation
    "doc": {"temperature": 0.3, "max_tokens": 4000},
    "doc_review": {"temperature": 0.1, "max_tokens": 2200},
    "verifier": {"temperature": 0.1, "max_tokens": 2000},
    "designer": {"temperature": 0.5, "max_tokens": 4500},
}

# NOTE: 'histogram' is intentionally NOT a valid viz. Grafana's histogram panel
# buckets values client-side, so the agent's QA (which inspects the /api/ds/query
# frame) cannot verify it actually paints — a query can return thousands of rows
# yet the panel shows "No data". Distributions are built as SQL-binned barcharts
# instead (bucket in SQL → label + COUNT(*) → bars ARE the rows, always render &
# verifiable). A stray 'histogram' falls back to a table render in _panel_json.
VIZ_TYPES = {"timeseries", "barchart", "piechart", "stat", "table",
             "gauge", "bargauge", "heatmap"}
# Shape families: these decide validation rules, Grafana query format and layout.
_SINGLE_VALUE_VIZ = {"stat", "gauge"}          # exactly 1 row, 1 numeric
_TIME_FIRST_VIZ = {"timeseries", "heatmap"}    # first column = timestamp AS time
GRAFANA_UNITS = {"currencyUSD", "percent", "percentunit", "short", "none", "locale", "bytes", "s", "ms"}
IDENT_MAX = 60
HISTORY_LIMIT = 20
MAX_EXPLORE_QUERIES = 8
SHOWCASE_EXPLORE_QUERIES = 12   # non-specific "impress me" builds explore deeper
QA_MAX_ROUNDS = int(os.environ.get("QA_MAX_ROUNDS", "3"))
# Confluence report draft→review→revise rounds (drafter writes, editor-in-chief
# critiques, drafter revises). 2 = one draft + up to one revision.
DOC_QA_MAX_ROUNDS = int(os.environ.get("DOC_QA_MAX_ROUNDS", "2"))

# Large-upload limits: files arrive in small chunks (the AgentBase endpoint
# proxy 413s big bodies) and are parsed/loaded as STREAMS — the 4GB runtime
# never holds a whole multi-GB file as a DataFrame.
MAX_FILE_BYTES = 2 * 1024**3            # per uploaded file
MAX_ACTIVE_UPLOAD_BYTES = 5 * 1024**3   # all in-flight uploads combined
UPLOAD_CHUNK_LIMIT = 16 * 1024**2       # per chunk request
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", "/tmp/uploads"))
UPLOAD_TTL = 2 * 3600
CSV_CHUNK_ROWS = 20_000   # smaller chunks → lower per-chunk RAM peak on the 4GB pod
LOAD_BATCH_TARGET_BYTES = 6 * 1024**2   # data-plane nginx caps bodies at 64m
PROFILE_SAMPLE_ROWS = 500_000           # stats sample cap for huge tables

# Shared connection-pooled HTTP clients. The code originally opened a fresh
# AsyncClient per call, paying a new TCP+TLS handshake on every data-plane
# query, Grafana render and LLM call — dozens per turn to the same two hosts.
# One keep-alive pool per process removes that overhead. Clients are created
# lazily inside the running event loop and closed on shutdown. The LLM gateway
# and the data plane get separate pools (very different timeouts/hosts).
_HTTP_LIMITS = httpx.Limits(max_keepalive_connections=32, max_connections=128)
_dp_client: "httpx.AsyncClient | None" = None    # data plane + Grafana
_llm_client: "httpx.AsyncClient | None" = None   # MaaS LLM gateway


def _get_client(which: str = "dp") -> httpx.AsyncClient:
    global _dp_client, _llm_client
    if which == "llm":
        if _llm_client is None or _llm_client.is_closed:
            _llm_client = httpx.AsyncClient(timeout=180.0, http2=False, limits=_HTTP_LIMITS)
        return _llm_client
    if _dp_client is None or _dp_client.is_closed:
        _dp_client = httpx.AsyncClient(timeout=60.0, http2=False, limits=_HTTP_LIMITS)
    return _dp_client


async def _close_clients():
    for c in (_dp_client, _llm_client):
        if c is not None and not c.is_closed:
            with contextlib.suppress(Exception):
                await c.aclose()


# Per-turn handled-degradation log. Set to a fresh list at the start of each
# background job; the LLM/HTTP layers append to it (via note_event) whenever they
# transparently recover from a rate limit, connection drop or model failure. At
# the end of the turn it is summarized into the result so the user is told —
# concisely — that something was retried/handled (and confirms all-clear when
# nothing went wrong). A ContextVar so the deep call stack (incl. gather child
# tasks, which copy the context but share this list object) records without
# every function having to thread a `job` argument through.
_turn_events: contextvars.ContextVar = contextvars.ContextVar("turn_events", default=None)


def note_event(kind: str, detail: str = "") -> None:
    """Record a handled (non-fatal) degradation event for the current turn."""
    ev = _turn_events.get()
    if ev is not None:
        ev.append({"kind": kind, "detail": str(detail)[:200]})


def summarize_turn_health(events: "list | None") -> dict:
    """Turn the raw event list into {ok, note, groups} for the user. ok=True with
    an empty note means the turn ran clean. ok=False carries a one-line summary
    (`note`, English — also used in the server log) plus `groups`: a structured,
    per-kind breakdown the UI renders into an expandable, localized panel so anyone
    who wants to can see exactly what was retried (counts + the raw technical log
    lines: HTTP status codes, which model replaced which)."""
    if not events:
        return {"ok": True, "note": "", "groups": []}
    counts: dict[str, int] = {}
    items: dict[str, list] = {}
    for e in events:
        k = e["kind"]
        counts[k] = counts.get(k, 0) + 1
        d = (e.get("detail") or "").strip()
        if d:
            items.setdefault(k, []).append(d)
    parts: list[str] = []
    if counts.get("llm_rate_limit"):
        parts.append(f"AI rate limits hit {counts['llm_rate_limit']}×")
    if counts.get("llm_connection"):
        parts.append(f"AI connection retried {counts['llm_connection']}×")
    if counts.get("llm_fallback"):
        parts.append(f"used a backup AI model {counts['llm_fallback']}×")
    if counts.get("data_retry"):
        parts.append(f"data service retried {counts['data_retry']}×")
    if not parts:
        return {"ok": True, "note": "", "groups": []}
    groups = [{"kind": k, "count": counts[k], "items": items.get(k, [])[:50]}
              for k in ("llm_rate_limit", "llm_connection", "llm_fallback", "data_retry")
              if counts.get(k)]
    return {"ok": False,
            "note": "Handled automatically — " + ", ".join(parts) + ". The result is complete.",
            "groups": groups}


async def gather_bounded(limit: int, *aws):
    """Run awaitables concurrently, at most `limit` in flight, preserving input
    order in the result. Independent I/O in the build/report pipeline (panel SQL
    validation, Grafana renders, table samples, report snapshots) used to run
    strictly serially; overlapping it is the biggest latency win, but an
    unbounded fan-out would stampede the MaaS rate limiter and the data plane —
    so the fan-out is capped. Per-item exceptions are returned (not raised) so
    one bad panel never sinks the whole batch; callers inspect the results."""
    sem = asyncio.Semaphore(max(1, limit))

    async def _run(aw):
        async with sem:
            return await aw

    return await asyncio.gather(*(_run(a) for a in aws), return_exceptions=True)


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    async def _bootstrap():
        for _ in range(3):
            try:
                await ensure_meta()
                await ensure_editor_account()
                return
            except Exception:
                await asyncio.sleep(5)
    asyncio.create_task(_bootstrap())
    yield
    await _close_clients()


app = FastAPI(title="Data Analyst Agent", lifespan=_lifespan)
# Bumped each deploy so /health proves which build a (possibly stale) pod serves.
APP_VERSION = "v64"


# -------------------------------------------------------------- async jobs
# The AgentBase endpoint proxy drops connections after ~50s, but deep
# exploration takes 60-90s. Chat/upload run as background jobs the UI polls.

JOBS: dict[str, dict] = {}


def new_job(user: str = "") -> str:
    now = time.time()
    for jid in [j for j, v in JOBS.items() if now - v["created"] > 1800]:
        JOBS.pop(jid, None)
    jid = secrets.token_hex(8)
    JOBS[jid] = {"status": "running", "stage": "starting", "created": now, "user": user, "log": []}
    return jid




def run_as_job(jid: str, coro_factory):
    async def _run():
        # Fresh per-turn degradation log; the LLM/HTTP layers append to it as
        # they transparently recover from rate limits / dropped connections /
        # model failures, and it is summarized into result["health"] below.
        token = _turn_events.set([])
        try:
            result = await coro_factory(JOBS[jid])
        except Exception as e:
            result = {"reply": f"⚠️ Something went wrong: {e}", "error": True}
        events = _turn_events.get() or []
        _turn_events.reset(token)
        if isinstance(result, dict):
            if JOBS[jid].get("log"):
                result.setdefault("activity", JOBS[jid]["log"])
            result.setdefault("health", summarize_turn_health(events))
            if events:
                jlog(JOBS[jid], "ℹ️ " + (result["health"].get("note") or "some steps were retried and handled"))
        JOBS[jid]["status"] = "done"
        JOBS[jid]["result"] = result
    asyncio.create_task(_run())


# ------------------------------------------------------------------- auth
# Stateless HMAC-signed bearer tokens over the fixed APP_USERS accounts —
# no signup, no server-side session store to lose on restart.

TOKEN_TTL = 7 * 86400


def _sign(payload: str) -> str:
    return hmac.new(APP_AUTH_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]


def make_token(username: str) -> str:
    payload = f"{username}.{int(time.time()) + TOKEN_TTL}"
    return f"{payload}.{_sign(payload)}"


def _token_signed_user(token: str) -> str | None:
    """Username from a token whose SIGNATURE and EXPIRY are valid — with NO
    account-existence check. None if the token is forged, malformed or expired."""
    parts = token.rsplit(".", 2)
    if len(parts) != 3 or not APP_AUTH_SECRET:
        return None
    username, exp, sig = parts
    if not hmac.compare_digest(_sign(f"{username}.{exp}"), sig):
        return None
    if not exp.isdigit() or int(exp) < time.time():
        return None
    return username


def token_user(token: str) -> str | None:
    """Username from a fully-valid token: signature + expiry AND a known account,
    checking the fast in-memory caches only (callers fall back to the DB)."""
    u = _token_signed_user(token)
    if u and (u in APP_USERS or u in DB_USERS):
        return u
    return None


async def require_user(authorization: str = Header(default="")) -> str:
    token = authorization.removeprefix("Bearer ").strip()
    user = token_user(token)
    if user:
        return user
    # The fast path rejects when the username is merely missing from the in-memory
    # caches. A validly-signed, unexpired token whose account still exists must NOT
    # be locked out by a stale cache (fresh/second pod, reset plane, swallowed
    # boot-time load) — confirm against the persistent _users table before refusing.
    signed = _token_signed_user(token)
    if signed and await _db_user_hash(signed):
        return signed
    raise HTTPException(status_code=401, detail="sign in required")


class LoginReq(BaseModel):
    username: str
    password: str


@app.post("/api/login")
async def login(req: LoginReq):
    u = req.username.strip()
    pw = APP_USERS.get(u)
    if pw is not None and hmac.compare_digest(pw, req.password):
        return {"token": make_token(u), "username": u}
    stored = await _db_user_hash(u)   # cache, else the persistent _users table
    if stored and _verify_pw(req.password, stored):
        return {"token": make_token(u), "username": u}
    raise HTTPException(status_code=401, detail="wrong username or password")


class SignupReq(BaseModel):
    username: str
    password: str


@app.post("/api/signup")
async def signup(req: SignupReq):
    await ensure_meta()
    username = req.username.strip()
    if not re.match(r"^[a-zA-Z0-9_-]{3,32}$", username):
        raise HTTPException(status_code=400,
                            detail="username must be 3-32 characters: letters, digits, _ or -")
    if len(req.password) < 6:
        raise HTTPException(status_code=400, detail="password must be at least 6 characters")
    if username in APP_USERS or username in DB_USERS:
        raise HTTPException(status_code=409, detail="username already taken")
    # username is regex-validated above → safe to interpolate for the existence check
    existing = (await dp_query(f"SELECT 1 FROM _users WHERE username = '{username}'", max_rows=1))["rows"]
    if existing:
        raise HTTPException(status_code=409, detail="username already taken")
    pwhash = _hash_pw(req.password)
    await dp_exec("INSERT INTO _users (username, pw_hash) VALUES (%s, %s)", [username, pwhash])
    DB_USERS[username] = pwhash
    return {"token": make_token(username), "username": username}


@app.get("/api/jobs/{jid}")
async def job_status(jid: str, user: str = Depends(require_user)):
    job = JOBS.get(jid)
    if not job or job.get("user") != user:
        return {"status": "unknown"}
    if job["status"] == "done":
        return {"status": "done", "result": job["result"]}
    return {"status": "running", "stage": job.get("stage", ""), "log": job.get("log", [])}


# ---------------------------------------------------------------- data plane

async def http_call(method: str, url: str, *, tries: int = 3, timeout: float = 60.0,
                    **kwargs) -> httpx.Response:
    """One HTTP call with retry on transport errors / timeouts / 429 / 5xx
    (exponential backoff). The data plane and Grafana occasionally drop a
    connection or 5xx transiently while a pod cycles — a retry keeps the flow
    alive instead of failing the whole turn. 4xx and the final response are
    returned for the caller to interpret (those are not transient)."""
    delay, last_exc = 0.5, None
    client = _get_client("dp")
    for attempt in range(tries):
        try:
            resp = await client.request(method, url, timeout=timeout, **kwargs)
            if (resp.status_code == 429 or resp.status_code >= 500) and attempt < tries - 1:
                note_event("data_retry", f"{resp.status_code} on {method} {url}")
                await asyncio.sleep(delay); delay *= 2; continue
            return resp
        except (httpx.TransportError, httpx.TimeoutException) as e:
            last_exc = e
            if attempt < tries - 1:
                note_event("data_retry", f"{type(e).__name__} on {method} {url}")
                await asyncio.sleep(delay); delay *= 2; continue
            raise
    raise last_exc  # pragma: no cover


async def dp_request(method: str, path: str, payload: dict | None = None) -> dict:
    resp = await http_call(method, f"{DATAPLANE_ENDPOINT}/dbapi{path}", json=payload,
                           headers={"X-API-Key": DB_API_KEY}, timeout=120.0)
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail", resp.text)
        except Exception:
            detail = resp.text
        raise RuntimeError(f"db-api {path} -> {resp.status_code}: {detail}")
    return resp.json()


async def dp_query(sql: str, max_rows: int = 200) -> dict:
    return await dp_request("POST", "/query", {"sql": sql, "max_rows": max_rows})


async def dp_exec(sql: str, params: list | None = None) -> dict:
    return await dp_request("POST", "/exec", {"sql": sql, "params": params})


async def dp_load(table: str, columns: list[str], rows: list[list]) -> dict:
    return await dp_request("POST", "/load", {"table": table, "columns": columns, "rows": rows})


async def dp_schema() -> dict:
    return await dp_request("GET", "/schema")


def compact_result(r: dict, max_rows: int = 30, max_chars: int = 3500) -> dict:
    rows = [[str(v)[:120] if v is not None else None for v in row] for row in r["rows"][:max_rows]]
    out = {"columns": r["columns"], "rows": rows, "row_count": r["row_count"]}
    while len(json.dumps(out, default=str)) > max_chars and len(out["rows"]) > 3:
        out["rows"] = out["rows"][: len(out["rows"]) // 2]
        out["truncated"] = True
    return out




# --- Confluence report data helpers ----------------------------------------
# These bridge dashboard panels into the confluence.py storage builders + SVG
# charts. They live here (not in confluence.py) because they need the data
# plane (dp_query) and the SQL helpers; the rendering primitives they call
# (render_chart_svg, cx_*, _cx) are imported from confluence.
_DOC_VAR_IN_RE = re.compile(r"\bIN\s*\(\s*\$\{?\w+\}?\s*\)", re.I)


def _doc_runnable_sql(sql: str) -> str:
    """Make a stored panel query runnable for a report snapshot: drop dashboard
    filters (the enforced  <expr> IN ($var)  form → IS NOT NULL, i.e. the 'All'
    state) and expand time macros to the full range."""
    s = _DOC_VAR_IN_RE.sub("IS NOT NULL", sql)
    s = _TIME_FROM_RE.sub("'1970-01-01T00:00:00Z'", s)
    s = _TIME_TO_RE.sub("'2100-01-01T00:00:00Z'", s)
    return s


async def doc_panel_data(panel: dict, max_rows: int = 40) -> dict | None:
    sql = (panel.get("sql") or "").strip().rstrip(";")
    if not sql:
        return None
    run = _doc_runnable_sql(sql)
    if _DOLLAR_VAR_RE.search(_strip_sql_strings(run)):
        return None   # unresolved variable — skip rather than error
    try:
        return await dp_query(run, max_rows=max_rows)
    except Exception:
        return None


_FETCH = "__fetch__"   # sentinel: panel_to_storage should query its own data


def _headline_value(data: dict | None):
    """The single number a stat/gauge panel displays — the last numeric cell of
    the first row (same rule the dashboard uses). None if there is no number."""
    if not data or not data.get("rows"):
        return None
    row = data["rows"][0]
    return next((v for v in reversed(row)
                 if isinstance(v, (int, float)) and not isinstance(v, bool)), None)


def _fmt_metric(v, unit: str = "") -> str:
    """Human-readable headline number: thousands separators, percent suffix when
    the panel's unit says so. Keeps full precision (no K/M compression) so an
    executive reads the exact figure, e.g. 23880 → '23,880'."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    u = str(unit or "").lower()
    pct = ("percent" in u) or u in ("%",)
    if u == "percentunit":          # Grafana 0..1 fraction
        f *= 100
    body = f"{f:,.0f}" if float(f).is_integer() else f"{f:,.2f}"
    return body + "%" if pct else body


async def collect_panel_data(panels: list[dict]) -> dict:
    """Run each panel's snapshot SQL ONCE up front. The drafter, the reviewer
    and the renderer all read from this same map, so they cite identical numbers
    and the data plane is queried once per panel, not three times. Distinct
    panels are independent read-only queries → fetched concurrently (bounded)."""
    uniq: dict[str, dict] = {}
    for p in panels or []:
        key = strip_emoji(p.get("title") or "") or (p.get("title") or "")
        if key and key not in uniq:
            uniq[key] = p
    keys = list(uniq)
    results = await gather_bounded(6, *(doc_panel_data(uniq[k]) for k in keys))
    return {k: r for k, r in zip(keys, results) if not isinstance(r, Exception)}


async def panel_to_storage(panel: dict, idx: int, data=_FETCH) -> tuple[str, tuple | None]:
    """One dashboard panel → (storage fragment, image-attachment-or-None).
    Chartable panels get a rebuilt SVG chart embedded via <ac:image> (the SVG is
    returned as an attachment to upload) plus the data table; stat/gauge → a KPI
    value; everything else → the table alone. `data` may be precomputed (from
    collect_panel_data) to avoid re-querying."""
    title = strip_emoji(panel.get("title") or "") or (panel.get("title") or "Panel")
    viz = panel.get("viz") or "table"
    parts = [f"<h3>{_cx(title)}</h3>"]
    if panel.get("description"):
        parts.append(f"<p><em>{_cx(panel['description'])}</em></p>")
    if data is _FETCH:
        data = await doc_panel_data(panel)
    if not data or not data.get("rows"):
        parts.append("<p><em>(No data available for this metric.)</em></p>")
        return "".join(parts), None
    cols, rows = data["columns"], data["rows"]
    image = None
    if viz in ("stat", "gauge"):
        # A single value needs only the number — the old 1-cell table just
        # repeated it. (In a report, these are normally consolidated into the
        # Key-metrics block by assemble_doc_storage; this is the standalone path.)
        val = next((v for v in reversed(rows[0]) if isinstance(v, (int, float))), rows[0][-1])
        parts.append(f'<p><strong style="font-size:28px">{_cx(_fmt_metric(val, panel.get("unit")))}</strong></p>')
    elif viz == "heatmap":
        # render the heatmap as an image; skip the (often very wide) raw table —
        # the image IS the deliverable. Fall back to a table only if unshaped.
        svg = render_chart_svg(viz, title, cols, rows)
        if svg:
            fname = f"chart-{idx}.svg"
            parts.append(f'<p><ac:image ac:width="720"><ri:attachment ri:filename="{fname}"/></ac:image></p>')
            image = (fname, svg.encode("utf-8"), "image/svg+xml")
        else:
            parts.append(cx_table(cols, rows))
    elif viz in _CHARTABLE_VIZ:
        svg = render_chart_svg(viz, title, cols, rows)
        if svg:
            fname = f"chart-{idx}.svg"
            parts.append(f'<p><ac:image ac:width="720"><ri:attachment ri:filename="{fname}"/></ac:image></p>')
            image = (fname, svg.encode("utf-8"), "image/svg+xml")
        parts.append(cx_table(cols, rows))
    else:
        parts.append(cx_table(cols, rows))
    return "".join(parts), image


# ============================ multi-agent doc team ==========================
# A Confluence report is produced the same way as a dashboard: a DRAFTER writes
# it from the data + conversation, an EDITOR-IN-CHIEF reviews it for accuracy /
# redundancy / professionalism, and the drafter revises until it passes. The
# drafter emits a typed BLOCK MODEL (not raw XHTML) that maps deterministically
# to safe, server-rendered Confluence macros — so the output is rich (status
# lozenges, callouts, KPI strip, code, expand) without ever risking broken markup.

def _doc_panel_brief(panels: list[dict], pdata: dict, limit_rows: int = 8) -> list[dict]:
    """Compact, data-grounded view of each panel for the writer/reviewer prompts:
    the title, shape, and the actual top rows so commentary cites real numbers."""
    briefs = []
    for p in panels or []:
        key = strip_emoji(p.get("title") or "") or (p.get("title") or "")
        b = {"title": p.get("title"), "viz": p.get("viz"), "unit": p.get("unit"),
             "description": p.get("description", "")}
        d = (pdata or {}).get(key)
        if d and d.get("rows"):
            b["columns"] = d["columns"]
            b["rows"] = d["rows"][:limit_rows]
            if len(d["rows"]) > limit_rows:
                b["more_rows"] = len(d["rows"]) - limit_rows
        briefs.append(b)
    return briefs


def _doc_convo_context(history: list[dict], max_chars: int = 3500) -> str:
    """The recent user↔analyst dialogue — the narrative the report should tell
    (questions asked, interpretations agreed). Tail-trimmed to a char budget."""
    lines = []
    for m in (history or [])[-14:]:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        txt = (scrub_reply(m.get("content") or "") if role == "assistant"
               else (m.get("content") or "")).strip()
        if txt:
            lines.append(f"{'USER' if role == 'user' else 'ANALYST'}: {txt[:600]}")
    return "\n".join(lines)[-max_chars:]




async def run_doc_drafter(requirement: str, lang: str, panels: list[dict], pdata: dict,
                          insights_md: str, findings: list, doc_ctx: str, convo: str,
                          existing: str = "", feedback: str = "",
                          prev_plan: dict | None = None) -> dict:
    briefs = _doc_panel_brief(panels, pdata)
    user = (lang + "\n\n" if lang else "") + f"REPORT REQUIREMENT:\n{requirement}\n\n"
    if briefs:
        user += ("DASHBOARD PANELS — embed each EXACTLY once by its exact title; the data is shown so "
                 "you cite real numbers:\n"
                 + json.dumps(briefs, ensure_ascii=False, default=str)[:9000] + "\n\n")
    else:
        user += "No dashboard panels — write a prose analysis report grounded in the findings + conversation.\n\n"
    if insights_md:
        user += f"DASHBOARD KEY INSIGHTS:\n{insights_md}\n\n"
    if findings:
        user += f"VERIFIED FINDINGS:\n{json.dumps(findings, ensure_ascii=False)[:3000]}\n\n"
    if convo:
        user += ("CONVERSATION WITH THE USER (the analysis narrative to tell — questions asked, "
                 f"interpretations agreed):\n{convo}\n\n")
    if doc_ctx:
        user += f"{doc_ctx}\n\n"
    if existing:
        user += ("EXISTING DOCUMENT (you are UPDATING it — preserve what is still valid, apply the "
                 f"requested change, keep the same panels unless told otherwise):\n{existing[:5000]}\n\n")
    if feedback and prev_plan is not None:
        user += (f"YOUR PREVIOUS DRAFT:\n{json.dumps(prev_plan, ensure_ascii=False)[:6000]}\n\n"
                 f"EDITOR FEEDBACK — you MUST address every point:\n{feedback}\n\n")
    out = await llm_json([{"role": "system", "content": DOC_DRAFTER_RULES},
                          {"role": "user", "content": user}], task="doc")
    return out or {}




async def run_doc_reviewer(plan: dict, requirement: str, lang: str, panels: list[dict],
                           pdata: dict, insights_md: str, convo: str) -> dict:
    briefs = _doc_panel_brief(panels, pdata)
    user = (
        f"REPORT REQUIREMENT:\n{requirement}\n\n"
        f"DRAFT (block model):\n{json.dumps(plan, ensure_ascii=False)[:11000]}\n\n"
        + (f"GROUND-TRUTH PANEL DATA:\n{json.dumps(briefs, ensure_ascii=False, default=str)[:8000]}\n\n" if briefs else "")
        + (f"KEY INSIGHTS:\n{insights_md}\n\n" if insights_md else "")
        + (f"CONVERSATION:\n{convo}\n\n" if convo else "")
    )
    verdict = await llm_json([{"role": "system", "content": DOC_REVIEWER_RULES},
                              {"role": "user", "content": user}], task="doc_review")
    if not verdict or "approved" not in verdict:
        return {"approved": True, "score": None, "issues": [], "revision_instructions": ""}
    return verdict


async def run_doc_pipeline(requirement: str, lang: str, panels: list[dict], pdata: dict,
                           insights_md: str, findings: list, doc_ctx: str, convo: str,
                           *, existing: str = "", job: dict | None = None) -> dict:
    """Drafter → editor-in-chief → revise loop. Returns the final block-model plan
    (or {} if the model produced nothing — the renderer still ships all charts)."""
    jlog(job, "✍️ analyst drafting the report from the data and conversation")
    plan = await run_doc_drafter(requirement, lang, panels, pdata, insights_md,
                                 findings, doc_ctx, convo, existing=existing)
    if not plan:
        return {}
    for rnd in range(DOC_QA_MAX_ROUNDS):
        verdict = await run_doc_reviewer(plan, requirement, lang, panels, pdata, insights_md, convo)
        jlog(job, f"🧪 The editor agent reviewed (round {rnd + 1}): approved={verdict.get('approved')} "
                  f"score={verdict.get('score')}")
        for iss in (verdict.get("issues") or [])[:4]:
            jlog(job, f"   • {str(iss)[:140]}")
        if verdict.get("approved") or rnd == DOC_QA_MAX_ROUNDS - 1:
            break
        extra = ([str(x) for x in (verdict.get("issues") or [])]
                 + [f"redundant: {x}" for x in (verdict.get("redundancy") or [])]
                 + [f"ungrounded: {x}" for x in (verdict.get("ungrounded") or [])])
        feedback = (verdict.get("revision_instructions") or "")
        if extra:
            feedback += "\nFix: " + "; ".join(extra[:8])
        jlog(job, "♻️ analyst revising per editor feedback")
        revised = await run_doc_drafter(requirement, lang, panels, pdata, insights_md,
                                        findings, doc_ctx, convo, existing=existing,
                                        feedback=feedback, prev_plan=plan)
        if revised:
            plan = revised
    return plan


_PRIORITY_COLOR = {"high": "Red", "medium": "Yellow", "low": "Green"}


async def assemble_doc_storage(plan: dict, panels: list[dict], *, project_name: str = "",
                               dash_url: str = "", pdata: dict | None = None) -> tuple[str, str, list]:
    """Render the block-model plan + rebuilt panel charts into Confluence storage
    XHTML. Returns (title, storage, images) — images is a list of (filename, bytes,
    mime) chart attachments to upload. Every block is rendered defensively so a
    single malformed block can never break the published page."""
    title = (plan.get("title") or "Data Report").strip()[:240]
    by_title = {strip_emoji(p.get("title") or "") or (p.get("title") or ""): p for p in panels}
    images: list = []
    used: set = set()
    _ctr = [0]

    async def add_panel(p: dict) -> str:
        _ctr[0] += 1
        key = strip_emoji(p.get("title") or "") or (p.get("title") or "")
        data = (pdata or {}).get(key, _FETCH)
        frag, img = await panel_to_storage(p, _ctr[0], data=data)
        if img:
            images.append(img)
        return frag

    async def render_block(b: dict) -> str:
        if not isinstance(b, dict):
            return ""
        bt = b.get("type")
        try:
            if bt == "text":
                return md_to_storage(b.get("md") or "")
            if bt == "callout":
                return cx_callout(b.get("md") or "", b.get("style") or "info", b.get("title") or "")
            if bt == "code":
                return cx_code(b.get("code") or "", b.get("language") or "text")
            if bt == "expand":
                return cx_expand(b.get("title") or "Details", md_to_storage(b.get("md") or ""))
            if bt == "table":
                cols = b.get("columns") or []
                rows = b.get("rows") or []
                return cx_table(cols, rows) if cols and rows else ""
            if bt == "panel":
                key = strip_emoji(b.get("panel_title") or "") or (b.get("panel_title") or "")
                if key and key in by_title and key not in used:
                    used.add(key)
                    return await add_panel(by_title[key])
                return ""
        except Exception:
            return ""
        return ""

    blocks: list[str] = []
    # ---- Hero: title, subtitle, status lozenge + tags, generation meta
    hero = f"<h1>{_cx(title)}</h1>"
    if plan.get("subtitle"):
        hero += f"<p><strong>{_cx(plan['subtitle'])}</strong></p>"
    lozenges = []
    if plan.get("status_label"):
        lozenges.append(cx_status(plan["status_label"], plan.get("status_color") or "blue"))
    for tag in (plan.get("tags") or [])[:6]:
        if str(tag).strip():
            lozenges.append(cx_status(str(tag), "grey"))
    if lozenges:
        hero += "<p>" + " ".join(lozenges) + "</p>"
    meta = f"Generated by the Data Analyst Agent · {datetime.date.today().isoformat()}"
    if project_name:
        meta += f" · Project: {project_name}"
    hero += f"<p><em>{_cx(meta)}</em></p>"
    blocks.append(hero)
    # ---- Table of contents (native macro)
    blocks.append('<ac:structured-macro ac:name="toc" ac:schema-version="1"/>')
    # ---- Key metrics: single-value (stat/gauge) panels are ALWAYS consolidated
    # here — never scattered through the body as heading + big number + a
    # redundant one-cell table. If the drafter curated `kpis` (headline numbers
    # with trends, possibly computed), show those as cards; otherwise auto-build
    # ONE compact metrics table (Metric / Value / Description) from the panels.
    single = [(k, by_title[k]) for k in by_title
              if by_title[k].get("viz") in ("stat", "gauge")]
    drafter_kpis = plan.get("kpis") or []
    if drafter_kpis:
        kpi_strip = cx_kpi_strip(drafter_kpis)
        if kpi_strip:
            blocks.append("<h2>At a glance</h2>")
            blocks.append(kpi_strip)
    elif single:
        has_desc = any(str(p.get("description") or "").strip() for _k, p in single)
        cols = ["Metric", "Value", "Description"] if has_desc else ["Metric", "Value"]
        mrows = []
        for k, p in single:
            hv = _headline_value((pdata or {}).get(k))
            if hv is None:
                continue
            label = strip_emoji(p.get("title") or "") or k
            row = [label, _fmt_metric(hv, p.get("unit"))]
            if has_desc:
                row.append(str(p.get("description") or "").strip())
            mrows.append(row)
        if mrows:
            blocks.append("<h2>Key metrics</h2>")
            blocks.append(cx_table(cols, mrows))
    # Consume every single-value panel so it is never re-rendered below (sections'
    # {type:panel} blocks for them are skipped, and the leftover net ignores them).
    for k, _p in single:
        used.add(k)
    # ---- Executive summary (highlighted callout)
    if plan.get("executive_summary"):
        blocks.append("<h2>Executive summary</h2>")
        blocks.append(cx_callout(plan["executive_summary"], "info"))
    # ---- Sections
    for sec in (plan.get("sections") or [])[:20]:
        if not isinstance(sec, dict):
            continue
        if sec.get("heading"):
            blocks.append(f"<h2>{_cx(sec['heading'])}</h2>")
        secblocks = sec.get("blocks")
        if not isinstance(secblocks, list) or not secblocks:
            # Backward-compatible: legacy {commentary, panel_title} shape
            secblocks = []
            if sec.get("commentary"):
                secblocks.append({"type": "text", "md": sec["commentary"]})
            if sec.get("panel_title"):
                secblocks.append({"type": "panel", "panel_title": sec["panel_title"]})
        for b in secblocks[:12]:
            frag = await render_block(b)
            if frag:
                blocks.append(frag)
    # ---- Safety net: append any chartable panel the writer didn't place.
    # (Single-value panels are already consumed into Key metrics above.)
    leftover = [(k, p) for k, p in by_title.items() if k and k not in used]
    if leftover:
        blocks.append("<h2>Additional metrics</h2>")
        for _key, p in leftover:
            blocks.append(await add_panel(p))
    # ---- Recommendations (priority lozenge per item)
    recs = [r for r in (plan.get("recommendations") or []) if r][:8]
    if recs:
        blocks.append("<h2>Recommendations</h2>")
        items = []
        for r in recs:
            if isinstance(r, dict):
                text, pri = str(r.get("text") or "").strip(), str(r.get("priority") or "").lower()
            else:
                text, pri = str(r).strip(), ""
            if not text:
                continue
            badge = (cx_status(pri.upper(), _PRIORITY_COLOR.get(pri, "Blue")) + " ") if pri else ""
            items.append(f"<li>{badge}{_cx_inline(text)}</li>")
        if items:
            blocks.append("<ul>" + "".join(items) + "</ul>")
    # ---- Methodology (collapsed) + footer
    if str(plan.get("methodology") or "").strip():
        blocks.append(cx_expand("Methodology & data sources",
                                md_to_storage(plan["methodology"])))
    foot = "Charts in this report were rebuilt from the live data, not screenshots."
    if dash_url:
        foot += f' Source dashboard: <a href="{_cx(dash_url)}">{_cx(dash_url)}</a>.'
    blocks.append("<hr/>" + cx_info_panel(f"<p>{foot}</p>", "info"))
    return title, "".join(blocks), images


async def list_project_documents(project_id: str) -> list[dict]:
    rows = (await dp_query(
        f"SELECT id, page_id, title, url, dashboard_uid, space_key, created_at::text,"
        f" updated_at::text FROM _documents WHERE project_id = '{safe_id(project_id)}'"
        f" ORDER BY updated_at DESC", max_rows=200))["rows"]
    return [{"id": i, "page_id": pg, "title": t, "url": u, "dashboard_uid": d,
             "space_key": sk, "created_at": c, "updated_at": up}
            for i, pg, t, u, d, sk, c, up in rows]


async def record_document(project_id: str, session_id: str, page: dict,
                          dashboard_uid: str = "", owner: str = "") -> str:
    """Upsert a created/updated Confluence page into this project's report list."""
    pgid = re.sub(r"\D", "", str(page["id"]))
    existing = (await dp_query(
        f"SELECT id FROM _documents WHERE project_id = '{safe_id(project_id)}'"
        f" AND page_id = '{safe_id(pgid)}'", max_rows=1))["rows"]
    if existing:
        did = existing[0][0]
        await dp_exec(
            "UPDATE _documents SET title=%s, url=%s, dashboard_uid=%s, session_id=%s,"
            " updated_at=now() WHERE id=%s",
            [page["title"], page["url"], dashboard_uid, session_id, did])
        return did
    did = "doc" + secrets.token_hex(5)
    await dp_exec(
        "INSERT INTO _documents (id, project_id, session_id, page_id, space_key, title,"
        " url, dashboard_uid, owner) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        [did, project_id, session_id, pgid, page.get("space_key", ""),
         page["title"], page["url"], dashboard_uid, owner])
    return did


def match_documents(docs: list[dict], query: str) -> list[dict]:
    """Pick the document(s) a user's reference points at (page URL/id, then exact
    title, then substring). [] when nothing matches — caller asks to clarify."""
    if not query:
        return []
    q = query.strip().lower()
    m = re.search(r"/pages/(\d+)", query)
    if m:
        hit = [d for d in docs if d["page_id"] == m.group(1)]
        if hit:
            return hit
    exact = [d for d in docs if d["title"].lower() == q]
    if exact:
        return exact
    return [d for d in docs if q in d["title"].lower() or d["title"].lower() in q]


# ------------------------------------- workspace model + conversation memory
# users (env accounts) → projects → data sources → tables (one per sheet)
#                                  → sessions (conversations) → dashboards
# Projects never share data sources or context.

_meta_ready = False
_meta_checked = 0.0
_editor_ready = False
_editor_checked = 0.0


async def ensure_meta():
    """Create/upgrade all workspace tables in the data-plane Postgres and
    migrate pre-workspace data into a 'Legacy data' project (idempotent).

    The data plane can be REPLACED beneath a running agent (its pods restore
    from the registry backup on every boot; a brand-new plane starts empty),
    so a process-local done-once flag would leave the agent permanently
    broken after a reset. Re-verify against the real database every 60s and
    rebuild the schema whenever the probe fails."""
    global _meta_ready, _meta_checked, _editor_ready
    if _meta_ready and time.time() - _meta_checked < 60:
        return
    if _meta_ready:
        try:
            await dp_query("SELECT 1 FROM _sessions LIMIT 0")
            _meta_checked = time.time()
            return
        except Exception:
            _meta_ready = False
            _editor_ready = False  # a reset plane lost the Grafana editor too
    await dp_exec(
        "CREATE TABLE IF NOT EXISTS _conversations ("
        " id bigserial PRIMARY KEY, session_id text NOT NULL, role text NOT NULL,"
        " content text NOT NULL, meta jsonb, created_at timestamptz DEFAULT now())"
    )
    await dp_exec(
        "CREATE INDEX IF NOT EXISTS _conversations_session_idx ON _conversations (session_id, id)"
    )
    await dp_exec(
        "CREATE TABLE IF NOT EXISTS _projects (id text PRIMARY KEY, owner text NOT NULL,"
        " name text NOT NULL, created_at timestamptz DEFAULT now())"
    )
    await dp_exec(
        "CREATE TABLE IF NOT EXISTS _datasources (id text PRIMARY KEY, project_id text NOT NULL,"
        " name text NOT NULL, kind text DEFAULT 'import', created_at timestamptz DEFAULT now())"
    )
    # Self-service accounts (POST /api/signup); env APP_USERS are separate.
    await dp_exec(
        "CREATE TABLE IF NOT EXISTS _users (username text PRIMARY KEY,"
        " pw_hash text NOT NULL, created_at timestamptz DEFAULT now())"
    )
    await dp_exec(
        "CREATE TABLE IF NOT EXISTS _ds_tables (id bigserial PRIMARY KEY, datasource_id text NOT NULL,"
        " logical_name text NOT NULL, physical_table text NOT NULL UNIQUE,"
        " row_count bigint DEFAULT 0, updated_at timestamptz DEFAULT now(),"
        " UNIQUE (datasource_id, logical_name))"
    )
    await dp_exec(
        "CREATE TABLE IF NOT EXISTS _sessions (id text PRIMARY KEY, project_id text NOT NULL,"
        " title text DEFAULT '', datasource_ids jsonb DEFAULT '[]'::jsonb,"
        " created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now())"
    )
    await dp_exec("ALTER TABLE _dashboards ADD COLUMN IF NOT EXISTS project_id text")
    await dp_exec("ALTER TABLE _dashboards ADD COLUMN IF NOT EXISTS session_id text")
    # v17: project language focus, curated per-datasource knowledge documents,
    # and dedicated knowledge-curation conversations bound to a data source.
    await dp_exec("ALTER TABLE _projects ADD COLUMN IF NOT EXISTS language text DEFAULT 'auto'")
    await dp_exec("ALTER TABLE _datasources ADD COLUMN IF NOT EXISTS knowledge text DEFAULT ''")
    await dp_exec("ALTER TABLE _sessions ADD COLUMN IF NOT EXISTS kind text DEFAULT 'analysis'")
    await dp_exec("ALTER TABLE _sessions ADD COLUMN IF NOT EXISTS datasource_id text DEFAULT ''")
    # v31: Confluence reports created from this project (the 'Report' tab).
    await dp_exec(
        "CREATE TABLE IF NOT EXISTS _documents (id text PRIMARY KEY, project_id text NOT NULL,"
        " session_id text DEFAULT '', page_id text NOT NULL, space_key text DEFAULT '',"
        " title text NOT NULL, url text NOT NULL, dashboard_uid text DEFAULT '',"
        " owner text DEFAULT '', created_at timestamptz DEFAULT now(),"
        " updated_at timestamptz DEFAULT now())"
    )
    # v41: per-turn request log — the full trace of how the agent handled each
    # chat turn (planner raw output + parsed plan, the action(s) it ran, the
    # live activity feed, final reply, errors, latency). Lets us verify, read
    # and debug exactly what happened on any turn (previously the only trace
    # was the in-memory job log, lost on GC / pod restart).
    await dp_exec(
        "CREATE TABLE IF NOT EXISTS _request_logs ("
        " id bigserial PRIMARY KEY, session_id text NOT NULL, project_id text DEFAULT '',"
        " username text DEFAULT '', user_msg text DEFAULT '', planner_model text DEFAULT '',"
        " planner_raw text DEFAULT '', plan jsonb, actions jsonb, reply text DEFAULT '',"
        " error text DEFAULT '', latency_ms integer DEFAULT 0, activity jsonb,"
        " created_at timestamptz DEFAULT now())"
    )
    await dp_exec(
        "CREATE INDEX IF NOT EXISTS _request_logs_session_idx ON _request_logs (session_id, id)"
    )
    try:
        await _migrate_legacy()
    except Exception:
        pass
    try:
        for _u, _h in (await dp_query("SELECT username, pw_hash FROM _users", max_rows=5000))["rows"]:
            DB_USERS[_u] = _h
    except Exception:
        pass
    _meta_ready = True
    _meta_checked = time.time()


async def _migrate_legacy():
    """First boot of the workspace model on a data plane that already holds
    tables/dashboards/conversations: gather them into one 'Legacy data'
    project owned by the first account so nothing becomes unreachable."""
    if not APP_USERS:
        return
    if (await dp_query("SELECT count(*) FROM _projects", max_rows=1))["rows"][0][0]:
        return
    schema = await dp_schema()
    legacy = [(t["name"], t["row_count"]) for t in schema["tables"]]
    convs = (await dp_query("SELECT DISTINCT session_id FROM _conversations", max_rows=200))["rows"]
    n_dash = (await dp_query("SELECT count(*) FROM _dashboards", max_rows=1))["rows"][0][0]
    if not legacy and not convs and not n_dash:
        return
    owner = next(iter(APP_USERS))
    pid = "p" + secrets.token_hex(4)
    await dp_exec("INSERT INTO _projects (id, owner, name) VALUES (%s, %s, %s)",
                  [pid, owner, "Legacy data"])
    dsid = "d" + secrets.token_hex(4)
    if legacy:
        await dp_exec("INSERT INTO _datasources (id, project_id, name, kind) VALUES (%s, %s, %s, %s)",
                      [dsid, pid, "Previously loaded tables", "import"])
        for name, rows in legacy:
            await dp_exec(
                "INSERT INTO _ds_tables (datasource_id, logical_name, physical_table, row_count)"
                " VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING", [dsid, name, name, rows])
    await dp_exec("UPDATE _dashboards SET project_id = %s WHERE project_id IS NULL", [pid])
    for (sid,) in convs:
        await dp_exec(
            "INSERT INTO _sessions (id, project_id, title, datasource_ids)"
            " VALUES (%s, %s, %s, %s::jsonb) ON CONFLICT (id) DO NOTHING",
            [re.sub(r"[^a-zA-Z0-9_-]", "", sid)[:64] or "legacy", pid, "Imported conversation",
             json.dumps([dsid] if legacy else [])])


_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def safe_id(v: str) -> str:
    v = (v or "").strip()
    if not _ID_RE.match(v):
        raise HTTPException(status_code=400, detail="invalid id")
    return v


async def own_project(pid: str, user: str) -> dict:
    pid = safe_id(pid)
    r = await dp_query(
        f"SELECT id, name, owner, coalesce(language,'auto') FROM _projects WHERE id = '{pid}'",
        max_rows=1)
    if not r["rows"] or r["rows"][0][2] != user:
        raise HTTPException(status_code=404, detail="project not found")
    return {"id": r["rows"][0][0], "name": r["rows"][0][1], "language": r["rows"][0][3]}


async def own_session(sid: str, user: str) -> dict:
    sid = safe_id(sid)
    r = await dp_query(
        f"SELECT s.id, s.project_id, s.title, s.datasource_ids, p.owner, p.name,"
        f" coalesce(s.kind,'analysis'), coalesce(s.datasource_id,''), coalesce(p.language,'auto')"
        f" FROM _sessions s JOIN _projects p ON p.id = s.project_id WHERE s.id = '{sid}'",
        max_rows=1)
    if not r["rows"] or r["rows"][0][4] != user:
        raise HTTPException(status_code=404, detail="session not found")
    row = r["rows"][0]
    return {"id": row[0], "project_id": row[1], "title": row[2],
            "datasource_ids": row[3] or [], "project_name": row[5],
            "kind": row[6], "datasource_id": row[7], "language": row[8]}


async def own_datasource(dsid: str, user: str) -> dict:
    dsid = safe_id(dsid)
    r = await dp_query(
        f"SELECT d.id, d.project_id, d.name, p.owner FROM _datasources d"
        f" JOIN _projects p ON p.id = d.project_id WHERE d.id = '{dsid}'", max_rows=1)
    if not r["rows"] or r["rows"][0][3] != user:
        raise HTTPException(status_code=404, detail="data source not found")
    return {"id": r["rows"][0][0], "project_id": r["rows"][0][1], "name": r["rows"][0][2]}


async def project_tables(pid: str, ds_ids: list[str] | None = None) -> dict[str, dict]:
    """physical table -> {logical, ds_id, ds_name} for a project, optionally
    restricted to the data sources a session has selected."""
    rows = (await dp_query(
        f"SELECT t.physical_table, t.logical_name, d.id, d.name FROM _ds_tables t"
        f" JOIN _datasources d ON d.id = t.datasource_id WHERE d.project_id = '{safe_id(pid)}'",
        max_rows=500))["rows"]
    out: dict[str, dict] = {}
    for phys, logical, dsid, dsname in rows:
        if ds_ids is not None and dsid not in ds_ids:
            continue
        out[phys] = {"logical": logical, "ds_id": dsid, "ds_name": dsname}
    return out


async def load_history(sid: str) -> list[dict]:
    r = await dp_query(
        f"SELECT role, content FROM (SELECT id, role, content FROM _conversations"
        f" WHERE session_id = '{sid}' ORDER BY id DESC LIMIT {HISTORY_LIMIT}) q ORDER BY id",
        max_rows=HISTORY_LIMIT,
    )
    return [{"role": role, "content": content} for role, content in r["rows"]]


async def save_turn(sid: str, role: str, content: str, meta: dict | None = None):
    await dp_exec(
        "INSERT INTO _conversations (session_id, role, content, meta) VALUES (%s, %s, %s, %s::jsonb)",
        [sid, role, content[:4000], json.dumps(meta or {})],
    )


async def log_request(*, session_id: str, project_id: str = "", username: str = "",
                      user_msg: str = "", planner_model: str = "", planner_raw: str = "",
                      plan: dict | None = None, actions: list | None = None,
                      reply: str = "", error: str = "", latency_ms: int = 0,
                      activity: list | None = None):
    """Persist the full trace of one chat turn. Best-effort — a logging failure
    must never break the turn it is recording."""
    try:
        await dp_exec(
            "INSERT INTO _request_logs (session_id, project_id, username, user_msg,"
            " planner_model, planner_raw, plan, actions, reply, error, latency_ms, activity)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s,%s::jsonb)",
            [session_id, project_id, username, user_msg[:4000], planner_model,
             (planner_raw or "")[:8000], json.dumps(plan or {}, default=str),
             json.dumps(actions or [], default=str), (reply or "")[:4000],
             (error or "")[:2000], int(latency_ms), json.dumps(activity or [], default=str)],
        )
    except Exception:
        pass


# ------------------------------------------------------------------- grafana

def _gf_auth():
    return (GRAFANA_ADMIN_USER, GRAFANA_ADMIN_PASSWORD)


async def gf_save_dashboard(dashboard: dict) -> dict:
    resp = await http_call(
        "POST", f"{DATAPLANE_ENDPOINT}/api/dashboards/db",
        json={"dashboard": dashboard, "overwrite": True, "message": "via analyst agent"},
        auth=_gf_auth(), timeout=60.0)
    if resp.status_code >= 400:
        raise RuntimeError(f"grafana save -> {resp.status_code}: {resp.text[:300]}")
    return resp.json()


async def gf_ds_query(sql: str, fmt: str, frm: str | None = None, to: str | None = None) -> dict:
    """Run a panel query through Grafana's OWN datasource layer (/api/ds/query)
    — exactly what the rendered panel consumes. Catches problems the raw
    db-api check cannot: time_series conversion errors, empty frames, etc.
    Defaults to a wide-open window (all time); pass frm/to (epoch ms strings)
    to render at the EXACT window the published dashboard will use, so $__time*
    macros resolve identically to the live view."""
    body = {
        "from": frm if frm is not None else "0",
        "to": to if to is not None else str(int(time.time() * 1000) + 86400000 * 366),
        "queries": [{
            "refId": "A",
            "datasource": {"type": "postgres", "uid": "analytics-pg"},
            "rawSql": sql,
            "format": fmt,
            "intervalMs": 60000,
            "maxDataPoints": 2000,
        }],
    }
    resp = await http_call("POST", f"{DATAPLANE_ENDPOINT}/api/ds/query", json=body,
                           auth=_gf_auth(), timeout=60.0)
    try:
        data = resp.json()
    except Exception:
        raise RuntimeError(f"ds/query HTTP {resp.status_code}: {resp.text[:200]}")
    a = (data.get("results") or {}).get("A") or {}
    if a.get("error") or (resp.status_code >= 400 and not a.get("frames")):
        raise RuntimeError(a.get("error") or data.get("message") or f"ds/query HTTP {resp.status_code}")
    return a


def summarize_rendered(viz: str, a: dict) -> dict:
    """Deterministic QA checks on a Grafana-rendered result: field shapes,
    null ratios, and red flags the QA agent must address."""
    frames = a.get("frames") or []
    fields: list[dict] = []
    frame_rows: list[int] = []
    series: list[str] = []   # display names, for template accent overrides
    has_time = False
    for fr in frames[:8]:
        schema_fields = (fr.get("schema") or {}).get("fields") or []
        values = (fr.get("data") or {}).get("values") or []
        frame_rows.append(max((len(v) for v in values), default=0))
        nm = (fr.get("schema") or {}).get("name")
        if nm:
            series.append(str(nm))
        for fl, col in zip(schema_fields, values):
            if fl.get("type") == "time":
                has_time = True
            if len(fields) < 12:
                nulls = sum(1 for v in col if v is None)
                fields.append({
                    "field": fl.get("name"), "type": fl.get("type"),
                    "rows": len(col), "nulls": nulls,
                    "sample": [str(v)[:40] if v is not None else None for v in col[:3]],
                })
    total = sum(frame_rows)
    # the actual headline value a stat panel will display (last column, first row)
    stat_value = "?"
    if frames:
        vals0 = (frames[0].get("data") or {}).get("values") or []
        if vals0 and vals0[-1]:
            stat_value = vals0[-1][0]
    flags = []
    if total == 0:
        flags.append("EMPTY: panel renders no data at all")
    for f in fields:
        if f["rows"] and f["nulls"] == f["rows"]:
            flags.append(f"ALL-NULL field '{f['field']}'")
    # Rows exist but every NUMERIC value column is 100% NULL → the panel paints
    # nothing (flat/blank chart, dashes in a stat). Treated as empty for charts;
    # tables may still carry useful text columns, so the drop logic gates on viz.
    num_fields = [f for f in fields if f.get("type") == "number"]
    if num_fields and all(f["rows"] and f["nulls"] == f["rows"] for f in num_fields):
        flags.append("NOVALUES: every numeric field renders all-NULL")
    if viz in _SINGLE_VALUE_VIZ and total != 1:
        flags.append(f"{viz} panel expects exactly 1 value, renders {total}")
    if viz in _SINGLE_VALUE_VIZ and stat_value is None:
        flags.append(f"{viz} renders NULL — the panel will show 'No data'")
    if viz in _SINGLE_VALUE_VIZ and stat_value == 0:
        flags.append(f"SUSPECT: {viz} renders 0 — confirm this is truly zero, not a broken filter/extraction")
    if viz in _TIME_FIRST_VIZ and not has_time:
        flags.append(f"{viz} renders NO time-typed field")
    if not series and len(frames) == 1 and len(fields) > 1:
        # table-shaped (or single-frame timeseries): the value columns after
        # the category/time column are the series
        series = [f["field"] for f in fields[1:] if f.get("type") == "number" and f.get("field")]
    return {"frames": len(frames), "rows": total, "fields": fields, "flags": flags,
            "stat_value": stat_value, "series": list(dict.fromkeys(series))[:8]}


async def qa_render_reports(panels_spec: list[dict], job: dict | None = None,
                            subs: dict[str, str] | None = None) -> list[dict]:
    """Pull every panel's output through Grafana and report what it renders.
    /api/ds/query interpolates macros itself but not dashboard variables, so
    $name filters are inlined with their full value lists first. Panels are
    rendered concurrently (bounded) — they are independent read-only queries."""
    if job is not None:
        job["stage"] = f"QA: rendering {len(panels_spec)} panel(s) through Grafana"

    async def _render(p: dict) -> dict:
        fmt = "time_series" if p.get("viz") in _TIME_FIRST_VIZ else "table"
        rep: dict = {"title": p.get("title"), "viz": p.get("viz"), "sql": p.get("sql")}
        try:
            rendered_sql = sub_for_grafana(p["sql"], subs or {})
            rep["rendered"] = summarize_rendered(p.get("viz", "table"), await gf_ds_query(rendered_sql, fmt))
            # series names feed _panel_json's template accent overrides; the full
            # field list (name + type) drives the category-clarity guard below.
            p["_series"] = rep["rendered"].get("series") or []
            p["_fields"] = rep["rendered"].get("fields") or []
        except Exception as e:
            rep["rendered"] = {"flags": [f"RENDER ERROR: {str(e)[:250]}"]}
        return rep

    results = await gather_bounded(6, *(_render(p) for p in panels_spec))
    reports: list[dict] = []
    for p, r in zip(panels_spec, results):
        if isinstance(r, dict):
            reports.append(r)
        else:  # gather_bounded returned the exception itself — never drop a panel
            reports.append({"title": p.get("title"), "viz": p.get("viz"), "sql": p.get("sql"),
                            "rendered": {"flags": [f"RENDER ERROR: {str(r)[:250]}"]}})
    return reports


async def gf_delete_dashboard(uid: str):
    client = _get_client("dp")
    resp = await client.delete(f"{DATAPLANE_ENDPOINT}/api/dashboards/uid/{uid}",
                               auth=_gf_auth(), timeout=30.0)
    if resp.status_code >= 400 and resp.status_code != 404:
        raise RuntimeError(f"grafana delete -> {resp.status_code}: {resp.text[:200]}")


async def ensure_editor_account():
    """Idempotently create a Grafana user with the Editor role so humans
    can hand-edit agent dashboards (anonymous access stays Viewer-only).
    Re-verified every 5 min — a replaced data plane loses the account."""
    global _editor_ready, _editor_checked
    if not GRAFANA_EDITOR_PASSWORD:
        return
    if _editor_ready and time.time() - _editor_checked < 300:
        return
    client = _get_client("dp")
    r = await client.get(
        f"{DATAPLANE_ENDPOINT}/api/users/lookup?loginOrEmail={GRAFANA_EDITOR_USER}",
        auth=_gf_auth(), timeout=30.0,
    )
    if r.status_code == 200:
        user_id = r.json()["id"]
    else:
        r = await client.post(
            f"{DATAPLANE_ENDPOINT}/api/admin/users",
            json={"name": "Dashboard Editor", "login": GRAFANA_EDITOR_USER,
                  "password": GRAFANA_EDITOR_PASSWORD},
            auth=_gf_auth(), timeout=30.0,
        )
        if r.status_code >= 400:
            raise RuntimeError(f"editor create -> {r.status_code}: {r.text[:200]}")
        user_id = r.json()["id"]
    r = await client.patch(
        f"{DATAPLANE_ENDPOINT}/api/org/users/{user_id}",
        json={"role": "Editor"},
        auth=_gf_auth(), timeout=30.0,
    )
    if r.status_code >= 400:
        raise RuntimeError(f"editor role -> {r.status_code}: {r.text[:200]}")
    _editor_ready = True
    _editor_checked = time.time()


# Per-viz Grafana options. Crucial: piechart/barchart get table-shaped data
# (category row + value row); without reduceOptions.values=true Grafana
# collapses the whole table into ONE slice named after the value column.
PANEL_OPTIONS: dict[str, dict] = {
    "piechart": {
        "reduceOptions": {"values": True, "calcs": [], "fields": ""},
        "pieType": "donut",
        "legend": {"displayMode": "list", "placement": "right", "showLegend": True},
        "tooltip": {"mode": "single"},
    },
    "barchart": {
        "orientation": "auto",
        "showValue": "auto",
        "barWidth": 0.9,
        "groupWidth": 0.7,
        "xTickLabelRotation": -45,
        "legend": {"displayMode": "list", "placement": "bottom", "showLegend": False},
        "tooltip": {"mode": "single"},
    },
    "stat": {
        "reduceOptions": {"values": False, "calcs": ["lastNotNull"], "fields": ""},
        "colorMode": "value",
        "graphMode": "area",
        "justifyMode": "auto",
        # value-only: the panel TITLE already names the metric, so never show the
        # raw SQL column alias (e.g. "max_actions") under the big number.
        "textMode": "value",
    },
    "timeseries": {
        "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
        "tooltip": {"mode": "multi"},
    },
    "table": {},
    "gauge": {
        "reduceOptions": {"values": False, "calcs": ["lastNotNull"], "fields": ""},
        "showThresholdLabels": False,
        "showThresholdMarkers": True,
    },
    "bargauge": {
        "reduceOptions": {"values": True, "calcs": [], "fields": ""},
        "orientation": "horizontal",
        "displayMode": "lcd",
        "valueMode": "color",
        "showUnfilled": True,
        "namePlacement": "auto",
    },
    "histogram": {
        "bucketCount": 30,
        "legend": {"displayMode": "list", "placement": "bottom", "showLegend": False},
        "tooltip": {"mode": "single"},
    },
    # Heatmap consumes time_series frames and buckets them itself
    # ("calculate from data") — same SQL shape as a timeseries panel.
    "heatmap": {
        "calculate": True,
        # Template standard: a sequential BLUES ramp. In scheme mode the cell COLOR
        # tracks intensity directly, so HIGH cells are deep/saturated navy and read
        # boldly while low cells stay pale. (The previous primary-color OPACITY ramp
        # only varied alpha — every high-but-not-peak cell stayed semi-transparent,
        # so high values looked washed out instead of bold.)
        "color": {"mode": "scheme", "scheme": "Blues", "reverse": False, "steps": 128},
        "cellGap": 2,
        "tooltip": {"mode": "single"},
        "legend": {"show": True},
    },
}


# --- dashboard filter variables ($name dropdowns + time-range macros) -------
# Grafana interpolates these only inside a live dashboard; everywhere we run
# panel SQL ourselves (db-api validation, /api/ds/query QA rendering, time-
# range computation) the variables must be substituted with real values first.

_FILTER_NAME_RE = re.compile(r"^[a-zA-Z]\w{0,30}$")
# Only argument-less time macros are safe: Grafana's macro parser stops at the
# first ')' so $__timeFilter(to_date(x,'Y')) gets mangled at render time.
_TIME_FROM_RE = re.compile(r"\$__timeFrom\s*\(\s*\)")
_TIME_TO_RE = re.compile(r"\$__timeTo\s*\(\s*\)")


async def prepare_filters(filters, schema: dict) -> tuple[list[dict], dict[str, str]]:
    """Validate builder-declared filters BY EXECUTION and compute the value
    list each $name expands to. A filter draws values from a raw column or a
    SQL expression (e.g. a ->> JSON extraction); anything whose options query
    fails or yields no values is dropped."""
    tables = {t["name"]: {c["name"] for c in t["columns"]} for t in schema["tables"]}
    out: list[dict] = []
    subs: dict[str, str] = {}
    for f in (filters or [])[:4]:
        if not isinstance(f, dict):
            continue
        name = str(f.get("name") or "").strip().lstrip("$")
        table = str(f.get("table") or "").strip()
        col = str(f.get("column") or "").strip()
        expr = str(f.get("expr") or "").strip().rstrip(";")
        if not _FILTER_NAME_RE.match(name) or name in subs or table not in tables:
            continue
        if col in tables[table]:
            colref = f'"{col}"'
        elif expr and len(expr) < 200 and ";" not in expr:
            # the expression must actually read a column — builders sometimes
            # put CONSTANTS here (e.g. "(20250903)" as a date-from dropdown),
            # which execute fine but turn every panel WHERE into nonsense
            words = set(re.findall(r"[a-zA-Z_]\w*", expr.lower()))
            if not (words & {c.lower() for c in tables[table]}):
                continue
            colref = f"({expr})"
        else:
            continue
        try:
            r = await dp_query(
                f'SELECT DISTINCT ({colref})::text AS v FROM "{table}" '
                f"WHERE ({colref}) IS NOT NULL ORDER BY 1 LIMIT 100", max_rows=100)
            vals = [row[0] for row in r["rows"] if row[0] is not None]
        except Exception:
            continue
        if not vals:
            continue
        subs[name] = ",".join("'" + v.replace("'", "''") + "'" for v in vals)
        out.append({"name": name, "label": (str(f.get("label") or "") or name.title())[:40],
                    "table": table, "colref": colref})
    return out, subs


def sub_for_grafana(sql: str, subs: dict[str, str]) -> str:
    """Inline $name/${name} dashboard variables (needed even for /api/ds/query,
    which interpolates macros but knows nothing about dashboard variables)."""
    for name, csv_val in subs.items():
        sql = re.sub(r"\$\{" + name + r"\}|\$" + name + r"\b", lambda _m, v=csv_val: v, sql)
    return sql


def sub_for_db(sql: str, subs: dict[str, str]) -> str:
    """For raw db-api execution expand $__timeFrom()/$__timeTo() EXACTLY like
    Grafana does (quoted ISO literals) so type errors — e.g. comparing a raw
    bigint against the time range — surface at validation time."""
    sql = sub_for_grafana(sql, subs)
    sql = _TIME_FROM_RE.sub("'1970-01-01T00:00:00Z'", sql)
    return _TIME_TO_RE.sub("'2100-01-01T00:00:00Z'", sql)


_BIND_PARAM_RE = re.compile(r"(?<!:):[a-zA-Z_]\w*")
_DOLLAR_VAR_RE = re.compile(r"\$\{?\w+\}?")


def _strip_sql_strings(sql: str) -> str:
    return re.sub(r"'(?:[^']|'')*'", "''", sql)


def var_usage_error(raw_sql: str, subs: dict[str, str]) -> str:
    """Enforce the one legal form for dashboard variables: <expr> IN ($name).
    Anything else (quoting, =, BETWEEN, manual 'All' handling) breaks once
    Grafana interpolates multi-values — reject with a mechanical fix hint."""
    for name in subs:
        for m in re.finditer(r"\$\{?" + name + r"\}?", raw_sql):
            if not re.search(r"(?i)\bin\s*\(\s*$", raw_sql[:m.start()]):
                return (
                    f"invalid usage of ${name}: the ONLY supported form is  <column or expr> IN (${name}) . "
                    f"Grafana handles the 'All' option automatically — never quote the variable, never compare "
                    f"it to 'all', never use = or BETWEEN with it, and never use $__isMulti/$__all"
                )
    return ""


def sql_static_error(runnable_sql: str) -> str:
    """Deterministic pre-checks with actionable error messages for the fixer."""
    bare = _strip_sql_strings(runnable_sql)
    m = _BIND_PARAM_RE.search(bare)
    if m:
        return (f"bind parameter {m.group(0)} is not supported anywhere. Inline literal values; "
                f"for interactive filtering reference a DECLARED dashboard filter as  col IN ($filtername)")
    m = _DOLLAR_VAR_RE.search(bare)
    if m:
        v = m.group(0)
        if v.startswith("$__"):
            return (f"Grafana macro {v} is not supported — the ONLY allowed macros are $__timeFrom() and "
                    f"$__timeTo(), used as:  <timestamp expr> BETWEEN $__timeFrom() AND $__timeTo()")
        return (f"references dashboard variable {v} but no such filter is declared in \"filters\" — "
                f"declare it there, or inline literal values")
    return ""


# Readability defaults when the builder gives no meaningful unit: stat panels
# get locale formatting (648,899,230 instead of a digit wall); value axes get
# metric-suffix "short" (650M) so big numbers stay legible.
_DEFAULT_UNITS = {"stat": "locale", "gauge": "locale", "timeseries": "short",
                  "barchart": "short", "bargauge": "short", "histogram": "short"}

# ---- designer style vocabulary (whitelist — anything else is dropped) -------
_COLOR_MODES = {
    "palette-classic", "palette-classic-by-name", "thresholds", "fixed",
    "continuous-GrYlRd", "continuous-RdYlGr", "continuous-BlYlRd", "continuous-YlRd",
    "continuous-BlPu", "continuous-YlBl", "continuous-blues", "continuous-reds",
    "continuous-greens", "continuous-purples",
}
_HEATMAP_SCHEMES = {"Spectral", "Turbo", "Viridis", "Magma", "Plasma", "RdYlGn",
                    "RdYlBu", "YlGnBu", "YlOrRd", "Blues", "Greens", "Oranges",
                    "Purples", "Reds", "BuPu", "PuRd"}
_GF_COLOR_RE = re.compile(r"^(#[0-9a-fA-F]{6}|[a-z][a-z-]{2,24})$")




def _semantic_steps(mx: float) -> dict:
    """The design templates' threshold pattern (bad below 50% of scale, warn
    to 80%, good above) scaled onto the panel's value ceiling. Designers
    reverse the order via panel_styles when high is bad."""
    return {"mode": "absolute", "steps": [
        {"color": STYLE_GUIDE["bad"], "value": None},
        {"color": STYLE_GUIDE["warn"], "value": round(mx * 0.5, 4)},
        {"color": STYLE_GUIDE["good"], "value": round(mx * 0.8, 4)},
    ]}


def _style_thresholds(steps) -> dict | None:
    out = []
    for s in (steps or [])[:6]:
        if not isinstance(s, dict) or not _GF_COLOR_RE.match(str(s.get("color") or "")):
            continue
        v = s.get("value")
        out.append({"color": _snap_hex(s["color"]) if s["color"].startswith("#") else s["color"],
                    "value": float(v) if isinstance(v, (int, float)) else None})
    if not out:
        return None
    out.sort(key=lambda s: (s["value"] is not None, s["value"] or 0))
    out[0]["value"] = None  # Grafana requires the base step to be -Infinity
    return {"mode": "absolute", "steps": out}


def _apply_style(viz: str, style: dict, defaults: dict, options: dict):
    """Merge a designer/builder 'style' dict into Grafana panel config.
    Every key and value is validated — unknown or malformed input is ignored,
    so a creative model can never produce an un-renderable panel."""
    if not isinstance(style, dict):
        return
    color = style.get("color")
    if viz in ("timeseries", "barchart") and str(color).startswith("continuous-"):
        color = None  # muddy on lines, flat on similar-magnitude bars — designer guidance enforced
    if viz == "piechart" and color not in ("palette-classic", "palette-classic-by-name"):
        color = None  # anything else paints every slice the same color
    if color in _COLOR_MODES:
        defaults["color"] = {"mode": color}
        if color == "fixed" and _GF_COLOR_RE.match(str(style.get("fixed_color") or "")):
            defaults["color"]["fixedColor"] = _snap_hex(style["fixed_color"])
    th = _style_thresholds(style.get("thresholds"))
    if th:
        defaults["thresholds"] = th
        # unless the style itself picked a color mode, thresholds should drive
        # the color (the baseline may have pre-set a fixed primary)
        if viz in ("stat", "gauge", "bargauge") and color not in _COLOR_MODES:
            defaults["color"] = {"mode": "thresholds"}
    for k in ("min", "max"):
        if isinstance(style.get(k), (int, float)):
            defaults[k] = style[k]
    if isinstance(style.get("decimals"), int) and 0 <= style["decimals"] <= 4:
        defaults["decimals"] = style["decimals"]
    custom = defaults.setdefault("custom", {}) if viz in ("timeseries", "barchart", "histogram") else {}
    if viz == "timeseries":
        if style.get("gradient") in ("none", "opacity", "hue", "scheme"):
            custom["gradientMode"] = style["gradient"]
        if isinstance(style.get("fill"), (int, float)) and 0 <= style["fill"] <= 100:
            custom["fillOpacity"] = style["fill"]
        if style.get("smooth") is False:
            custom["lineInterpolation"] = "linear"
        if style.get("stacked") is True:
            custom["stacking"] = {"mode": "normal", "group": "A"}
        if style.get("bars") is True:
            custom["drawStyle"] = "bars"
        if style.get("points") is True:
            custom["showPoints"] = "always"
    elif viz == "barchart":
        if style.get("gradient") in ("none", "opacity", "hue"):
            custom["gradientMode"] = style["gradient"]
        if style.get("horizontal") is True:
            options["orientation"] = "horizontal"
        if style.get("stacked") is True:
            options["stacking"] = "normal"
    elif viz == "piechart":
        if style.get("donut") is True:
            options["pieType"] = "donut"
        labels = style.get("labels")
        if isinstance(labels, list) and set(labels) <= {"name", "percent", "value"}:
            options["displayLabels"] = labels
    elif viz == "stat":
        if style.get("color_mode") in ("none", "value", "background", "background_solid"):
            options["colorMode"] = style["color_mode"]
    elif viz == "bargauge":
        if style.get("display_mode") in ("gradient", "lcd", "basic"):
            options["displayMode"] = style["display_mode"]
    elif viz == "heatmap":
        if style.get("scheme") in _HEATMAP_SCHEMES:
            options["color"] = {"mode": "scheme", "scheme": style["scheme"], "steps": 64}
        if style.get("calculate") is False:
            # the query is already bucketed (wide frame: a time/x column + one
            # numeric field per y-bucket, e.g. hour-of-day) — use the fields as
            # the y-axis instead of auto-bucketing the VALUE (which made the
            # y-axis show count magnitudes, not the hours users expect)
            options["calculate"] = False
            options["rowsFrame"] = {"layout": "auto"}


def _panel_json(pid: int, p: dict, grid: dict) -> dict:
    viz = p.get("viz", "table")
    if viz not in VIZ_TYPES:
        viz = "table"
    fmt = "time_series" if viz in _TIME_FIRST_VIZ else "table"
    defaults: dict = {}
    unit = p.get("unit") if p.get("unit") in GRAFANA_UNITS and p.get("unit") != "none" else ""
    unit = unit or _DEFAULT_UNITS.get(viz, "")
    if unit:
        defaults["unit"] = unit
    # Baseline = the org design templates' per-viz config (STYLE_GUIDE block):
    # smooth blue-forward lines, donut pies, LCD bar gauges, opacity heatmaps.
    if viz == "timeseries":
        defaults["custom"] = {"drawStyle": "line", "lineWidth": 2, "fillOpacity": 14,
                              "lineInterpolation": "smooth", "showPoints": "never",
                              "spanNulls": True}
        defaults["color"] = {"mode": "palette-classic"}
    elif viz in ("barchart", "piechart"):
        defaults["color"] = {"mode": "palette-classic"}
    elif viz == "histogram":
        defaults["custom"] = {"fillOpacity": 80, "lineWidth": 1}
        defaults["color"] = {"mode": "fixed", "fixedColor": STYLE_GUIDE["primary"]}
    elif viz == "stat":
        defaults["color"] = {"mode": "fixed", "fixedColor": STYLE_GUIDE["primary"]}
    elif viz == "table":
        defaults["custom"] = {"align": "auto", "cellOptions": {"type": "auto"}}
    elif viz == "bargauge":
        if unit in ("percent", "percentunit"):
            mx = 100 if unit == "percent" else 1
            defaults["color"] = {"mode": "thresholds"}
            defaults["thresholds"] = _semantic_steps(mx)
            defaults["min"], defaults["max"] = 0, mx
        else:
            defaults["color"] = {"mode": "fixed", "fixedColor": STYLE_GUIDE["primary"]}
    elif viz == "gauge":
        defaults["color"] = {"mode": "thresholds"}
    options = json.loads(json.dumps(PANEL_OPTIONS.get(viz, {})))
    # overlay whatever the live templates define for this viz (palette edits,
    # legend placement, cell gaps...) — reduceOptions stays data-critical ours
    td = TEMPLATE_VIZ_DEFAULTS.get(viz) or {}
    if td.get("custom"):
        defaults["custom"] = {**defaults.get("custom", {}), **td["custom"]}
    for k, v in (td.get("options") or {}).items():
        if k != "reduceOptions":
            options[k] = json.loads(json.dumps(v))
    _apply_style(viz, p.get("style") or {}, defaults, options)
    if viz == "heatmap" and (options.get("color") or {}).get("mode") != "scheme":
        # Guarantee HIGH-intensity cells read boldly. A baseline/template opacity
        # ramp only varies alpha, so high-but-not-peak cells stay semi-transparent
        # and look washed out. Unless the designer explicitly picked a scheme (in
        # which case mode is already "scheme"), force the bold sequential default
        # whose HIGH end is deep/saturated. Deterministic — runs after the template
        # overlay so an absorbed opacity color cannot override it.
        options["color"] = {"mode": "scheme", "scheme": "Blues", "reverse": False, "steps": 128}
    if viz == "heatmap" and len([s for s in (p.get("_series") or []) if s]) >= 2 \
            and options.get("calculate") is not False:
        # WIDE pivot (time/x column + ≥2 numeric bucket columns, e.g. a 24-column
        # hour-of-day frame): use the COLUMNS as the Y-axis. Without this Grafana's
        # default calculate=true auto-buckets the cell VALUE onto the Y-axis, so an
        # activity-by-hour heatmap shows a meaningless 0..N count scale on the left
        # instead of the hours. Deterministic so it holds even when the designer
        # didn't set style.calculate.
        options["calculate"] = False
        options.setdefault("rowsFrame", {"layout": "auto"})
    if viz == "gauge":
        if not isinstance(defaults.get("max"), (int, float)):
            # without an explicit max a single-value gauge computes max=value and
            # always renders 100% full — derive a sensible ceiling instead
            defaults.setdefault("min", 0)
            if unit == "percent":
                defaults["max"] = 100
            elif unit == "percentunit":
                defaults["max"] = 1
            elif isinstance(p.get("_value_hint"), (int, float)):
                defaults["max"] = _nice_max(p["_value_hint"])
            else:
                defaults["max"] = 100
        defaults.setdefault("thresholds", _semantic_steps(defaults["max"]))
    if viz == "barchart" and (p.get("rows_hint") or 0) > 10:
        # Many categories: long labels collide unless every category gets its
        # own readable row — force horizontal bars with a visible gap between
        # them (the panel itself also grows with the row count in
        # build_dashboard, so labels never overlap).
        options["orientation"] = "horizontal"
        options["barWidth"] = 0.8
    # Template look for multi-series charts: byName overrides walking the
    # accent ramp (an override that matches nothing is inert, so a wrong
    # series name just falls back to palette-classic). Single series → primary.
    overrides: list[dict] = []
    if viz in ("timeseries", "barchart") and (defaults.get("color") or {}).get("mode") == "palette-classic":
        series = list(dict.fromkeys(str(s)[:80] for s in (p.get("_series") or []) if s))
        ramp = STYLE_GUIDE["accents"] + [STYLE_GUIDE["good"], STYLE_GUIDE["warn"]]
        if len(series) == 1:
            defaults["color"] = {"mode": "fixed", "fixedColor": STYLE_GUIDE["primary"]}
        elif 2 <= len(series) <= len(ramp):
            overrides = [{"matcher": {"id": "byName", "options": s},
                          "properties": [{"id": "color",
                                          "value": {"mode": "fixed", "fixedColor": ramp[i]}}]}
                         for i, s in enumerate(series)]
            if viz == "barchart" and isinstance(options.get("legend"), dict):
                options["legend"]["showLegend"] = True
    return {
        "id": pid,
        "title": strip_emoji(p.get("title", f"Panel {pid}")) or p.get("title", f"Panel {pid}"),
        "description": p.get("description", ""),
        "type": viz,
        "gridPos": grid,
        "datasource": {"type": "postgres", "uid": "analytics-pg"},
        "targets": [{
            "refId": "A",
            "format": fmt,
            "rawQuery": True,
            "rawSql": p["sql"],
            "datasource": {"type": "postgres", "uid": "analytics-pg"},
        }],
        "options": options,
        "fieldConfig": {"defaults": defaults, "overrides": overrides},
    }


def _clarify_category_panels(panels: list[dict]) -> None:
    """Deterministic post-QA clarity pass for category charts, run against the
    types Grafana actually rendered (p["_fields"]):

    1. A NUMERIC first column is treated by Grafana as a value series, not an
       axis label — for a bargauge that paints an unreadable grid where both
       columns become rows (the "Phân Phối Số Lượt Quay" bug), and for a barchart
       it blanks the panel ("Bar charts requires a string or time field"). Cast
       the first column to text so it becomes the X-axis / row label.
    2. A many-row bargauge renders as an unreadable LCD grid → show it as bars.

    Holds even when the designer set no style, so a numeric-keyed distribution can
    never ship as the green grid the user reported."""
    CAT = {"barchart", "bargauge", "piechart"}
    for p in panels:
        viz = p.get("viz")
        if viz not in CAT:
            continue
        if viz == "bargauge" and (p.get("rows_hint") or 0) > 8:
            p["viz"] = viz = "barchart"
            p.setdefault("style", {}).setdefault("horizontal", True)
        fields = [f for f in (p.get("_fields") or []) if f.get("field")]
        if len(fields) >= 2 and fields[0].get("type") == "number":
            names = [f["field"] for f in fields]
            cols = [f'"{names[0]}"::text AS "{names[0]}"'] + [f'"{n}"' for n in names[1:]]
            p["sql"] = f'SELECT {", ".join(cols)} FROM (\n{p["sql"]}\n) _cat'


def _strip_self_group_filters(panels: list[dict], filters: list[dict] | None) -> None:
    """A panel that GROUPs BY a column must not also be filtered by that same
    column's dashboard variable — narrowing the selector (or any empty/load-time
    default) blanks the very breakdown the panel exists to show (the "Ảnh Hưởng
    Của ID Bộ Sưu Tập" empty-panel bug). Drop the self-referential
    <col> IN ($var) clause from such panels; other panels keep the filter."""
    for f in (filters or []):
        name = str(f.get("name") or "")
        col = re.sub(r'[()"]', "", str(f.get("colref") or "")).strip()
        if not name or not col:
            continue
        col_re = re.escape(col)
        var_re = r"\$\{?" + re.escape(name) + r"\}?"
        in_clause = col_re + r"\s+in\s*\(\s*" + var_re + r"\s*\)"
        for p in panels:
            sql = p.get("sql") or ""
            if not re.search(r"(?is)group\s+by\b[^;]*\b" + col_re + r"\b", sql):
                continue
            new = re.sub(r"(?is)\s+and\s+" + in_clause, "", sql)            # ... AND col IN ($v)
            if new == sql:
                new = re.sub(r"(?is)\b" + in_clause + r"\s+and\s+", "", sql)  # col IN ($v) AND ...
            if new == sql:
                new = re.sub(r"(?is)\bwhere\s+" + in_clause, "WHERE TRUE", sql)  # sole predicate
            p["sql"] = new


async def compute_time_range(panels_spec: list[dict], subs: dict[str, str] | None = None) -> dict | None:
    """Default the dashboard's time picker to the actual span of the data
    (min..max over every timeseries panel, with a small margin) instead of
    a generic relative range."""
    lo = hi = None
    for p in panels_spec:
        if p.get("viz") not in _TIME_FIRST_VIZ:
            continue
        try:
            inner = sub_for_db(p["sql"], subs or {})
            r = await dp_query(f'SELECT min("time")::text, max("time")::text FROM ({inner}) _t', max_rows=1)
            mn, mx = r["rows"][0]
            if mn and mx:
                lo = mn if lo is None or mn < lo else lo
                hi = mx if hi is None or mx > hi else hi
        except Exception:
            pass
    if not lo or not hi:
        return None

    def _parse(v: str) -> datetime.datetime:
        # Panels mix date columns (naive '2026-04-02') with timestamptz
        # ('2026-04-02 04:00:00+00') — normalize to naive UTC or the
        # subtraction below raises and the dashboard silently shipped with a
        # now-5y picker that squeezed weeks of data into an invisible sliver.
        dt = datetime.datetime.fromisoformat(v)
        if dt.tzinfo is not None:
            dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        return dt

    try:
        dt_lo, dt_hi = _parse(lo), _parse(hi)
        pad = max((dt_hi - dt_lo) * 0.03, datetime.timedelta(hours=1))
        return {"from": (dt_lo - pad).isoformat(), "to": (dt_hi + pad).isoformat()}
    except Exception:
        # Grafana accepts ISO strings directly — an unpadded data range still
        # beats a generic relative default
        return {"from": lo, "to": hi}


_REL_UNIT_MS = {"s": 1000, "m": 60000, "h": 3600000, "d": 86400000,
                "w": 604800000, "M": 2592000000, "y": 31536000000}


def _range_to_ms(time_range: dict | None) -> tuple[str, str]:
    """Resolve the window build_dashboard will ship (compute_time_range's ISO
    dict, or the 'now-5y'→'now' default) to epoch-ms strings for /api/ds/query,
    so a final empty-recheck renders panels at EXACTLY the live time picker."""
    tr = time_range or {"from": "now-5y", "to": "now"}
    now = int(time.time() * 1000)

    def one(expr, fallback):
        s = str(expr)
        if s.lstrip("-").isdigit():
            return s
        if s == "now":
            return str(now)
        m = re.match(r"now-(\d+)([smhdwMy])$", s)
        if m:
            return str(now - int(m.group(1)) * _REL_UNIT_MS[m.group(2)])
        try:
            dt = datetime.datetime.fromisoformat(s)
            if dt.tzinfo is not None:
                dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            return str(int(dt.replace(tzinfo=datetime.timezone.utc).timestamp() * 1000))
        except Exception:
            return fallback

    return one(tr.get("from"), "0"), one(tr.get("to"), str(now + 86400000 * 366))


def _balanced_rows(n: int, per_row: int = 4) -> list[int]:
    """Split n items into rows as evenly as possible (5 → [3,2], 7 → [4,3])
    so no row is left with a lone orphan and a hole beside it."""
    rows = math.ceil(n / per_row)
    base, extra = divmod(n, rows)
    return [base + 1] * extra + [base] * (rows - extra)


# ---- design standard --------------------------------------------------------
# The org design standard LIVES IN GRAFANA: the dashboards tagged 'template'
# ("Business Overview — Team Template" + "... Template (Sections + Insights)",
# maintained on the admin account) define the palette, the per-viz panel
# config and the HTML patterns (hero header, section bars, insight cards).
# The values below are a baked snapshot of those templates so everything keeps
# working when Grafana is unreachable; refresh_design_standard() re-reads them
# periodically so template edits restyle future dashboards without a redeploy.
# Models are TOLD the palette and any hex they emit is snapped to the nearest
# palette color anyway. Neutrals (greys/whites/blacks) pass through untouched.


def _fold_ascii(s: str) -> str:
    """Diacritic-insensitive fold ('Tỷ lệ' -> 'ty le') — used to detect a
    degraded model round that ASCII-stripped Vietnamese titles."""
    s = (s or "").replace("đ", "d").replace("Đ", "D")
    return unicodedata.normalize("NFD", s).encode("ascii", "ignore").decode().casefold().strip()


# HTML patterns reproduced verbatim from the "Sections + Insights" design
# template — palette-parameterized so a template palette change flows through.
_HERO_HTML = (
    '<div style="display:flex;align-items:center;gap:18px;padding:10px 6px;">'
    '<div style="width:6px;height:52px;border-radius:3px;background:{c};"></div>'
    '<div style="flex:1;">'
    '<div style="font-size:27px;font-weight:800;letter-spacing:-.5px;color:{c};line-height:1.1;">{title}</div>'
    '<div style="font-size:14px;color:{muted};margin-top:4px;">{subtitle}</div>'
    '</div>'
    '<div style="text-align:right;font-size:12px;color:{muted};">'
    '<span style="display:inline-block;padding:4px 10px;border:1px solid {muted}44;border-radius:6px;">{badge}</span>'
    '</div></div>'
)
_SECTION_BAR_HTML = (
    '<div style="display:flex;align-items:baseline;gap:12px;border-left:4px solid {accent};'
    'padding:6px 0 6px 12px;margin-top:4px;">'
    '<span style="font-size:15px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;'
    'color:{accent};">{title}</span>'
    '<span style="font-size:12.5px;color:{muted};">{desc}</span></div>'
)
_INSIGHT_CARD_HTML = (
    '<div style="height:100%;box-sizing:border-box;border:1px solid {c}33;border-left:3px solid {c};'
    'border-radius:8px;background:{c}14;padding:12px 14px;">'
    '<div style="font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;'
    'color:{c};margin-bottom:5px;">{mark} {label}</div>'
    '<div style="font-size:14px;font-weight:700;color:{c};margin-bottom:4px;">{headline}</div>'
    '<div style="font-size:12.5px;line-height:1.5;color:{muted};">{body}</div></div>'
)
_CARD_TONES = {"good": "▲", "warn": "●", "bad": "▼"}   # U+25xx — survive strip_emoji
_CARD_LABELS = {"good": "Momentum", "warn": "Watch", "bad": "Risk"}
_TONE_ALIASES = {"good": "good", "positive": "good", "momentum": "good",
                 "warn": "warn", "warning": "warn", "watch": "warn", "neutral": "warn",
                 "bad": "bad", "risk": "bad", "danger": "bad", "negative": "bad"}

# Per-viz config absorbed from the live templates (overrides the baked
# baselines in _panel_json/PANEL_OPTIONS). Filled by refresh_design_standard().
TEMPLATE_VIZ_DEFAULTS: dict[str, dict] = {}
_OPTION_ABSORB = {  # option keys we accept from a template panel, per viz
    "stat": ("colorMode", "graphMode", "justifyMode", "textMode"),
    "piechart": ("pieType", "legend", "displayLabels"),
    "barchart": ("barWidth", "groupWidth", "orientation", "showValue", "stacking", "xTickLabelRotation"),
    "bargauge": ("displayMode", "orientation", "valueMode"),
    "heatmap": ("cellGap", "color", "calculate"),
    "timeseries": ("legend", "tooltip"),
    "histogram": ("bucketCount", "bucketSize"),
    "gauge": ("showThresholdLabels", "showThresholdMarkers"),
}
_tmpl_checked = 0.0


def _absorb_templates(dashes: list[dict]) -> int:
    """Distill the palette and per-viz config out of the template dashboards:
    the most common fixed color is the primary, byName override colors (in
    order) are the series accents, a 3-step threshold gives bad/warn/good."""
    fixed: list[str] = []
    accents: list[str] = []
    sem: tuple | None = None
    absorbed: dict[str, dict] = {}
    for d in dashes:
        for p in d.get("panels") or []:
            t = str(p.get("type"))
            fc = (p.get("fieldConfig") or {}).get("defaults") or {}
            col = fc.get("color") or {}
            fx = str(col.get("fixedColor") or "")
            if col.get("mode") == "fixed" and re.match(r"^#[0-9a-fA-F]{6}$", fx):
                fixed.append(fx)
            steps = [str(s.get("color") or "")
                     for s in ((fc.get("thresholds") or {}).get("steps") or [])]
            steps = [c for c in steps if c.startswith("#")]
            if sem is None and len(steps) >= 3:
                sem = (steps[0], steps[1], steps[-1])   # base=bad, mid=warn, top=good
            for ov in (p.get("fieldConfig") or {}).get("overrides") or []:
                for pr in ov.get("properties") or []:
                    v = pr.get("value")
                    c = str(v.get("fixedColor") or "") if isinstance(v, dict) else ""
                    if re.match(r"^#[0-9a-fA-F]{6}$", c) and c not in accents:
                        accents.append(c)
            if t in VIZ_TYPES and t not in absorbed:
                opts = p.get("options") or {}
                absorbed[t] = {
                    "custom": dict(fc.get("custom") or {}) if t in ("timeseries", "histogram", "table") else {},
                    "options": {k: opts[k] for k in _OPTION_ABSORB.get(t, ()) if k in opts},
                }
    if fixed:
        STYLE_GUIDE["primary"] = max(set(fixed), key=fixed.count)
    if accents:
        pre = [] if STYLE_GUIDE["primary"] in accents else [STYLE_GUIDE["primary"]]
        STYLE_GUIDE["accents"] = (pre + accents)[:6]
    if sem:
        STYLE_GUIDE["bad"], STYLE_GUIDE["warn"], STYLE_GUIDE["good"] = sem
    _rebuild_brand_colors()
    TEMPLATE_VIZ_DEFAULTS.update(absorbed)
    return len(absorbed)


async def refresh_design_standard():
    """Re-read the 'template'-tagged Grafana dashboards (10-min cache) so
    palette/config edits made in Grafana restyle future dashboards without a
    redeploy. Any failure keeps the last absorbed (or baked) standard."""
    global _tmpl_checked
    if time.time() - _tmpl_checked < 600:
        return
    _tmpl_checked = time.time()   # also on failure — never hammer a down data plane
    try:
        client = _get_client("dp")
        r = await client.get(f"{DATAPLANE_ENDPOINT}/api/search",
                             params={"tag": "template", "type": "dash-db", "limit": 8},
                             auth=_gf_auth(), timeout=20.0)
        r.raise_for_status()
        dashes = []
        for h in (r.json() or [])[:4]:
            rr = await client.get(f"{DATAPLANE_ENDPOINT}/api/dashboards/uid/{h.get('uid')}",
                                  auth=_gf_auth(), timeout=20.0)
            if rr.status_code == 200:
                dashes.append((rr.json() or {}).get("dashboard") or {})
        if dashes:
            n = _absorb_templates(dashes)
            print(f"[design] absorbed {len(dashes)} template(s): {n} viz baselines, "
                  f"primary {STYLE_GUIDE['primary']}", flush=True)
    except Exception as e:
        print(f"[design] template refresh failed ({str(e)[:120]}) — using current standard", flush=True)


_DENY_TAGS = "script|svg|iframe|object|embed|link|meta|style"
_HTML_BLOCK_DENY = re.compile(r"(?is)<\s*(" + _DENY_TAGS + r")\b.*?</\s*\1\s*>")
_HTML_TAG_DENY = re.compile(r"(?is)</?\s*(" + _DENY_TAGS + r")\b[^>]*>")
_HTML_ATTR_DENY = re.compile(r"(?i)\s(on\w+|id|srcdoc)\s*=\s*(\"[^\"]*\"|'[^']*'|\S+)")


def sanitize_header_html(html: str) -> str:
    """Defense-in-depth for designer-written header HTML. Grafana sanitizes
    client-side too, but inert leftovers render as escaped text there (e.g.
    <svg> becomes literal markup on the dashboard) — strip them server-side.
    Also enforces the brand style guide (palette snap) and the no-emoji rule."""
    html = _HTML_BLOCK_DENY.sub("", html or "")   # whole <svg>...</svg> blocks
    html = _HTML_TAG_DENY.sub("", html)           # unpaired/self-closing leftovers
    html = _HTML_ATTR_DENY.sub("", html)
    html = snap_to_brand(strip_emoji(html))
    return html.replace("javascript:", "")[:8000]


def build_dashboard(uid: str, title: str, panels_spec: list[dict], insights_md: str = "",
                    time_range: dict | None = None, filters: list[dict] | None = None,
                    design: dict | None = None) -> dict:
    """Deterministic gap-free layout following the org design templates:
    design-system hero header → optional insight cards row → themed sections
    (uppercase divider bars), each with balanced KPI rows (stat/gauge) then
    charts packed in pairs (a chart that can't pair stretches to full width;
    tables/timeseries/heatmaps and many-category charts are always full
    width). Every row sums to 24 columns — no empty space."""
    design = design or {}
    panels: list[dict] = []
    pid, y = 1, 0

    def add_html(content: str, h: int, w: int = 24, x: int = 0):
        nonlocal pid
        panels.append({
            "id": pid, "type": "text", "title": "", "transparent": True,
            "gridPos": {"h": h, "w": w, "x": x, "y": y},
            "options": {"mode": "html", "content": content},
            "fieldConfig": {"defaults": {}, "overrides": []},
        })
        pid += 1

    # Hero header: pre-v28 stored designs carry a free-form "header_html"
    # banner (kept on updates); everything else gets the design-system hero
    # rendered from the designer's structured header (or just the title).
    header = design.get("header") if isinstance(design.get("header"), dict) else {}
    legacy_html = str(design.get("header_html") or "")
    if legacy_html.strip() and not header:
        h = max(3, min(int(design.get("header_h") or 4), 8))
        add_html(sanitize_header_html(legacy_html), h)
        y += h
    else:
        h_title = strip_emoji(str(header.get("title") or ""))[:90] or strip_emoji(title) or title
        h_sub = strip_emoji(str(header.get("subtitle") or ""))[:160]
        h_badge = strip_emoji(str(header.get("badge") or "Data Analyst Agent"))[:60]
        add_html(_HERO_HTML.format(c=STYLE_GUIDE["primary"], muted=STYLE_GUIDE["muted"],
                                   title=htmlmod.escape(h_title),
                                   subtitle=htmlmod.escape(h_sub),
                                   badge=htmlmod.escape(h_badge)), 3)
        y += 3

    # Insight cards row (template pattern: Momentum/Watch/Risk), else the
    # builder's markdown insights block.
    cards = [c for c in (design.get("insight_cards") or [])
             if isinstance(c, dict) and str(c.get("headline") or "").strip()][:4]
    if cards:
        w = 24 // len(cards)
        for i, c in enumerate(cards):
            tone = _TONE_ALIASES.get(str(c.get("tone") or "").lower(), "good")
            col = STYLE_GUIDE[tone]
            add_html(_INSIGHT_CARD_HTML.format(
                c=col, muted=STYLE_GUIDE["muted"], mark=_CARD_TONES[tone],
                label=htmlmod.escape(strip_emoji(str(c.get("label") or _CARD_LABELS[tone]))[:40]),
                headline=htmlmod.escape(strip_emoji(str(c.get("headline")))[:80]),
                body=htmlmod.escape(strip_emoji(str(c.get("body") or ""))[:260]),
            ), 4, w, i * w)
        y += 4
    elif insights_md.strip():
        h = min(3 + insights_md.count("\n") // 2, 8)
        panels.append({
            "id": pid, "type": "text", "title": "",
            "gridPos": {"h": h, "w": 24, "x": 0, "y": y},
            "options": {"mode": "markdown", "content": insights_md},
            "fieldConfig": {"defaults": {}, "overrides": []},
        })
        pid, y = pid + 1, y + h

    def is_full_width(p: dict) -> bool:
        if p.get("viz") in ("timeseries", "table", "heatmap"):
            return True
        # a bar/pie with many categories is unreadable at half width
        return (p.get("rows_hint") or 0) > 10

    def chart_h(p: dict) -> int:
        """Category charts grow with their row count — 25 horizontal bars in a
        fixed 9-unit panel give every label ~10px and they all collide."""
        rows = p.get("rows_hint") or 0
        if p.get("viz") == "barchart" and rows > 10:
            return min(4 + math.ceil(rows * 0.7), 24)   # ≥ ~21px per category row
        if p.get("viz") == "bargauge" and rows > 10:
            return min(3 + math.ceil(rows * 0.6), 20)
        return 9

    def place_group(group: list[dict]):
        """KPI rows (stat/gauge) then paired charts, for one section."""
        nonlocal pid, y
        kpis = [p for p in group if p.get("viz") in _SINGLE_VALUE_VIZ]
        others = [p for p in group if p.get("viz") not in _SINGLE_VALUE_VIZ]
        if kpis:
            i = 0
            row_h = 6 if any(p.get("viz") == "gauge" for p in kpis) else 5
            for size in _balanced_rows(len(kpis)):
                w = 24 // size
                for col in range(size):
                    p = kpis[i]
                    p["panel_id"] = pid  # so the UI can embed this exact panel (d-solo)
                    panels.append(_panel_json(pid, p, {"h": row_h, "w": w, "x": col * w, "y": y}))
                    pid, i = pid + 1, i + 1
                y += row_h

        def place(p: dict, w: int, x: int, h: int = 9):
            nonlocal pid
            p["panel_id"] = pid
            panels.append(_panel_json(pid, p, {"h": h, "w": w, "x": x, "y": y}))
            pid += 1

        pending: dict | None = None  # half-width chart waiting for a partner
        for p in others:
            if is_full_width(p):
                if pending is not None:       # an unpaired half: stretch it — no holes
                    place(pending, 24, 0); y += 9
                    pending = None
                h = chart_h(p)
                place(p, 24, 0, h); y += h
            elif pending is None:
                pending = p
            else:
                place(pending, 12, 0)         # left + right half on one row
                place(p, 12, 12); y += 9
                pending = None
        if pending is not None:
            place(pending, 24, 0); y += 9

    # Designer sections group panels under styled divider bars; panels the
    # designer didn't mention flow into a trailing unnamed group.
    sections = [s for s in (design.get("sections") or []) if isinstance(s, dict) and s.get("title")]
    if sections:
        by_title = {str(p.get("title")): p for p in panels_spec}
        seen: set[str] = set()
        groups: list[tuple[str, str, str, list[dict]]] = []
        for i, s in enumerate(sections[:6]):
            members = [by_title[t] for t in (s.get("panel_titles") or [])
                       if t in by_title and t not in seen and not seen.add(t)]
            if members:
                accent = str(s.get("accent") or "")
                accent = _snap_hex(accent) if re.match(r"^#[0-9a-fA-F]{6}$", accent) \
                    else STYLE_GUIDE["primary"]   # template default: every bar primary
                desc = strip_emoji(str(s.get("desc") or ""))[:120]
                groups.append((strip_emoji(str(s["title"]))[:70], accent, desc, members))
        rest = [p for p in panels_spec if str(p.get("title")) not in seen]
        # Panels the designer forgot to section: KPI tiles (stat/gauge) belong
        # at the TOP under the header, never at the bottom; the rest trails.
        rest_kpis = [p for p in rest if p.get("viz") in _SINGLE_VALUE_VIZ]
        rest_other = [p for p in rest if p.get("viz") not in _SINGLE_VALUE_VIZ]
        if rest_kpis:
            groups.insert(0, ("", "", "", rest_kpis))
        if rest_other:
            groups.append(("", "", "", rest_other))
        for sec_title, accent, desc, members in groups:
            if sec_title:
                add_html(_SECTION_BAR_HTML.format(
                    accent=accent, muted=STYLE_GUIDE["muted"],
                    title=htmlmod.escape(sec_title), desc=htmlmod.escape(desc)), 2)
                y += 2
            place_group(members)
    else:
        place_group(panels_spec)

    templating = [{
        "name": f["name"],
        "label": f["label"],
        "type": "query",
        "datasource": {"type": "postgres", "uid": "analytics-pg"},
        "query": f'SELECT DISTINCT ({f["colref"]})::text FROM "{f["table"]}" WHERE ({f["colref"]}) IS NOT NULL ORDER BY 1',
        "refresh": 1,
        "multi": True,
        "includeAll": True,
        "sort": 0,
        "current": {"text": ["All"], "value": ["$__all"]},
        "options": [],
    } for f in (filters or [])]

    return {
        "uid": uid,
        "title": title or "Analytics Dashboard",
        "tags": ["agent-generated"],
        "timezone": "browser",
        "schemaVersion": 39,
        "version": 0,
        "refresh": "",
        "editable": True,
        "time": time_range or {"from": "now-5y", "to": "now"},
        "templating": {"list": templating},
        "panels": panels,
    }


# ----------------------------------------------------------------------- llm

FALLBACK_MODEL = os.environ.get("LLM_MODEL_FALLBACK", "google/gemma-4-31b-it")


async def llm_chat(messages: list[dict], task: str = "planner", max_tokens: int = 0) -> str:
    primary = MODELS.get(task, MODELS["planner"])
    params = TASK_PARAMS.get(task, {})
    max_tokens = max_tokens or params.get("max_tokens", 3000)
    temperature = params.get("temperature", 0.2)
    # Ordered attempt chain: primary → task's same-tier fallbacks → global floor.
    # De-duplicated, order-preserving. Each model is tried on its correct API
    # (/messages for gpt-5-class, else the high-quota /chat/completions). A model
    # that errors or is quota-exhausted falls through to the next strong peer.
    chain = [primary, *FALLBACKS.get(task, DEFAULT_FALLBACKS), FALLBACK_MODEL]
    seen: set[str] = set()
    ordered = [m for m in chain if m and not (m in seen or seen.add(m))]
    last_exc: Exception | None = None
    for model in ordered:
        try:
            if model in MESSAGES_API_MODELS:
                out = await _llm_messages_api(model, messages, max_tokens, temperature)
            else:
                out = await _llm_chat_completions(model, messages, max_tokens, temperature)
            # Quality regressions are usually silent fallbacks. Make them visible:
            # note whenever a task did NOT run on its intended primary model.
            if model != primary:
                print(f"[llm] task={task!r} fell back to {model!r} (primary {primary!r} "
                      f"failed: {str(last_exc)[:160]})", flush=True)
                note_event("llm_fallback", f"{task}: {primary} → {model}")
            return out
        except Exception as exc:
            # Distinguish expected quota/transport degradation from real bugs so a
            # masked error is debuggable instead of just "the model got worse".
            print(f"[llm] task={task!r} model={model!r} failed: "
                  f"{type(exc).__name__}: {str(exc)[:200]}", flush=True)
            last_exc = exc
    if last_exc:
        raise last_exc
    raise RuntimeError(f"llm_chat: no model available for task {task!r}")


async def _llm_post(url: str, body: dict, headers: dict) -> httpx.Response:
    """POST with retry on connection failures AND 429/5xx — the LLM gateway can
    drop/refuse a connection transiently (DNS blip, pool reset, gateway cycling)
    and the explorer loop fires calls in quick succession into aggressive MaaS
    rate-limiting. Transport errors get the same exponential backoff as 5xx; only
    after exhausting retries does the error propagate so llm_chat can fall back
    to the next model."""
    client = _get_client("llm")
    for attempt in range(5):
        try:
            resp = await client.post(url, json=body, headers=headers)
        except (httpx.TransportError, httpx.TimeoutException) as e:
            # connection refused / reset / DNS / read timeout — retry with backoff
            if attempt < 4:
                note_event("llm_connection", f"{type(e).__name__}")
                await asyncio.sleep(min(2.0 * (2 ** attempt), 30.0))
                continue
            raise RuntimeError(f"LLM connection failed after retries: {type(e).__name__}: {e}") from e
        if resp.status_code == 429 or resp.status_code >= 500:
            try:
                wait = float(resp.headers.get("retry-after", ""))
            except ValueError:
                wait = 2.0 * (2 ** attempt)
            if wait > 120:  # daily quota exhausted — don't wait, let the caller fall back
                resp.raise_for_status()
            if attempt < 4:
                note_event("llm_rate_limit" if resp.status_code == 429 else "llm_connection",
                           f"HTTP {resp.status_code}")
                await asyncio.sleep(min(wait, 30.0))
                continue
        resp.raise_for_status()
        return resp
    raise RuntimeError("LLM unreachable after retries")


async def _llm_chat_completions(model: str, messages: list[dict], max_tokens: int,
                                temperature: float = 0.2) -> str:
    resp = await _llm_post(
        f"{LLM_BASE_URL}/chat/completions",
        {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens},
        {"Authorization": f"Bearer {LLM_API_KEY}"},
    )
    return resp.json()["choices"][0]["message"]["content"] or ""


async def _llm_messages_api(model: str, messages: list[dict], max_tokens: int,
                            temperature: float = 0.2) -> str:
    """Anthropic-style /messages endpoint (how MaaS serves gpt-5). Honors the
    per-task temperature — the quality-defining roles (builder/verifier/designer/
    doc_review) run here, so dropping it left them all at the model default."""
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    convo = [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"]
    if not convo or convo[0]["role"] != "user":
        convo.insert(0, {"role": "user", "content": "(see system instructions)"})
    resp = await _llm_post(
        f"{LLM_BASE_URL}/messages",
        # reasoning models (gpt-5) spend output tokens on thinking BEFORE the
        # visible answer — give generous headroom or the text comes back empty
        {"model": model, "max_tokens": max(max_tokens, 8000), "temperature": temperature,
         "system": system, "messages": convo},
        {"Authorization": f"Bearer {LLM_API_KEY}", "anthropic-version": "2023-06-01"},
    )
    text = "".join(b.get("text", "") for b in resp.json().get("content", []))
    if not text.strip():
        raise RuntimeError(f"{model} returned empty text (stop_reason={resp.json().get('stop_reason')})")
    return text


def plan_actions(plan: dict | None) -> list[dict]:
    """Normalize a planner result into an ordered list of action objects.
    Accepts the multi-action shape {"actions": [...]} and, for robustness
    against model variance, the legacy flat shape {"action": "...", ...}.
    Returns [] when there is nothing actionable (caller supplies a fallback)."""
    if not isinstance(plan, dict):
        return []
    out: list[dict] = []
    raw = plan.get("actions")
    if isinstance(raw, list):
        for it in raw:
            if isinstance(it, dict) and it.get("action"):
                out.append(it)
    if not out and plan.get("action"):
        out.append({k: v for k, v in plan.items() if k != "actions"})
    return out[:4]


# The fast triage planner handles ONLY these single, low-risk action types;
# anything else (dashboards, reports, deeper analysis, multi-intent) escalates.
_TRIVIAL_ACTIONS = {"chat", "chitchat", "clarify", "answer", "remember"}


def should_escalate_plan(plan: dict | None) -> bool:
    """Decide whether the fast planner's result must be re-planned by the deep
    (premium) planner. Escalate when the fast pass produced nothing usable,
    explicitly deferred, was not confident, or the turn is non-trivial /
    multi-intent — i.e. the cheap model must never guess on the hard turns."""
    if not isinstance(plan, dict):
        return True                          # unparseable → cheap model gave up
    if plan.get("escalate"):
        return True                          # cheap model explicitly deferred
    acts = plan_actions(plan)
    if len(acts) != 1:
        return True                          # 0 (unsure) or >1 (multi-intent) → deep
    if plan.get("confident") is False:
        return True
    return acts[0].get("action") not in _TRIVIAL_ACTIONS  # non-trivial → deep


def _balanced_json_objects(text: str):
    """Yield each top-level {...} substring, tracking string literals/escapes so
    braces inside strings don't throw the depth count off. Reasoning models
    (gpt-5 on /messages) often wrap the JSON in prose containing stray braces,
    which the old first-{ .. last-} slice captured as garbage."""
    depth = 0
    start = -1
    in_str = False
    esc = False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start != -1:
                yield text[start:i + 1]


def parse_json_block(text: str) -> dict | None:
    text = re.sub(r"```(?:json)?", "", text or "").strip("` \n")
    if not text:
        return None
    # 1) the common case: the response IS the JSON object.
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # 2) string-aware scan: first balanced object that parses to a dict.
    for candidate in _balanced_json_objects(text):
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    # 3) last resort: the old greedy first-{ .. last-} slice.
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(text[start:end + 1])
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            return None
    return None


async def llm_json(messages: list[dict], task: str, max_tokens: int = 0,
                   trace: dict | None = None) -> dict | None:
    """Call the model and parse a JSON object, with one strict retry. When a
    `trace` dict is passed, record the model used and the raw text of every
    attempt — so a caller (the planner) can persist exactly what came back,
    including the unparseable output of a failed routing call."""
    msgs = list(messages)
    if trace is not None:
        trace.setdefault("model", MODELS.get(task, MODELS["planner"]))
        trace.setdefault("attempts", [])
    for _ in range(2):
        raw = await llm_chat(msgs, task=task, max_tokens=max_tokens)
        if trace is not None:
            trace["attempts"].append(raw)
            trace["raw"] = raw
        parsed = parse_json_block(raw)
        if parsed:
            return parsed
        msgs = msgs + [
            {"role": "assistant", "content": raw},
            {"role": "user", "content": "Invalid response. Reply with ONLY the JSON object matching the contract."},
        ]
    return None


# ------------------------------------------------------------------- prompts



# Appended to PLANNER_RULES only when the Confluence env vars are configured.






def designer_rules() -> str:
    """The art-director system prompt with the CURRENT palette substituted —
    the palette can change at runtime when the Grafana templates are edited."""
    return (_DESIGNER_RULES_TMPL
            .replace("@PRIMARY@", STYLE_GUIDE["primary"])
            .replace("@ACCENTS@", ", ".join(STYLE_GUIDE["accents"]))
            .replace("@GOOD@", STYLE_GUIDE["good"])
            .replace("@WARN@", STYLE_GUIDE["warn"])
            .replace("@BAD@", STYLE_GUIDE["bad"])
            .replace("@MUTED@", STYLE_GUIDE["muted"]))







def lang_directive(language: str) -> str:
    if language == "vi":
        return ("LANGUAGE: This project's language focus is VIETNAMESE — write ALL user-facing text "
                "(replies, dashboard titles, panel descriptions, insights) in Vietnamese WITH FULL "
                "DIACRITICS (never write 'Ty le chuyen doi' for 'Tỷ lệ chuyển đổi'). Keep domain "
                "terms, codes and data values EXACTLY as they appear in the data (e.g. ISSUE_TASK, "
                "campaign codes — never translate them).")
    if language == "en":
        return ("LANGUAGE: This project's language focus is ENGLISH — write all user-facing text in "
                "English. Keep domain terms/codes exactly as they appear in the data.")
    return ("LANGUAGE: Reply in the user's language (mirror their messages). Keep domain terms/codes "
            "exactly as they appear in the data.")



def _json_paths(obj, prefix: str = "", depth: int = 0) -> list[str]:
    """Flatten a JSON object's structure into dotted paths — including the
    first element of arrays-of-objects (e.g. rewards[0].rewardAmount), which
    is exactly the shape tracking exports bury values in."""
    paths: list[str] = []
    if depth > 2 or len(paths) > 24:
        return paths
    if isinstance(obj, dict):
        for k, v in list(obj.items())[:16]:
            p = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, dict):
                paths += _json_paths(v, p, depth + 1)
            elif isinstance(v, list) and v and isinstance(v[0], dict):
                paths += _json_paths(v[0], f"{p}[0]", depth + 1)
            else:
                paths.append(p)
    return paths[:24]


def _merged_json_paths(values) -> list[str]:
    """Key paths merged across sampled values — optional keys (like a rewards
    array that only reward events carry) must still show up."""
    merged: list[str] = []
    for v in values:
        if not (isinstance(v, str) and v.strip()[:1] in "{["):
            continue
        try:
            parsed = json.loads(v)
        except Exception:
            continue
        if isinstance(parsed, dict) and parsed:
            for p in _json_paths(parsed):
                if p not in merged:
                    merged.append(p)
    return merged[:24]


def _json_column_hints(sample: dict | None) -> dict[str, list[str]]:
    """Detect text columns that actually hold JSON objects (very common in
    tracking exports) — agents need the key PATHS to write ->> extractions."""
    hints: dict[str, list[str]] = {}
    if not sample or not sample.get("rows"):
        return hints
    for ci, cname in enumerate(sample["columns"]):
        merged = _merged_json_paths(
            row[ci] if ci < len(row) else None for row in sample["rows"][:10])
        if merged:
            hints[cname] = merged
    return hints


def schema_prompt(schema: dict, samples: dict[str, dict],
                  labels: dict[str, str] | None = None) -> str:
    lines = ["DATABASE SCHEMA (with real data profiles):"]
    for t in schema["tables"]:
        src = f' — {labels[t["name"]]}' if labels and labels.get(t["name"]) else ""
        lines.append(f'\nTable "{t["name"]}" ({t["row_count"]} rows){src}')
        d = t.get("dictionary") or {}
        if d.get("description"):
            lines.append(f'  About: {d["description"]}')
        dcols = d.get("columns") or {}
        jhints = _json_column_hints(samples.get(t["name"]))
        for c in t["columns"]:
            info = dcols.get(c["name"], "")
            extra = []
            if isinstance(info, dict):
                if info.get("desc"):
                    extra.append(info["desc"])
                stats = []
                if info.get("distinct") is not None:
                    stats.append(f"distinct={info['distinct']}")
                if info.get("min") is not None and info.get("max") is not None:
                    stats.append(f"range {info['min']}..{info['max']}")
                if info.get("top"):
                    if info.get("enum"):
                        tops = ", ".join(f"{v}({n})" for v, n in info["top"][:24])
                        stats.append(f"ALL values: {tops}")
                    else:
                        tops = ", ".join(f"{v}({n})" for v, n in info["top"][:6])
                        stats.append(f"top: {tops}")
                if stats:
                    extra.append("[" + "; ".join(stats) + "]")
            elif isinstance(info, str) and info and info != c["type"]:
                extra.append(info)
            if c["name"] in jhints:
                extra.append(
                    f"[JSON object text — query with ({c['name']}::jsonb->>'key'); "
                    f"keys seen: {', '.join(jhints[c['name']])}]"
                )
            suffix = (" — " + " ".join(extra)) if extra else ""
            lines.append(f'  - {c["name"]} ({c["type"]}){suffix}')
        s = samples.get(t["name"])
        if s and s["rows"]:
            lines.append(f'  Sample: {json.dumps(s["rows"][:2], default=str, ensure_ascii=False)}')
    return "\n".join(lines)


# ------------------------------------------------------------- data loading

def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9_]+", "_", str(name).strip().lower()).strip("_")
    if not s:
        s = "col"
    if s[0].isdigit():
        s = "t_" + s
    return s[:IDENT_MAX]


def read_pasted(content: bytes) -> pd.DataFrame:
    """Parse pasted CSV/TSV text (paste path only — file imports stream
    through file_sheets instead). sep=None + python engine sniffs
    comma/semicolon/tab delimiters."""
    last_err: Exception | None = None
    for enc in ("utf-8-sig", "latin-1"):
        try:
            return pd.read_csv(io.BytesIO(content), sep=None, engine="python", encoding=enc)
        except UnicodeDecodeError as e:
            last_err = e
    raise ValueError(f"could not decode the pasted text: {last_err}")


# --- streaming file parsing (multi-GB safe) ---------------------------------

def sniff_csv(path: str) -> tuple[str, str]:
    """(encoding, delimiter) from the head of the file — never load it whole."""
    with open(path, "rb") as f:
        head = f.read(256 * 1024)
    enc = "utf-8-sig"
    try:
        sample = head.decode("utf-8-sig")
    except UnicodeDecodeError:
        enc, sample = "latin-1", head.decode("latin-1", errors="replace")
    try:
        sep = csv.Sniffer().sniff(sample[:8000], delimiters=",;\t|").delimiter
    except Exception:
        first = sample.splitlines()[0] if sample.splitlines() else ""
        sep = max(",;\t|", key=first.count) if first else ","
    return enc, sep


def detect_row_wrap(df: pd.DataFrame, sep: str) -> bool:
    """Spot double-encoded exports where each data line is itself one quoted
    CSV field: every column but the first is null, and the first column's
    values still contain the delimiter. (Seen in the wild from SQL-lab
    exports — without repair the JSON inside is unqueryable.)"""
    if df.shape[1] < 3 or df.empty:
        return False
    sub = df.head(200)
    all_null_share = sub.iloc[:, 1:].isna().all(axis=1).mean()
    first = sub.iloc[:, 0].dropna().astype(str)
    if not len(first):
        return False
    return all_null_share >= 0.95 and (first.str.contains(re.escape(sep)).mean() >= 0.9)


def infer_numerics(df: pd.DataFrame) -> pd.DataFrame:
    """After a row-wrap repair every column is text — recover real dtypes."""
    for c in df.columns:
        if not (pd.api.types.is_string_dtype(df[c]) or df[c].dtype == object):
            continue
        nonnull = df[c].notna().sum()
        if not nonnull:
            continue
        converted = pd.to_numeric(df[c], errors="coerce")
        if converted.notna().sum() / nonnull >= 0.98:
            df[c] = converted
    return df


def repair_row_wrap(df: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    """Re-parse each wrapped line (the value of column 1) as a real CSV row.
    csv.reader unescapes the doubled quotes, so embedded JSON becomes valid."""
    rows = []
    for v in df.iloc[:, 0].tolist():
        if v is None or (isinstance(v, float) and math.isnan(v)):
            continue
        try:
            parsed = next(csv.reader([str(v)]))
        except Exception:
            continue
        if len(parsed) < len(columns):
            parsed += [None] * (len(columns) - len(parsed))
        rows.append(parsed[:len(columns)])
    rep = pd.DataFrame(rows, columns=columns, dtype=object)
    rep = rep.replace("", np.nan).infer_objects(copy=False)
    return infer_numerics(rep)


def _slug_columns(df: pd.DataFrame) -> pd.DataFrame:
    cols, seen = [], set()
    for c in df.columns:
        s = slugify(c)
        base, n = s, 2
        while s in seen:
            s, n = f"{base}_{n}", n + 1
        seen.add(s)
        cols.append(s)
    df.columns = cols
    return df


def file_sheets(path: str, filename: str) -> list[tuple[str, object]]:
    """[(sheet_name, chunk_iterator_factory)] for a file ON DISK. CSV streams
    in CSV_CHUNK_ROWS chunks; .xlsx streams row-by-row via openpyxl; legacy
    .xls falls back to one full read (those files are tiny by format limits)."""
    name = (filename or "").lower()
    stem = Path(filename).stem.strip() or "data"

    if name.endswith((".csv", ".tsv", ".txt")):
        enc, sep = sniff_csv(path)

        def csv_iter():
            reader = pd.read_csv(path, sep=sep, encoding=enc, chunksize=CSV_CHUNK_ROWS,
                                 low_memory=True, on_bad_lines="skip")
            wrap = None  # decided once, on the first chunk
            columns = None
            for chunk in reader:
                if wrap is None:
                    wrap = detect_row_wrap(chunk, sep)
                    columns = list(chunk.columns)
                yield repair_row_wrap(chunk, columns) if wrap else chunk
        return [(stem, csv_iter)]

    if name.endswith(".xlsx"):
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        sheets = []
        for ws_name in wb.sheetnames:
            def xlsx_iter(_n=ws_name):
                wb2 = openpyxl.load_workbook(path, read_only=True, data_only=True)
                ws = wb2[_n]
                rows_iter = ws.iter_rows(values_only=True)
                header = next(rows_iter, None)
                if not header:
                    wb2.close()
                    return
                header = [str(h) if h is not None else f"col_{i+1}" for i, h in enumerate(header)]
                buf: list = []
                for row in rows_iter:
                    buf.append(row)
                    if len(buf) >= CSV_CHUNK_ROWS:
                        yield pd.DataFrame(buf, columns=header)
                        buf = []
                if buf:
                    yield pd.DataFrame(buf, columns=header)
                wb2.close()
            sheets.append((str(ws_name).strip() or stem, xlsx_iter))
        wb.close()
        return sheets

    # .xls and friends: format caps at 65k rows — a single read is fine
    frames = pd.read_excel(path, sheet_name=None)
    return frame_sheets({str(k).strip() or stem: v for k, v in frames.items()})


def frame_sheets(frames: dict[str, pd.DataFrame]) -> list[tuple[str, object]]:
    return [(logical, (lambda _df=df: iter([_df]))) for logical, df in frames.items() if not df.empty]


# --- structure transforms (JSON extraction into real columns) ---------------

_PATH_TOKEN_RE = re.compile(r"([^.\[\]]+)|\[(\d+)\]")


def parse_json_path(path: str) -> list:
    """'rewards[0].rewardAmount' -> ['rewards', 0, 'rewardAmount']"""
    toks: list = []
    for key, idx in _PATH_TOKEN_RE.findall(str(path)):
        toks.append(int(idx) if idx != "" else key)
    return toks


def apply_transforms(df: pd.DataFrame, transforms: list[dict]) -> pd.DataFrame:
    """Materialize approved JSON extractions as real columns, chunk by chunk."""
    for tf in transforms or []:
        src = slugify(str(tf.get("source") or ""))
        new = slugify(str(tf.get("column") or ""))
        toks = parse_json_path(tf.get("path") or "")
        if not src or not new or not toks or src not in df.columns or new in df.columns:
            continue

        def _get(v, _toks=toks):
            if not isinstance(v, str) or v[:1] not in "{[":
                return None
            try:
                o = json.loads(v)
                for t in _toks:
                    o = o[t]
                return o
            except Exception:
                return None

        col = df[src].map(_get)
        kind = str(tf.get("type") or "text")
        if kind == "numeric":
            col = pd.to_numeric(col, errors="coerce")
        elif kind == "boolean":
            col = col.map(lambda x: x if isinstance(x, bool)
                          else (str(x).lower() == "true" if x is not None else None))
        elif kind == "timestamp":
            col = pd.to_datetime(col, errors="coerce")
        else:
            col = col.map(lambda x: json.dumps(x, ensure_ascii=False)
                          if isinstance(x, (dict, list)) else (None if x is None else str(x)))
        df[new] = col
    return df


def jsonb_extract_sql(source_col: str, path: str) -> str:
    """SQL expression mirroring apply_transforms for in-database restructuring."""
    toks = parse_json_path(path)
    expr = f'"{source_col}"::jsonb'
    for t in toks[:-1]:
        expr += f"->{t}" if isinstance(t, int) else "->'" + str(t).replace("'", "''") + "'"
    last = toks[-1]
    expr += f"->>{last}" if isinstance(last, int) else "->>'" + str(last).replace("'", "''") + "'"
    return f"({expr})"


# --- streaming load into the data plane --------------------------------------

def _conform(df: pd.DataFrame, types: dict[str, str]) -> pd.DataFrame:
    """Force a later chunk (or appended file) into the table's column set and
    types — missing columns become NULL, extras are dropped by selection."""
    for c, t in types.items():
        if c not in df.columns:
            df[c] = None
            continue
        try:
            if t == "bigint":
                df[c] = pd.to_numeric(df[c], errors="coerce").round().astype("Int64")
            elif t == "double precision":
                df[c] = pd.to_numeric(df[c], errors="coerce")
            elif t == "boolean":
                df[c] = df[c].map(lambda x: x if isinstance(x, bool) or x is None
                                  else str(x).strip().lower() in ("true", "1", "yes", "t"))
            elif t.startswith("timestamp"):
                df[c] = pd.to_datetime(df[c], errors="coerce", format="mixed")
        except Exception:
            pass
    return df[list(types.keys())]


def _prepare_chunk(chunk, transforms: list[dict],
                   types: dict[str, str]) -> tuple[dict, list, list, set]:
    """CPU-bound per-chunk prep (slug → datetimes → JSON transforms → conform →
    encode to row tuples). Runs in a worker thread via asyncio.to_thread so the
    event loop stays free to answer the platform's /health probe — a long
    synchronous pandas pass on the loop used to starve /health and the runtime
    would restart the pod mid-load. When `types` is empty it is derived from
    this (first) chunk and returned so the rest of the stream reuses it."""
    df = _slug_columns(chunk)
    df = coerce_datetimes(df)
    df = apply_transforms(df, transforms)
    extra: set[str] = set()
    if types:
        extra = set(df.columns) - set(types)
        df = _conform(df, types)
    else:
        types = {c: pg_type(df[c]) for c in df.columns}
    cols = list(types.keys())
    rows = [[py_value(v) for v in row] for row in df[cols].itertuples(index=False, name=None)]
    return types, cols, rows, extra


async def stream_load_table(table: str, chunk_iter, transforms: list[dict],
                            job: dict | None, label: str,
                            existing_types: dict[str, str] | None = None) -> dict:
    """Stream chunks into Postgres through the db-api: the first chunk fixes
    the column types (or the existing table's types when appending); every
    batch stays well under the data plane's body-size cap."""
    types: dict[str, str] = dict(existing_types or {})
    created = bool(existing_types)
    inserted = 0
    rows_per_batch = 4000
    extra_cols: set[str] = set()

    # Pull AND transform each chunk in a worker thread; only the network I/O
    # (CREATE TABLE + batched /load) runs on the event loop. This keeps /health
    # responsive throughout a multi-minute large-file load, so the platform's
    # liveness probe never restarts the pod mid-import.
    gen = chunk_iter()
    sentinel = object()
    while True:
        chunk = await asyncio.to_thread(next, gen, sentinel)
        if chunk is sentinel:
            break
        types, cols, rows, extra = await asyncio.to_thread(
            _prepare_chunk, chunk, transforms, types)
        extra_cols |= extra
        if not created:
            ddl_cols = ", ".join(f'"{c}" {types[c]}' for c in types)
            await dp_exec(f'CREATE TABLE "{table}" ({ddl_cols})')
            created = True
        if rows and inserted == 0:
            est = max(len(json.dumps(rows[:50], default=str)) // max(len(rows[:50]), 1), 20)
            rows_per_batch = max(500, min(10000, LOAD_BATCH_TARGET_BYTES // est))
        for i in range(0, len(rows), rows_per_batch):
            r = await dp_load(table, cols, rows[i:i + rows_per_batch])
            inserted += r["inserted"]
            if job is not None and inserted % (rows_per_batch * 4) < rows_per_batch:
                job["stage"] = f"loading '{label}' — {inserted:,} rows so far"
        del rows

    if not created:  # nothing parsed — surface a clear error, never an empty table
        raise ValueError("no rows found")
    return {"table": table, "rows_inserted": inserted, "columns": types,
            "ignored_columns": sorted(extra_cols)}


def coerce_datetimes(df: pd.DataFrame) -> pd.DataFrame:
    """CSV text columns that are really timestamps -> datetime64, so
    they land as Postgres timestamp and work in timeseries panels."""
    for c in df.columns:
        # pandas >= 3 gives text columns the 'str' dtype, older gives 'object'
        if pd.api.types.is_string_dtype(df[c]) or df[c].dtype == object:
            converted = pd.to_datetime(df[c], errors="coerce", format="mixed")
            nonnull = df[c].notna().sum()
            if nonnull and converted.notna().sum() / nonnull >= 0.9:
                df[c] = converted
    return df


def pg_type(series: pd.Series) -> str:
    if pd.api.types.is_bool_dtype(series):
        return "boolean"
    if pd.api.types.is_integer_dtype(series):
        return "bigint"
    if pd.api.types.is_float_dtype(series):
        return "double precision"
    if pd.api.types.is_datetime64_any_dtype(series):
        return "timestamp"
    return "text"


def py_value(v):
    if v is None:
        return None
    if isinstance(v, float) and math.isnan(v):
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, (pd.Timestamp, datetime.datetime, datetime.date)):
        return v.isoformat()
    if isinstance(v, np.integer):
        return int(v)
    if isinstance(v, np.floating):
        return float(v)
    if isinstance(v, np.bool_):
        return bool(v)
    if isinstance(v, (int, float, bool, str)):
        return v
    return str(v)


async def table_pg_types(table: str) -> dict[str, str]:
    r = await dp_query(
        f"SELECT column_name, data_type FROM information_schema.columns "
        f"WHERE table_schema='public' AND table_name='{table}' ORDER BY ordinal_position")
    return {c: t for c, t in r["rows"]}


def _is_orderable(pg_t: str) -> bool:
    return pg_t.startswith(("bigint", "integer", "smallint", "numeric", "real",
                            "double", "timestamp", "date", "time"))


async def compute_column_stats(table: str, types: dict, total_rows: int | None = None) -> dict:
    """Real per-column stats: distinct counts, ranges, top values for
    categoricals. Tables beyond PROFILE_SAMPLE_ROWS are profiled on a sample
    so a 30M-row import doesn't stall on count(DISTINCT) per column."""
    src = f'"{table}"'
    if total_rows and total_rows > PROFILE_SAMPLE_ROWS:
        src = f'(SELECT * FROM "{table}" LIMIT {PROFILE_SAMPLE_ROWS}) _smp'
    parts = ["count(*) AS total_rows"]
    cols = list(types.keys())
    for i, c in enumerate(cols):
        parts.append(f'count(DISTINCT "{c}") AS d{i}')
        if _is_orderable(types[c]):
            parts.append(f'min("{c}")::text AS mn{i}')
            parts.append(f'max("{c}")::text AS mx{i}')
    agg = await dp_query(f'SELECT {", ".join(parts)} FROM {src}', max_rows=1)
    vals = dict(zip(agg["columns"], agg["rows"][0]))

    stats: dict[str, dict] = {}
    for i, c in enumerate(cols):
        s: dict = {"distinct": vals.get(f"d{i}")}
        if _is_orderable(types[c]):
            s["min"], s["max"] = vals.get(f"mn{i}"), vals.get(f"mx{i}")
        stats[c] = s

    # Enum-like columns (these are what filters/groups use): collect the value
    # set from the FULL table, not the sample — a status/type value that first
    # appears after row 500k would otherwise be invisible to every agent. The
    # sample-level distinct count is only the cheap prefilter; the GROUP BY
    # below is exact (a value count beyond 24 demotes the column to "top
    # values only").
    for c in cols:
        d = stats[c].get("distinct") or 0
        if 0 < d <= 24 and not types[c].startswith(("double", "real", "timestamp")):
            try:
                top = await dp_query(
                    f'SELECT "{c}"::text, count(*) FROM "{table}" GROUP BY 1 ORDER BY 2 DESC LIMIT 25',
                    max_rows=25,
                )
                rows = [[v, n] for v, n in top["rows"]]
                if len(rows) <= 24:
                    stats[c]["top"] = rows
                    stats[c]["distinct"] = len(rows)
                    stats[c]["enum"] = True   # the COMPLETE value set
                else:
                    stats[c]["top"] = rows[:10]
            except Exception:
                pass
    return stats


async def _dict_upsert(table: str, desc: str, cols: dict):
    await dp_exec(
        "INSERT INTO _data_dictionary (table_name, description, columns_json, updated_at) "
        "VALUES (%s, %s, %s::jsonb, now()) "
        "ON CONFLICT (table_name) DO UPDATE SET description=EXCLUDED.description, "
        "columns_json=EXCLUDED.columns_json, updated_at=now()",
        [table, desc, json.dumps(cols, default=str)],
    )


async def profile_table(table: str, types: dict, notes: str,
                        language: str = "auto", total_rows: int | None = None) -> dict:
    """PROFILER agent: real stats + LLM -> data dictionary entry + suggestions."""
    stats = await compute_column_stats(table, types, total_rows)
    sample = await dp_query(f'SELECT * FROM "{table}" LIMIT 5', max_rows=5)

    user = (
        f'Table "{table}", column types: {json.dumps(types)}\n'
        f"User notes about this data: {notes or '(none provided)'}\n"
        f"Column stats (distinct/min/max/top values with counts): {json.dumps(stats, default=str)[:3000]}\n"
        f"Sample rows ({sample['columns']}): {json.dumps(sample['rows'], default=str, ensure_ascii=False)[:2000]}\n"
        f"{lang_directive(language)}"
    )
    profile = await llm_json(
        [{"role": "system", "content": PROFILER_RULES}, {"role": "user", "content": user}],
        task="profiler",
    ) or {}

    desc = profile.get("description") or (notes.strip() or "Loaded from upload")
    col_notes = profile.get("columns") or {}
    columns_json = {
        c: {"type": t, "desc": str(col_notes.get(c, ""))[:200], **stats.get(c, {})}
        for c, t in types.items()
    }
    await _dict_upsert(table, desc, columns_json)
    return profile


async def add_dictionary_note(schema: dict, table: str, column: str, note: str) -> bool:
    """Persist a user-provided fact about a table/column into the data
    dictionary, so every future prompt knows it (e.g. answers to the
    profiler's clarification questions)."""
    if not note:
        return False
    names = [t["name"] for t in schema["tables"]]
    if table not in names:
        match = [n for n in names if table and (table in n or n in table)]
        if len(match) == 1:
            table = match[0]
        elif len(names) == 1:
            table = names[0]
        else:
            return False
    r = await dp_query(f"SELECT description, columns_json FROM _data_dictionary WHERE table_name = '{table}'")
    desc, cols = (r["rows"][0] if r["rows"] else ("", {}))
    desc, cols = desc or "", cols or {}
    if column and column in cols:
        info = cols[column] if isinstance(cols[column], dict) else {}
        prev = (info.get("desc") or "").strip()
        info["desc"] = ((prev + " | ") if prev else "") + f"User: {note}"
        cols[column] = info
    else:
        fact = f"{column}: {note}" if column else note
        desc = ((desc.rstrip(". ") + ". ") if desc else "") + f"User note: {fact}"
    await _dict_upsert(table, desc[:1500], cols)
    return True


async def ensure_profiles(schema: dict):
    """Lazily deep-profile tables that don't have stats yet (e.g. loaded by
    an older agent version or directly via SQL)."""
    for t in schema["tables"]:
        d = t.get("dictionary") or {}
        cols = d.get("columns") or {}
        profiled = cols and all(isinstance(v, dict) and "distinct" in v for v in cols.values())
        if profiled:
            continue
        try:
            types = {c["name"]: c["type"] for c in t["columns"]}
            await profile_table(t["name"], types, d.get("description") or "")
            t["dictionary"] = None  # caller should re-fetch; mark stale
        except Exception:
            pass


# ------------------------------------------------------------------ agents

async def schema_context(project_id: str, ds_ids: list[str] | None,
                         profile_missing: bool = False
                         ) -> tuple[dict, dict[str, dict], dict[str, str], str]:
    """(schema, allowed, labels, schema_text) scoped to a project's data
    sources: live schema filtered to the selected sources, 3-row samples,
    sheet labels, and the prompt text every agent receives."""
    allowed = await project_tables(project_id, ds_ids)

    async def fetch() -> dict:
        schema = await dp_schema()
        schema["tables"] = [t for t in schema["tables"] if t["name"] in allowed]
        return schema

    schema = await fetch()
    if profile_missing and schema["tables"]:
        try:
            await ensure_profiles(schema)
            if any(t.get("dictionary") is None for t in schema["tables"]):
                schema = await fetch()
        except Exception:
            pass
    # Per-table sample fetches are independent read-only queries → run them at once.
    tnames = [t["name"] for t in schema["tables"]]
    sample_res = await gather_bounded(
        8, *(dp_query(f'SELECT * FROM "{n}" LIMIT 3', max_rows=3) for n in tnames))
    samples = {n: r for n, r in zip(tnames, sample_res) if isinstance(r, dict)}
    labels = {phys: f'sheet "{a["logical"]}" from data source "{a["ds_name"]}"'
              for phys, a in allowed.items() if a["logical"] != phys}
    return schema, allowed, labels, schema_prompt(schema, samples, labels)


_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


async def validate_sql(goal: str, title: str, sql: str, schema_text: str,
                       subs: dict[str, str] | None = None,
                       viz: str | None = None) -> tuple[str, dict | None, str]:
    """Run SQL (with dashboard variables substituted for execution); on failure
    the FIXER model repairs it (2 retries). Returns (sql, result_preview, error)
    where sql keeps its $variables intact for the live dashboard."""
    subs = subs or {}
    fixer_system = (
        "You fix PostgreSQL queries. Respond with ONLY the corrected SQL, no fences, no commentary.\n"
        "Hard rules: table names must be copied EXACTLY from the schema (long generated names included); "
        "bind parameters (:name) do not exist here — inline literal values instead.\n"
        + (("Available dashboard filter variables (usable ONLY as  col IN ($name)): "
            + ", ".join("$" + k for k in subs) + ".\n") if subs else
           "No dashboard filter variables are declared — do not use any $name placeholders.\n")
        + schema_text
    )
    last_err = ""
    for attempt in range(3):
        stripped = sql.strip().rstrip(";").strip()
        runnable = sub_for_db(stripped, subs)
        if not re.match(r"^(select|with)\b", stripped, re.IGNORECASE):
            last_err = "only SELECT/WITH statements are allowed"
        else:
            last_err = var_usage_error(stripped, subs) or sql_static_error(runnable)
            if not last_err:
                try:
                    result = await dp_query(runnable, max_rows=50)
                    first = result["rows"][0][0] if result["rows"] else None
                    if viz in VIZ_TYPES - _SINGLE_VALUE_VIZ and not result["rows"]:
                        last_err = (
                            "query returns 0 rows against the live data — the WHERE clause is over-filtering "
                            "(check filter variable usage and the actual value spellings); the panel must show data"
                        )
                    elif viz in _SINGLE_VALUE_VIZ and (not result["rows"] or result["rows"][0][-1] is None):
                        last_err = (
                            f"{viz} query returns NULL/no value — the panel would show 'No data'. The aggregation "
                            "matches nothing (wrong key/path/filter) — fix the WHERE/extraction so it yields a real "
                            "number, or use COALESCE only when zero is genuinely the correct answer"
                        )
                    elif (viz in _TIME_FIRST_VIZ and first is not None
                            and not (isinstance(first, str) and _ISO_DATE_RE.match(first))):
                        last_err = (
                            f"viz={viz} requires the FIRST column to be a real timestamp aliased AS time, "
                            f"but it returned {first!r}. Convert it: epoch-ms bigint -> to_timestamp(col/1000); "
                            f"yyyymmdd integer -> to_date(col::text,'YYYYMMDD'); then ORDER BY time."
                        )
                    else:
                        preview = {
                            "columns": result["columns"],
                            "rows": result["rows"][:3],
                            "row_count": result["row_count"],
                        }
                        return stripped, preview, ""
                except Exception as e:
                    last_err = str(e)
                    if "$__time" in stripped and "invalid input syntax" in last_err:
                        last_err += (
                            "\nHINT: the expression compared with $__timeFrom()/$__timeTo() must be a real "
                            "timestamp: epoch-ms bigint -> to_timestamp(col/1000); "
                            "yyyymmdd integer -> to_date(col::text,'YYYYMMDD')."
                        )
        if attempt < 2:
            fix = await llm_chat([
                {"role": "system", "content": fixer_system},
                {"role": "user", "content": f"User goal: {goal}\nPanel: {title}\nSQL:\n{sql}\nError: {last_err}\nReturn the corrected SELECT statement only."},
            ], task="fixer")
            sql = re.sub(r"```(?:sql)?", "", fix).strip("` \n")
    return sql, None, last_err


async def validate_panels(requirement: str, panels_in: list[dict], schema_text: str,
                          subs: dict[str, str] | None = None):
    """Validate (and fixer-repair) every panel's SQL against the live DB. Panels
    are independent, so this runs concurrently with a small cap — each panel can
    fire up to 2 fixer LLM calls, and the workhorse model rate-limits, so the
    fan-out is bounded rather than unleashed."""
    panels = panels_in[:14]

    async def _one(p: dict):
        sql, preview, err = await validate_sql(requirement, p.get("title", ""), p.get("sql", ""),
                                               schema_text, subs, viz=p.get("viz"))
        if preview is not None:
            p["sql"] = sql
            p["rows_hint"] = preview.get("row_count")  # drives layout width decisions
            if p.get("viz") in _SINGLE_VALUE_VIZ and preview.get("rows"):
                v = preview["rows"][0][-1]  # real value → gauge max + designer thresholds
                if isinstance(v, (int, float)):
                    p["_value_hint"] = v
        return preview, err

    results = await gather_bounded(4, *(_one(p) for p in panels))
    validated, previews, skipped = [], [], []
    for p, r in zip(panels, results):
        if isinstance(r, Exception):
            skipped.append({"title": p.get("title"), "error": str(r)[:200]})
            continue
        preview, err = r
        if preview is not None:
            validated.append(p)
            previews.append(preview)
        else:
            skipped.append({"title": p.get("title"), "error": (err or "")[:200]})
    return validated, previews, skipped


async def run_explorer(requirement: str, schema_text: str, mode: str,
                       current_spec: dict | None, job: dict | None = None,
                       max_q: int = MAX_EXPLORE_QUERIES) -> tuple[dict, int]:
    """ReAct loop: the explorer investigates the data with read-only SQL
    before reporting understanding + findings (+ draft panels)."""
    sys = EXPLORER_RULES.replace("{max_q}", str(max_q)) + "\n\n" + schema_text
    if mode == "analyze":
        sys += "\n\nMODE: analyze — no dashboard will be built; omit draft_panels, optionally provide answer_table_sql."
    else:
        sys += "\n\nMODE: dashboard — finish with draft_panels for the dashboard builder."
    user = f"REQUIREMENT:\n{requirement}"
    if current_spec:
        user += f"\n\nCURRENT/BASE DASHBOARD (to update, or to use as reference for a new one — see requirement):\n{json.dumps(current_spec, ensure_ascii=False)[:4000]}"
    msgs = [{"role": "system", "content": sys}, {"role": "user", "content": user}]

    queries_used = 0
    for _ in range(max_q + 4):
        out = await llm_json(msgs, task="explorer")
        if not out:
            break
        if out.get("action") == "query" and queries_used < max_q:
            queries_used += 1
            purpose = (out.get("purpose") or "investigating").strip()
            if job is not None:
                job["stage"] = f"exploring your data — query {queries_used}: {purpose[:70]}"
            sql = (out.get("sql") or "").strip().rstrip(";")
            jlog(job, f"🔍 The explorer agent is checking ({queries_used}): {purpose[:120]}")
            jlog(job, f"   SQL: {sql[:240]}")
            try:
                payload = compact_result(await dp_query(sql, max_rows=30))
                jlog(job, f"   → {payload.get('row_count')} row(s)")
            except Exception as e:
                payload = {"error": str(e)[:300]}
                jlog(job, f"   → error: {str(e)[:140]}")
            note = ""
            if queries_used >= max_q:
                note = "\n(Query budget exhausted — you MUST respond with your finish JSON now.)"
            msgs += [
                {"role": "assistant", "content": json.dumps(out, ensure_ascii=False)},
                {"role": "user", "content": "QUERY RESULT:\n" + json.dumps(payload, default=str, ensure_ascii=False) + note},
            ]
            continue
        if out.get("action") == "finish" or out.get("understanding") or out.get("findings"):
            jlog(job, f"💡 The explorer agent finished: {len(out.get('findings') or [])} finding(s), "
                      f"{len(out.get('draft_panels') or [])} draft panel(s)")
            for f in (out.get("findings") or [])[:6]:
                jlog(job, f"   • {str(f)[:160]}")
            return out, queries_used
        msgs += [
            {"role": "assistant", "content": json.dumps(out, ensure_ascii=False)},
            {"role": "user", "content": "Respond with the finish JSON contract now."},
        ]
    return {"understanding": "", "findings": [], "draft_panels": []}, queries_used


async def run_builder(requirement: str, schema_text: str, exploration: dict,
                      current_spec: dict | None, feedback: str,
                      prev_panels: list[dict] | None, lang: str = "",
                      scope: str = "standard") -> dict | None:
    rules = BUILDER_RULES + (SHOWCASE_BUILDER_NOTE if scope == "showcase" else "")
    user = (
        (lang + "\nApply this language to the dashboard title, panel titles, descriptions and insights_md.\n\n" if lang else "")
        + f"REQUIREMENT:\n{requirement}\n\n"
        f"EXPLORER'S UNDERSTANDING:\n{exploration.get('understanding', '')}\n\n"
        f"EXPLORER'S FINDINGS (verified against real data):\n"
        f"{json.dumps(exploration.get('findings') or [], ensure_ascii=False)}"
    )
    if exploration.get("draft_panels"):
        user += f"\n\nEXPLORER'S DRAFT PANELS (SQL mostly tested):\n{json.dumps(exploration['draft_panels'], ensure_ascii=False)}"
    if current_spec:
        user += f"\n\nCURRENT/BASE DASHBOARD (to update, or to use as reference for a new one — see requirement):\n{json.dumps(current_spec, ensure_ascii=False)[:4000]}"
    if feedback and prev_panels is not None:
        user += (
            f"\n\nYOUR PREVIOUS PANELS:\n{json.dumps(prev_panels, ensure_ascii=False)}"
            f"\n\nREVIEWER FEEDBACK (you MUST address this):\n{feedback}"
        )
    return await llm_json(
        [{"role": "system", "content": rules + "\n\n" + schema_text},
         {"role": "user", "content": user}],
        task="builder",
    )




def _qa_reports_payload(reports: list[dict], total_budget: int = 16000) -> str:
    """Serialize the rendered panels for the verifier so EVERY panel survives.
    The old `json.dumps(reports)[:14000]` silently truncated the tail — with many
    panels (or long heatmap SQL) the last ones were cut off entirely and QA then
    'approved' panels it never saw. Instead, give each panel an equal share of
    the budget and trim only its SQL within that share; the rendered summary
    (already capped: ≤12 fields, tiny samples) is kept intact so the verifier
    always sees the shape/flags/values of every panel."""
    n = max(1, len(reports))
    # reserve room for the rendered summary (~600 chars/panel) before SQL.
    sql_budget = max(160, (total_budget // n) - 600)
    digests = []
    for rep in reports:
        sql = rep.get("sql") or ""
        digests.append({
            "title": rep.get("title"),
            "viz": rep.get("viz"),
            "sql": sql if len(sql) <= sql_budget else sql[:sql_budget] + " …[sql truncated]",
            "rendered": rep.get("rendered") or {},
        })
    return json.dumps(digests, default=str, ensure_ascii=False)


async def run_qa(requirement: str, exploration: dict, reports: list[dict],
                 skipped: list[dict], insights_md: str, schema_text: str = "",
                 filters: list[dict] | None = None, scope: str = "standard") -> dict:
    filters_note = (
        "DASHBOARD FILTER VARIABLES (CONFIRMED: each is a real dropdown on the dashboard — "
        "multi-select with an automatic 'All' option, options queried live from the data; "
        "do NOT ask whether these variables exist): "
        + json.dumps([{"name": "$" + f["name"], "label": f["label"]} for f in filters],
                     ensure_ascii=False)
        if filters else
        "DASHBOARD FILTER VARIABLES: none declared."
    )
    user = (
        f"REQUIREMENT:\n{requirement}\n\n"
        f"DATA CONTEXT (schema + facts the data owner already confirmed — do not re-ask these):\n{schema_text[:4000]}\n\n"
        f"{filters_note}\n\n"
        f"EXPLORER FINDINGS:\n{json.dumps(exploration.get('findings') or [], ensure_ascii=False)}\n\n"
        f"INSIGHTS BLOCK ON DASHBOARD:\n{insights_md}\n\n"
        f"PANELS WITH GRAFANA-RENDERED OUTPUT (every panel included):\n{_qa_reports_payload(reports)}"
    )
    if skipped:
        user += f"\n\nPANELS DROPPED FOR SQL ERRORS:\n{json.dumps(skipped, ensure_ascii=False)}"
    verdict = await llm_json(
        [{"role": "system", "content": QA_RULES + (SHOWCASE_QA_NOTE if scope == "showcase" else "")},
         {"role": "user", "content": user}],
        task="verifier",
    )
    if not verdict or "approved" not in verdict:
        # Fail-SAFE, not fail-open: a verifier that returned nothing usable has
        # NOT confirmed anything. Returning approved=True here used to let the
        # response claim QA passed when no real check ran. Mark it unverified so
        # the reply is honest about it; the deterministic empty-panel guards still
        # run, so the dashboard itself still ships.
        return {"approved": False, "score": None,
                "issues": ["Automated QA could not complete its review this round."],
                "suggestions": []}
    return verdict


async def run_designer(requirement: str, title: str, insights_md: str,
                       panels: list[dict], reports: list[dict], lang: str = "",
                       job: dict | None = None, current_design: dict | None = None,
                       instruction: str = "") -> dict:
    """ART DIRECTOR pass (strongest model, one call per new dashboard):
    hero header HTML, themed sections, per-panel styling. Returns a design
    dict consumed by build_dashboard — empty dict when the model fails, so
    the deterministic baseline styling still ships."""
    rmap = {r.get("title"): (r.get("rendered") or {}) for r in reports}
    pview = []
    for p in panels:
        rend = rmap.get(p.get("title")) or {}
        pv = {"title": p.get("title"), "viz": p.get("viz"), "unit": p.get("unit"),
              "description": p.get("description"), "rows": rend.get("rows")}
        if p.get("viz") in _SINGLE_VALUE_VIZ:
            pv["value"] = rend.get("stat_value", p.get("_value_hint"))
        pview.append(pv)
    user = (
        (lang + "\n\n" if lang else "")
        + f"DASHBOARD TITLE: {title}\n\nREQUIREMENT:\n{requirement}\n\n"
        f"KEY INSIGHTS (verified):\n{insights_md}\n\n"
        f"PANELS (with what they actually render):\n{json.dumps(pview, default=str, ensure_ascii=False)}"
    )
    if current_design is not None:
        user += (
            "\n\nCURRENT DESIGN (this dashboard is already designed — REVISE it, applying ONLY the "
            "change request below; keep wording, structure and everything not mentioned exactly as it is):\n"
            + json.dumps(current_design, ensure_ascii=False)[:6000]
            + f"\n\nDESIGN CHANGE REQUEST:\n{instruction}"
        )
    out = await llm_json(
        [{"role": "system", "content": designer_rules()}, {"role": "user", "content": user}],
        task="designer",
    )
    if not isinstance(out, dict):
        jlog(job, "🎨 The designer agent returned nothing usable — shipping baseline styling")
        return {}
    # Attach whitelisted panel styles (validation happens again in _apply_style).
    styles = out.get("panel_styles") or {}
    if isinstance(styles, dict):
        styled = 0
        for p in panels:
            st = styles.get(str(p.get("title")))
            if isinstance(st, dict) and st:
                p["style"] = st
                styled += 1
        jlog(job, f"🎨 The designer agent styled {styled}/{len(panels)} panel(s), "
                  f"{len(out.get('sections') or [])} section(s), "
                  f"{len(out.get('insight_cards') or [])} insight card(s), "
                  f"header={'yes' if (out.get('header') or out.get('header_html')) else 'no'}")
    return {"header": out.get("header") if isinstance(out.get("header"), dict) else None,
            "header_html": str(out.get("header_html") or ""),   # legacy designs, revise mode
            "header_h": out.get("header_h"),
            "insight_cards": out.get("insight_cards") or [],
            "sections": out.get("sections") or []}


_REPLY_TAG_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9-]*(\s[^<>]*)?>")


def scrub_reply(text: str) -> str:
    """Chat replies are markdown; models occasionally hallucinate raw HTML
    (e.g. <div><button> 'suggestion buttons') which the UI shows as literal
    broken markup — strip tags, keep the inner text."""
    return _REPLY_TAG_RE.sub("", text or "").strip()


# Words a user is likely to use for each Grafana viz kind (EN + VI), stored
# pre-folded to diacritic-insensitive ASCII so a deterministic check can tell
# whether a reply is talking about a chart kind that isn't on the dashboard.
_VIZ_USER_TERMS: dict[str, list[str]] = {
    "heatmap":    ["heatmap", "heat map", "ban do nhiet", "bieu do nhiet"],
    "piechart":   ["pie chart", "piechart", "bieu do tron"],
    "barchart":   ["bar chart", "barchart", "bieu do cot", "bieu do thanh"],
    "timeseries": ["time series", "timeseries", "line chart", "bieu do duong"],
    "gauge":      ["gauge chart", "dong ho do"],
    "bargauge":   ["bar gauge", "bargauge"],
}


def _mentions(text_folded: str, term_folded: str) -> bool:
    """Word-boundary-ish match on already-folded text so 'table' does not fire
    inside 'notable' and 'bar' does not fire inside 'barely'."""
    return re.search(r"(?<![a-z0-9])" + re.escape(term_folded) + r"(?![a-z0-9])", text_folded) is not None


def detect_absent_claims(reply: str, shipped_viz: set[str], absent_titles: list[str],
                         requested_text: str = "", dropped_viz: set[str] | None = None) -> list[str]:
    """Deterministic claim-grounding backstop. Returns the human labels of chart
    kinds / panels the reply talks about that are NOT on the published dashboard,
    so the caller can correct the message before it reaches the user.

    This is the safeguard against the responder confirming a viz that was dropped
    or never built (e.g. saying "the heatmap now works" when no heatmap shipped).
    A viz kind is flagged only when (a) no shipped panel uses it AND (b) it was
    dropped/skipped this turn or the user explicitly asked for it — so legitimate
    viz vocabulary in normal prose doesn't trip it."""
    rfold = _fold_ascii(reply)
    reqfold = _fold_ascii(requested_text)
    dropped_viz = dropped_viz or set()
    hits: list[str] = []
    for viz, terms in _VIZ_USER_TERMS.items():
        if viz in shipped_viz:
            continue
        relevant = viz in dropped_viz or any(_mentions(reqfold, t) for t in terms)
        if not relevant:
            continue
        for t in terms:
            if _mentions(rfold, t):
                hits.append(t)
                break
    for title in absent_titles:
        tf = _fold_ascii(str(title))
        if len(tf) >= 6 and tf in rfold:
            hits.append(str(title))
    return list(dict.fromkeys(hits))


async def respond(history: list[dict], brief: str, lang: str = "") -> str:
    """RESPONDER: every user-facing reply is written naturally with context."""
    out = await llm_chat(
        [{"role": "system", "content": RESPONDER_RULES + ("\n\n" + lang if lang else "")}]
        + history
        + [{"role": "user", "content": brief}],
        task="responder",
    )
    return scrub_reply(out)


# ------------------------------------------------------------- curator flow

_PG_CAST = {"numeric": "numeric", "boolean": "boolean", "timestamp": "timestamp", "text": "text"}


async def _curator_chat(req, sess: dict, job: dict) -> dict:
    """Dedicated knowledge-management conversation for ONE data source:
    review/correct the knowledge document, store facts, or physically
    restructure tables (JSON values -> real columns)."""
    sid = sess["id"]
    lang = lang_directive(sess.get("language", "auto"))
    history = await load_history(sid)
    await save_turn(sid, "user", req.message)
    job["stage"] = "curator reviewing the data source"

    ds_row = (await dp_query(
        f"SELECT id, name, coalesce(knowledge,'') FROM _datasources WHERE id = '{safe_id(sess['datasource_id'])}'",
        max_rows=1))["rows"]
    if not ds_row:
        reply = "This knowledge conversation's data source no longer exists."
        await save_turn(sid, "assistant", reply)
        return {"reply": reply}
    dsid, ds_name, knowledge = ds_row[0]

    schema, allowed, _labels, schema_text = await schema_context(sess["project_id"], [dsid])

    curator_sys = (CURATOR_RULES + (_CURATOR_CONFLUENCE_NOTE if conf_enabled() else "")
                   + "\n\n" + lang + "\n\n" + schema_text
                   + f"\n\nCURRENT KNOWLEDGE DOCUMENT for data source \"{ds_name}\":\n{knowledge[:6000] or '(empty)'}")
    jlog(job, "📚 The curator agent is analyzing the request")
    out = await llm_json(
        [{"role": "system", "content": curator_sys}]
        + history
        + [{"role": "user", "content": req.message}],
        task="curator",
    ) or {"action": "chat"}
    action = out.get("action") or "chat"
    vi = sess.get("language") == "vi"
    # Always guide the user to the next step (build a dashboard), with the
    # overall-analysis option included — consistent on EVERY curator turn, not
    # just right after import.
    dash_sugg = with_overall_suggestion(
        [str(s)[:300] for s in (out.get("suggested_dashboards") or [])[:3]], ds_name, vi)[:3]
    jlog(job, f"📚 The curator agent chose: {action}"
              + (f" (+{len(dash_sugg)} dashboard suggestion(s))" if dash_sugg else ""))

    noted = []
    for n in (out.get("notes") or [])[:6]:
        try:
            if await add_dictionary_note(schema, str(n.get("table") or ""),
                                         str(n.get("column") or "").strip(),
                                         str(n.get("note") or "").strip()):
                noted.append(n)
        except Exception:
            pass

    # ---- pull a Confluence document into the knowledge (if the user asked) ----
    conf_imported = False
    conf_q = str(out.get("confluence_query") or "").strip()
    # Deterministic guard: if the user clearly references Confluence but the model
    # didn't emit confluence_query, derive it from the message so the fetch still
    # fires (the model sometimes answers "chat" and wrongly refuses instead).
    if not conf_q and conf_enabled() and re.search(r"(?i)confluence|/wiki/|/pages/\d+", req.message):
        _mid = re.search(r"/pages/(\d+)", req.message) or re.search(r"\b(\d{4,})\b", req.message)
        _mtitle = re.search(r"[`\"'“”]([^`\"'“”]{3,80})[`\"'“”]", req.message)
        conf_q = (f"/pages/{_mid.group(1)}" if _mid
                  else _mtitle.group(1) if _mtitle else req.message.strip())
        jlog(job, "📄 confluence reference detected — fetching the page for the knowledge")
    if conf_q and conf_enabled():
        job["stage"] = "reading the Confluence document"
        jlog(job, f"📄 The curator agent is reading Confluence: {conf_q[:120]}")
        cdoc = await conf_doc_context(conf_q, job)
        if not cdoc:
            reply = await respond(history, (
                f'The user asked you to read a Confluence page into this knowledge ("{req.message}") '
                "but no matching page was found. Ask them for the exact page title, its link, or page id "
                "(do NOT say you lack Confluence access — you have it)."), lang)
            await save_turn(sid, "assistant", reply)
            return {"reply": reply, "datasource_id": dsid}
        jlog(job, "📄 integrating the Confluence document into the knowledge")
        # FOCUSED merge call (not the full curator action-router, which is too
        # ambiguous here and would answer conversationally): it returns ONLY the
        # merged knowledge document, so the result reliably saves.
        merged = await llm_json([
            {"role": "system", "content":
             "You are a knowledge-base editor for a data-analysis team. MERGE the SOURCE DOCUMENT's facts "
             "into the data source's KNOWLEDGE DOCUMENT below. Keep everything already true in the knowledge; "
             "integrate the document's field/column meanings, codes, business rules, metric definitions and "
             "exclusions where they belong; attribute document-derived facts (e.g. '(per Confluence)'). "
             "Respond with ONE JSON object only, no fences: "
             '{"knowledge_md": "<the FULL revised markdown knowledge document>", '
             '"notes": [{"table": "<physical table or empty>", "column": "<column or empty>", "note": "concise fact"}]}. '
             "Write knowledge_md in the SAME language as the existing document.\n\n" + lang + "\n\n" + schema_text
             + f"\n\nKNOWLEDGE DOCUMENT (current) for \"{ds_name}\":\n{knowledge[:8000] or '(empty)'}\n\n" + cdoc},
            {"role": "user", "content":
             f"Merge the source document into the knowledge for this data source. User request: {req.message}"},
        ], task="curator", max_tokens=8000) or {}   # full revised doc needs headroom or JSON truncates
        if (merged.get("knowledge_md") or "").strip():
            out = {"action": "update_knowledge", "knowledge_md": merged["knowledge_md"],
                   "notes": merged.get("notes") or [], "suggested_dashboards": dash_sugg}
            action = "update_knowledge"
            conf_imported = True
            for n in (out.get("notes") or [])[:8]:
                try:
                    if await add_dictionary_note(schema, str(n.get("table") or ""),
                                                 str(n.get("column") or "").strip(),
                                                 str(n.get("note") or "").strip()):
                        noted.append(n)
                except Exception:
                    pass
        else:
            jlog(job, "📄 could not auto-merge the document")
            reply = await respond(history, (
                f'You successfully READ the Confluence page (you DO have access) but could not auto-merge '
                f'it this time. Summarize in 2-3 sentences what the document "{cdoc[:200]}" covers, and ask '
                "the user which specific fields/rules they want added to the knowledge."), lang)
            await save_turn(sid, "assistant", reply)
            return {"reply": reply, "datasource_id": dsid}

    if action == "update_knowledge" and (out.get("knowledge_md") or "").strip():
        doc = str(out["knowledge_md"])[:60000]
        await dp_exec("UPDATE _datasources SET knowledge = %s WHERE id = %s", [doc, dsid])
        jlog(job, f"📝 knowledge document updated ({len(doc)} chars), {len(noted)} dictionary note(s)")
        reply = await respond(history, (
            f'The user said: "{req.message}". You updated the knowledge document for data source '
            f'"{ds_name}" accordingly (it is shown to them below your message) and recorded '
            f"{len(noted)} fact(s) in the data dictionary. Confirm briefly what changed."
            + (" You did this by READING the Confluence document the user pointed to and folding its facts "
               "into the knowledge — make clear you successfully read it from Confluence (you did NOT lack "
               "access). " if conf_imported else "")
            + (" All open questions are now resolved — CONFIRM your overall understanding of the data "
               "source in 2-3 concrete sentences, then point them to the dashboard buttons shown below "
               "your message as the next step." if dash_sugg else "")
        ), lang)
        await save_turn(sid, "assistant", reply, {"knowledge_md": doc, "dash_suggestions": dash_sugg})
        return {"reply": reply, "knowledge_md": doc, "datasource_id": dsid,
                "dash_suggestions": dash_sugg}

    if action == "restructure" and isinstance(out.get("restructure"), dict):
        spec = out["restructure"]
        table = str(spec.get("table") or "")
        src = slugify(str(spec.get("source_column") or ""))
        extractions = [e for e in (spec.get("extractions") or []) if isinstance(e, dict)][:6]
        if table not in allowed or not src or not extractions:
            reply = await respond(history, (
                f'The user asked to restructure data ("{req.message}") but the plan was incomplete '
                f"(unknown table or no extractions). Ask them to specify the sheet, the JSON column, "
                f"and which values to extract."), lang)
            await save_turn(sid, "assistant", reply)
            return {"reply": reply}
        added, errors = [], []
        for e in extractions:
            new_col = slugify(str(e.get("column") or ""))
            cast = _PG_CAST.get(str(e.get("type") or "text"), "text")
            path = str(e.get("path") or "")
            if not new_col or not path:
                continue
            try:
                expr = jsonb_extract_sql(src, path)
                job["stage"] = f"extracting {path} → {new_col}"
                jlog(job, f"🛠 ALTER {table}: {new_col} {cast} ← {src}.{path}")
                await dp_exec(f'ALTER TABLE "{table}" ADD COLUMN IF NOT EXISTS "{new_col}" {cast}')
                cast_expr = expr if cast == "text" else (
                    f"({expr} = 'true')" if cast == "boolean" else f"NULLIF({expr}, '')::{cast}")
                await dp_exec(
                    f'UPDATE "{table}" SET "{new_col}" = {cast_expr} '
                    f'WHERE "{src}" IS NOT NULL AND left("{src}"::text, 1) IN (\'{{\', \'[\')')
                n = await dp_query(f'SELECT count("{new_col}") FROM "{table}"', max_rows=1)
                added.append({"column": new_col, "type": cast, "path": path,
                              "filled": n["rows"][0][0]})
                jlog(job, f"✅ {new_col}: {n['rows'][0][0]:,} values filled")
            except Exception as ex:
                errors.append(f"{new_col}: {str(ex)[:160]}")
                jlog(job, f"❌ {new_col}: {str(ex)[:120]}")
        if added:
            try:
                job["stage"] = "re-profiling the table"
                types = await table_pg_types(table)
                total = (await dp_query(f"SELECT row_count FROM _ds_tables WHERE physical_table = '{table}'",
                                        max_rows=1))["rows"]
                await profile_table(table, types, "", sess.get("language", "auto"),
                                    total[0][0] if total else None)
                await regen_knowledge(dsid)
            except Exception:
                pass
        kn = (await dp_query(f"SELECT coalesce(knowledge,'') FROM _datasources WHERE id = '{dsid}'",
                             max_rows=1))["rows"]
        reply = await respond(history, (
            f'The user asked: "{req.message}". You restructured table (sheet) data: '
            f"added columns {json.dumps(added, ensure_ascii=False)}"
            + (f"; failed: {'; '.join(errors)}" if errors else "")
            + ". Tell them what is now directly queryable (with the filled-value counts) and that "
              "all future analyses/dashboards can use these real columns."), lang)
        await save_turn(sid, "assistant", reply, {"restructured": added, "dash_suggestions": dash_sugg})
        return {"reply": reply, "restructured": added,
                "knowledge_md": kn[0][0] if kn else "", "datasource_id": dsid,
                "dash_suggestions": dash_sugg}

    # AUTO-REWRITE the Knowledge Document whenever the user contributes durable
    # facts/instructions in a plain message. Previously these only landed as terse
    # data-dictionary notes and the human-readable Knowledge Document was left
    # unchanged ("it only saves the answer"); now the agent folds them into the
    # document and saves the rewritten version so future analyses pick them up.
    if noted and action not in ("update_knowledge", "restructure"):
        job["stage"] = "rewriting the knowledge document"
        jlog(job, "📝 The curator agent is folding your input into the knowledge document")
        rewrite = await llm_json([
            {"role": "system", "content":
             "You are a knowledge-base editor for a data-analysis team. Fold the USER'S new "
             "facts/instructions into the data source's KNOWLEDGE DOCUMENT below. Keep everything "
             "already true, integrate the new field meanings, codes, business rules, metric definitions "
             "and exclusions where they belong, remove nothing correct, and never duplicate. Respond "
             "with ONE JSON object only, no fences: "
             '{"knowledge_md": "<the FULL revised markdown knowledge document>"}. '
             "Write knowledge_md in the SAME language as the existing document.\n\n" + lang + "\n\n" + schema_text
             + f"\n\nKNOWLEDGE DOCUMENT (current) for \"{ds_name}\":\n{knowledge[:8000] or '(empty)'}"},
            {"role": "user", "content":
             f"New facts the user stated: {req.message}\n\nAlso recorded in the dictionary: "
             + "; ".join(f"{n.get('table')}{'.' + n['column'] if n.get('column') else ''}: {n.get('note')}"
                        for n in noted)}],
            task="curator", max_tokens=8000) or {}   # full revised doc needs headroom or JSON truncates
        if (rewrite.get("knowledge_md") or "").strip():
            doc = str(rewrite["knowledge_md"])[:60000]
            await dp_exec("UPDATE _datasources SET knowledge = %s WHERE id = %s", [doc, dsid])
            jlog(job, f"📝 knowledge document rewritten to fold in {len(noted)} new fact(s) ({len(doc)} chars)")
            reply = await respond(history, (
                f'The user said: "{req.message}". You folded their input into the knowledge document for '
                f'"{ds_name}" (shown below your message) and recorded {len(noted)} fact(s) in the data '
                "dictionary. Confirm briefly and concretely what you added to the knowledge."
                + (" Then point them to the dashboard buttons below as the next step." if dash_sugg else "")), lang)
            await save_turn(sid, "assistant", reply, {"knowledge_md": doc, "dash_suggestions": dash_sugg})
            return {"reply": reply, "knowledge_md": doc, "datasource_id": dsid,
                    "dash_suggestions": dash_sugg}

    # plain curator chat
    brief = (
        f'The user said: "{req.message}". You are managing the knowledge for data source "{ds_name}". '
        + (f"Reply conveying: {out['reply_hint']}. " if out.get("reply_hint") else "")
        + (f"You also recorded {len(noted)} fact(s) in the data dictionary. " if noted else "")
        + ("All open questions are resolved — CONFIRM your overall understanding of the data source in 2-3 "
           "concrete sentences, then point them to the dashboard buttons shown below your message to start "
           "building in a new conversation. " if dash_sugg else "")
        + "If they asked to SEE the knowledge, summarize its key points (the full document is available "
          "via the 📖 button). Invite corrections — their input directly improves future analyses."
    )
    reply = await respond(history, brief, lang)
    await save_turn(sid, "assistant", reply, {"dash_suggestions": dash_sugg})
    return {"reply": reply, "notes_saved": len(noted), "datasource_id": dsid,
            "dash_suggestions": dash_sugg}


# ------------------------------------------------------------------ chat flow

class ChatReq(BaseModel):
    message: str
    dashboard_uid: str = ""
    session_id: str
    mention_ds_ids: list[str] = []   # data sources @-tagged in the composer
    mention_dash_uid: str = ""       # dashboard @-tagged in the composer
    mention_page_id: str = ""        # Confluence report @-tagged in the composer


@app.post("/api/chat")
async def chat(req: ChatReq, user: str = Depends(require_user)):
    await ensure_meta()
    sess = await own_session(req.session_id, user)
    jid = new_job(user)
    run_as_job(jid, lambda job: _chat(req, sess, job))
    return {"job_id": jid}


@app.get("/api/sessions/{sid}/trace")
async def session_trace(sid: str, limit: int = 50, user: str = Depends(require_user)):
    """Per-turn request log for one conversation: the planner's model + raw
    output, the parsed plan, the action(s) run, the live activity feed, the
    final reply, errors and latency. Owner-checked. The whole point is to be
    able to read and verify exactly how the agent handled any turn."""
    await ensure_meta()
    await own_session(sid, user)            # 404/403s if not the caller's session
    limit = max(1, min(int(limit or 50), 200))
    rows = (await dp_query(
        "SELECT id, created_at, user_msg, planner_model, planner_raw, plan, actions,"
        " reply, error, latency_ms, activity FROM _request_logs"
        f" WHERE session_id = '{safe_id(sid)}' ORDER BY id DESC LIMIT {limit}", max_rows=limit))["rows"]
    cols = ["id", "created_at", "user_msg", "planner_model", "planner_raw", "plan",
            "actions", "reply", "error", "latency_ms", "activity"]
    return {"session_id": sid, "turns": [dict(zip(cols, r)) for r in rows]}


async def _chat(req: ChatReq, sess: dict, job: dict):
    try:
        await ensure_editor_account()
    except Exception:
        pass

    # Knowledge-curation conversations have their own dedicated agent.
    if sess.get("kind") == "curator":
        return await _curator_chat(req, sess, job)

    t0 = time.time()
    job["stage"] = "loading context & data profiles"
    sid = sess["id"]
    lang = lang_directive(sess.get("language", "auto"))
    history = await load_history(sid)
    await save_turn(sid, "user", req.message)

    # Context is scoped to this session's project + selected data sources.
    # A session that never picked sources gets ALL of the project's — users
    # expect "upload then chat" to just work, not a selection prompt.
    if not sess["datasource_ids"]:
        every = sorted(await _project_ds_ids(sess["project_id"]))
        if every:
            sess["datasource_ids"] = every
            try:
                await dp_exec("UPDATE _sessions SET datasource_ids = %s::jsonb, updated_at = now() WHERE id = %s",
                              [json.dumps(every), sid])
                jlog(job, f"🗂 auto-selected all {len(every)} data source(s) for this conversation")
            except Exception:
                pass

    # @-mentioned data sources are explicit targets: make sure they are in this
    # conversation's scope even if the user never selected them here.
    mention_ds: list[str] = []
    if req.mention_ds_ids:
        valid = await _project_ds_ids(sess["project_id"])
        mention_ds = [d for d in dict.fromkeys(req.mention_ds_ids) if d in valid][:8]
        missing = [d for d in mention_ds if d not in (sess["datasource_ids"] or [])]
        if missing:
            sess["datasource_ids"] = sorted(set(sess["datasource_ids"] or []) | set(missing))
            try:
                await dp_exec("UPDATE _sessions SET datasource_ids = %s::jsonb, updated_at = now() WHERE id = %s",
                              [json.dumps(sess["datasource_ids"]), sid])
                jlog(job, f"🗂 added {len(missing)} @-mentioned data source(s) to this conversation")
            except Exception:
                pass
    schema, allowed, labels, schema_text = await schema_context(
        sess["project_id"], sess["datasource_ids"], profile_missing=True)
    if not schema["tables"]:
        if sess.get("language") == "vi":
            reply = (
                "Dự án này chưa có dữ liệu — hãy thêm nguồn dữ liệu trước: kéo & thả tệp Excel/CSV "
                "vào bất kỳ đâu, hoặc dùng tab Nguồn dữ liệu. Tôi sẽ phân tích và chúng ta có thể "
                "dựng bảng điều khiển ngay."
            )
        else:
            reply = (
                "This project has no data yet — add a data source first: drag & drop an Excel/CSV file "
                "anywhere, or use the Data sources tab. I'll analyze it and we can build "
                "dashboards right away."
            )
        await save_turn(sid, "assistant", reply)
        await log_request(session_id=sid, project_id=sess["project_id"], username=job.get("user", ""),
                          user_msg=req.message, reply=reply, actions=[{"action": "no_data"}],
                          latency_ms=int((time.time() - t0) * 1000), activity=job.get("log") or [])
        return {"reply": reply}

    # Curated knowledge (corrected by the data owner) outranks inference.
    try:
        ds_ids = sorted({a["ds_id"] for a in allowed.values()})
        if ds_ids:
            id_list = ", ".join(f"'{safe_id(d)}'" for d in ds_ids)
            kn_rows = (await dp_query(
                f"SELECT name, knowledge FROM _datasources WHERE id IN ({id_list})"
                f" AND coalesce(knowledge,'') <> ''", max_rows=10))["rows"]
            if kn_rows:
                schema_text += "\n\nDATA OWNER KNOWLEDGE (curated and authoritative — trust it over guesses):"
                for kname, kdoc in kn_rows:
                    schema_text += f"\n--- {kname} ---\n{kdoc[:2500]}"
    except Exception:
        pass

    # Dashboards that already exist in THIS project: the planner can target
    # them for updates or use one as the base for a new dashboard.
    dash_rows = (await dp_query(
        f"SELECT uid, title FROM _dashboards WHERE project_id = '{sess['project_id']}'"
        f" ORDER BY updated_at DESC LIMIT 12", max_rows=12))["rows"]

    async def project_dash_spec(uid: str):
        u = re.sub(r"[^a-zA-Z0-9_-]", "", uid or "")
        if not u:
            return None, ""
        r = await dp_query(
            f"SELECT spec FROM _dashboards WHERE uid = '{u}' AND project_id = '{sess['project_id']}'")
        return (r["rows"][0][0], u) if r["rows"] else (None, "")

    # An @-mentioned dashboard outranks the implicit UI editing context.
    current_spec, current_uid = await project_dash_spec(req.mention_dash_uid or req.dashboard_uid)
    dash_mentioned = bool(req.mention_dash_uid) and current_spec is not None

    # An @-mentioned Confluence report identifies the edit target up front (no
    # "which report?" clarification) and supplies read-context for questions about it.
    mention_doc = None
    mention_doc_text = ""
    if req.mention_page_id and conf_enabled():
        try:
            _pdocs = await list_project_documents(sess["project_id"])
            _pidn = re.sub(r"\D", "", req.mention_page_id)
            mention_doc = next(
                (d for d in _pdocs if re.sub(r"\D", "", str(d["page_id"])) == _pidn), None)
            if mention_doc:
                _rt = await conf_page_text(mention_doc["page_id"])
                if _rt and _rt.get("text"):
                    mention_doc_text = (f"MENTIONED CONFLUENCE REPORT — \"{_rt['title']}\" "
                                        f"({_rt.get('url', '')}):\n{_rt['text'][:4000]}")
        except Exception:
            mention_doc = None

    # ---- PLANNER: route the turn using conversation memory -----------------
    job["stage"] = "understanding your request"
    context_note = ""
    if dash_rows:
        context_note += "\n\nEXISTING DASHBOARDS IN THIS PROJECT: " + json.dumps(
            [{"uid": u, "title": t} for u, t in dash_rows], ensure_ascii=False)
    if current_spec:
        context_note += f"\n\nCURRENT DASHBOARD IN CONTEXT (uid={current_uid}): {json.dumps(current_spec, ensure_ascii=False)[:4000]}"
        if dash_mentioned:
            context_note += ("\nThe user explicitly @-mentioned this dashboard in their message — requests to "
                             "change, extend or build on a dashboard refer to THIS one "
                             f"(use action update_dashboard with dashboard_uid={current_uid}, or this uid as the base).")
    if mention_ds:
        try:
            id_list = ", ".join(f"'{safe_id(d)}'" for d in mention_ds)
            nmap = {r[0]: r[1] for r in (await dp_query(
                f"SELECT id, name FROM _datasources WHERE id IN ({id_list})", max_rows=10))["rows"]}
            per: dict[str, list[str]] = {}
            for t, a in allowed.items():
                if a["ds_id"] in mention_ds:
                    per.setdefault(a["ds_id"], []).append(t)
            parts = [f"{nmap.get(d, d)} (tables: {', '.join(sorted(per.get(d, []))) or 'none loaded'})"
                     for d in mention_ds]
            context_note += ("\n\nUSER @-MENTIONED DATA SOURCES (explicitly tagged in the message — they are the "
                             "intended data for this request; base queries on their tables): " + "; ".join(parts))
        except Exception:
            pass
    if mention_doc:
        context_note += (
            f"\n\nUSER @-MENTIONED A CONFLUENCE REPORT: \"{mention_doc['title']}\" "
            f"(page_id={mention_doc['page_id']}). Requests to update / change / edit / add to / "
            "rewrite a report refer to THIS one — use action update_document; it is already "
            "identified, do NOT ask which report. For questions ABOUT the report, its current "
            "text is in the Confluence context below.")
        if mention_doc_text:
            schema_text += "\n\n" + mention_doc_text
    # TWO-TIER PLANNER. The fast workhorse triages first; it handles only the
    # easy, single, confident turns and escalates everything non-trivial /
    # multi-intent / uncertain to the premium planner — it must never guess.
    _planner_base = (PLANNER_RULES + (_PLANNER_CONFLUENCE_NOTE if conf_enabled() else "")
                     + "\n\n" + lang + "\n\n" + schema_text + context_note)
    _planner_msgs = history + [{"role": "user", "content": req.message}]
    jlog(job, "🧭 The planner agent (fast) is triaging the request")
    ptrace: dict = {}
    plan = await llm_json(
        [{"role": "system", "content": _planner_base + _PLANNER_TRIAGE_NOTE}] + _planner_msgs,
        task="planner", trace=ptrace,
    )
    planner_label = ptrace.get("model", "")
    if should_escalate_plan(plan):
        jlog(job, "🧭 The planner agent is escalating to the deep planner — non-trivial or uncertain")
        dtrace: dict = {}
        plan = await llm_json(
            [{"role": "system", "content": _planner_base + _PLANNER_DEEP_NOTE}] + _planner_msgs,
            task="planner_deep", trace=dtrace,
        )
        # log both passes so the trace shows what the fast model produced and why
        # it was escalated, then what the deep model decided.
        planner_label = f"{planner_label} → {dtrace.get('model', '')}"
        ptrace = {"model": planner_label,
                  "raw": f"[fast {ptrace.get('model','')}]\n{ptrace.get('raw','')}"
                         f"\n\n[deep {dtrace.get('model','')}]\n{dtrace.get('raw','')}"}
    # The planner returns an ORDERED list of actions to run this turn (usually
    # one). A turn NEVER dead-ends: when neither pass can produce an actionable
    # plan, degrade to a clarifying chat reply instead of "rephrase it".
    plans = plan_actions(plan)
    if not plans:
        jlog(job, "🧭 The planner agent couldn't confidently route this — asking you to clarify")
        plans = [{"action": "clarify", "questions": [], "reply_hint": (
            "You could not confidently interpret the request. Briefly tell them what you can do with "
            "their data — build or update dashboards, analyze it, answer questions, and write or update "
            "Confluence reports — and ask them to rephrase or say which of those they'd like.")}]
    jlog(job, "🧭 The planner agent's plan: " + ", ".join(str(p.get("action")) for p in plans)
              + (f" — {str(plans[0].get('requirement'))[:140]}" if plans[0].get("requirement") else ""))

    # ---- Confluence document context (shared by every action this turn) ------
    # Read once per turn, then visible to every downstream agent via schema_text
    # (explorer, builder, QA) and to the responder via the briefs below.
    doc_ctx = ""
    conf_q = str((plan or {}).get("confluence_query") or "").strip()
    if conf_q and conf_enabled():
        job["stage"] = "reading Confluence documents"
        jlog(job, f"📄 Confluence lookup: {conf_q[:120]}")
        doc_ctx = await conf_doc_context(conf_q, job)
        if doc_ctx:
            schema_text += "\n\n" + doc_ctx
    # An @-mentioned report is authoritative read-context for chat/answer replies.
    if mention_doc_text:
        doc_ctx = (doc_ctx + "\n\n" + mention_doc_text).strip()

    # ---- record user-provided facts about the data (any action) -------------
    noted = []
    for n in ((plan or {}).get("notes") or [])[:5]:
        try:
            if await add_dictionary_note(schema, str(n.get("table") or ""),
                                         str(n.get("column") or "").strip(),
                                         str(n.get("note") or "").strip()):
                noted.append(n)
        except Exception:
            pass
    # Same-turn use: a fact stated NOW (e.g. "timestamps are GMT+7") isn't in the
    # schema_text the explorer/builder already received, so surface it explicitly
    # for any action that runs this turn.
    if noted:
        schema_text += ("\n\nJUST-PROVIDED FACTS (the user stated these THIS turn — apply them now):\n"
                        + "\n".join(f"- {n.get('table')}{('.' + n['column']) if n.get('column') else ''}: {n.get('note')}"
                                    for n in noted))

    # ====================================================================
    # Run ONE planned action and return its result. The orchestrator after
    # this definition runs each planned action in order and composes a single
    # user-facing reply from the briefs + a merged payload/meta.
    # ====================================================================
    async def _run_action(act: dict) -> dict:
        nonlocal current_spec, current_uid
        action = act.get("action")
        requirement = act.get("requirement") or req.message

        if action == "remember":
            if noted:
                detail = "; ".join(
                    f"{n.get('table')}{'.' + n['column'] if n.get('column') else ''} → {n.get('note')}" for n in noted
                )
                brief = (
                    f'The user just told you facts about their data: "{req.message}". '
                    f"You recorded these in the data dictionary for all future analysis: {detail}. "
                    "Acknowledge briefly and naturally (1-2 sentences) and invite the next step — do NOT run any analysis."
                )
            else:
                brief = (
                    f'The user told you something about their data: "{req.message}", but you could not match it '
                    "to a known table or column. Acknowledge it and ask which table/column it refers to."
                )
            reply = await respond(history, brief, lang)
            return {"reply": reply, "action": "remember", "notes_saved": len(noted)}

        # ---- chat / clarify (concierge: accurate product + data context) --------
        if action in ("chat", "chitchat", "clarify"):
            inventory = "; ".join(
                f'{labels.get(t["name"], t["name"])} ({t["row_count"]:,} rows'
                + (f" — {(t.get('dictionary') or {}).get('description', '')[:90]}" if (t.get("dictionary") or {}).get("description") else "")
                + ")"
                for t in schema["tables"][:8])
            brief = f'The user just said: "{req.message}".'
            if action == "clarify" and act.get("questions"):
                brief += " Before analyzing, you need answers to these questions — weave them in naturally: " + " | ".join(act["questions"])
            elif act.get("reply_hint"):
                brief += f" Reply conveying: {act['reply_hint']}"
            brief += (
                f"\n\n{PRODUCT_GUIDE}\n\nDATA CURRENTLY IN THIS CONVERSATION (the ONLY data that exists — "
                f"never invent other datasets): {inventory or '(none)'}\n"
                "If they greet you or ask what you can do, answer warmly and ground every claim in the "
                "actual data above and the product guide."
            )
            if conf_enabled():
                brief += ("\nThis workspace is also connected to the team's Confluence wiki — the user "
                          "can ask you to read a document (by topic, title or URL) and combine it with "
                          "their data for analysis and reports.")
            if doc_ctx:
                brief += "\n\n" + doc_ctx[:6000]
            reply = await respond(history, brief, lang)
            return {"reply": reply, "action": action}

        # ---- simple lookup -------------------------------------------------------
        if action == "answer":
            sql = (act.get("sql") or "").strip().rstrip(";")
            if not sql:
                reply = await respond(history, f'The user asked: "{req.message}" but no query could be formed. Ask them to rephrase, naturally.', lang)
                return {"reply": reply}
            jlog(job, f"🔍 lookup SQL: {sql[:200]}")
            sql, preview, err = await validate_sql(req.message, "answer", sql, schema_text)
            if preview is None:
                jlog(job, f"❌ lookup failed: {err[:140]}")
                reply = await respond(history, (
                    f'The user asked: "{req.message}". You tried to look it up but the query failed '
                    f"(internal error, do NOT quote it raw: {err[:200]}). "
                    "Tell them in plain language you couldn't get that number this time and ask them to rephrase or clarify."
                ), lang)
                return {"reply": reply}
            result = await dp_query(sql, max_rows=50)
            jlog(job, f"✅ {result['row_count']} row(s) returned")
            reply = await respond(history, (
                f'The user asked: "{req.message}". You ran: {sql}\n'
                f"Result columns: {result['columns']}\nResult rows: {json.dumps(result['rows'][:50], default=str)}\n"
                f"Answer their question directly with the concrete numbers."
                + (f"\n\n{doc_ctx[:5000]}" if doc_ctx else "")
            ), lang)
            return {"reply": reply, "sql": sql, "data": result}

        requirement = act.get("requirement") or req.message

        # ---- deep analysis (no dashboard) ---------------------------------------
        if action == "analyze":
            exploration, n_queries = await run_explorer(requirement, schema_text, "analyze", None, job)
            data = None
            table_sql = (exploration.get("answer_table_sql") or "").strip().rstrip(";")
            if table_sql and re.match(r"^(select|with)\b", table_sql, re.IGNORECASE):
                try:
                    data = await dp_query(table_sql, max_rows=50)
                except Exception:
                    data = None
            job["stage"] = "writing up the analysis"
            reply = await respond(history, (
                f'The user asked for analysis: "{req.message}".\n'
                f"You explored the data with {n_queries} queries.\n"
                f"Understanding: {exploration.get('understanding', '')}\n"
                f"Findings (real numbers): {json.dumps(exploration.get('findings') or [], ensure_ascii=False)}\n"
                + (f"A supporting result table is shown to the user with columns {data['columns']}.\n" if data else "")
                + (f"\n{doc_ctx[:5000]}\nWeave the document context into the analysis where it explains "
                   "or contrasts with the numbers, citing the document by title.\n" if doc_ctx else "")
                + "Present the analysis: lead with the most interesting finding, then the rest as bullets."
            ), lang)
            out = {"reply": reply, "exploration_queries": n_queries}
            if data:
                out["data"] = data
                out["sql"] = table_sql
            return out

        # ---- Confluence: knowledge import / report create / report update -------
        if action in ("confluence_knowledge", "create_document", "update_document"):
            if not conf_enabled():
                reply = await respond(history,
                    f'The user asked: "{req.message}" — a Confluence operation, but Confluence is not '
                    "connected for this deployment. Tell them briefly that Confluence isn't configured.", lang)
                return {"reply": reply, "action": action}
            prow = (await dp_query(
                f"SELECT name, owner FROM _projects WHERE id = '{safe_id(sess['project_id'])}'",
                max_rows=1))["rows"]
            proj_name, proj_owner = (prow[0] if prow else ("", ""))
            doc_requirement = act.get("requirement") or req.message

            # UC1 — read a Confluence page INTO the data source's knowledge
            if action == "confluence_knowledge":
                if not doc_ctx:
                    reply = await respond(history,
                        f'The user wanted to read a Confluence page into the data knowledge ("{req.message}") '
                        "but no matching page was found. Ask them for the page title or URL.", lang)
                    return {"reply": reply, "action": action}
                ds_ids = sorted({a["ds_id"] for a in allowed.values()})
                extract = await llm_json([
                    {"role": "system", "content":
                     "You extract DURABLE factual notes about a dataset's meaning from a source document — "
                     "definitions, codes, business rules, targets, exclusions. Respond ONE JSON object: "
                     '{"notes": ["concise fact", ...]} (max 10). Only facts useful for future data analysis.'},
                    {"role": "user", "content": f"REQUIREMENT: {doc_requirement}\n\n{doc_ctx[:9000]}"}],
                    task="doc") or {}
                notes = [str(n).strip() for n in (extract.get("notes") or []) if str(n).strip()][:10]
                saved_names = []
                if notes:
                    nmap = {}
                    if ds_ids:
                        id_list = ", ".join(f"'{safe_id(d)}'" for d in ds_ids)
                        nmap = {r[0]: r[1] for r in (await dp_query(
                            f"SELECT id, name FROM _datasources WHERE id IN ({id_list})", max_rows=20))["rows"]}
                    for d in ds_ids[:4]:
                        try:
                            # skip facts already captured so re-reading a page never duplicates
                            cur = (await dp_query(
                                f"SELECT coalesce(knowledge,'') FROM _datasources WHERE id = '{safe_id(d)}'",
                                max_rows=1))["rows"]
                            curtext = (cur[0][0] if cur else "").lower()
                            fresh = [n for n in notes if n[:45].lower() not in curtext]
                            if fresh:
                                await regen_knowledge(d, extra_notes=[f"(from Confluence) {n}" for n in fresh])
                            saved_names.append(nmap.get(d, d))
                        except Exception as e:
                            jlog(job, f"knowledge save failed for {d}: {str(e)[:80]}")
                jlog(job, f"📚 captured {len(notes)} fact(s) into knowledge: {', '.join(saved_names) or '(none)'}")
                brief = (
                    f'The user asked: "{req.message}". You read the Confluence document and recorded '
                    f"{len(notes)} durable fact(s) into the knowledge for: {', '.join(saved_names) or 'the data source(s)'}. "
                    f"The facts: {json.dumps(notes, ensure_ascii=False)}. "
                    "Confirm briefly and naturally that every future analysis on this data will now use these facts. "
                    "Do NOT run analysis now."
                )
                reply = await respond(history, brief, lang)
                return {"reply": reply, "action": action, "notes_saved": len(notes),
                        "datasources": saved_names}

            # UC2 — create a new Confluence report
            if action == "create_document":
                job["stage"] = "preparing the Confluence report"
                spec = None
                dash_uid = ""
                pick = (str(act.get("dashboard_uid") or "").strip()
                        or req.mention_dash_uid or req.dashboard_uid or "")
                if pick:
                    spec, dash_uid = await project_dash_spec(pick)
                if spec is None and dash_rows:
                    spec, dash_uid = await project_dash_spec(dash_rows[0][0])  # most recent
                panels, insights_md, findings, dash_url = [], "", [], ""
                if spec:
                    panels = spec.get("panels") or []
                    insights_md = spec.get("insights_md") or ""
                    dash_url = f"{DATAPLANE_ENDPOINT}/d/{dash_uid}"
                    jlog(job, f"📝 The report agent is building from dashboard '{spec.get('title', dash_uid)}' "
                              f"({len(panels)} panel(s))")
                else:
                    jlog(job, "📝 The report agent found no dashboard — writing a prose report from the data")
                    exploration, _ = await run_explorer(doc_requirement, schema_text, "analyze", None, job)
                    findings = exploration.get("findings") or []
                pdata = await collect_panel_data(panels)
                convo = _doc_convo_context(history)
                plan_doc = await run_doc_pipeline(doc_requirement, lang, panels, pdata, insights_md,
                                                  findings, doc_ctx, convo, job=job)
                if act.get("document_title"):
                    plan_doc["title"] = str(act["document_title"])[:240]
                title, storage, images = await assemble_doc_storage(
                    plan_doc, panels, project_name=proj_name, dash_url=dash_url, pdata=pdata)
                try:
                    page = await conf_create_page(title, storage)
                    up = await conf_upload_images(page["id"], images, job)
                    jlog(job, f"📎 uploaded {up}/{len(images)} chart image(s)")
                except Exception as e:
                    jlog(job, f"❌ Confluence create failed: {str(e)[:160]}")
                    reply = await respond(history,
                        f'The user asked to create a Confluence report. Publishing it failed (internal, do not '
                        f"quote raw: {str(e)[:160]}). Apologize briefly and suggest trying again.", lang)
                    return {"reply": reply, "action": action, "error": True}
                await record_document(sess["project_id"], sid, page, dash_uid, owner=proj_owner)
                jlog(job, f"📄 published Confluence report: {page['title']} → {page['url']}")
                brief = (
                    f'The user asked: "{req.message}". You wrote and published a Confluence report titled '
                    f'"{page["title"]}"'
                    + (f' from the dashboard "{spec.get("title")}"' if spec else " from a data analysis")
                    + f", with {len([p for p in panels])} rebuilt chart(s) and an executive summary. "
                    f"Give them this exact link to open it: {page['url']} . "
                    "Mention it also now appears in the project's Report tab. Keep it short and concrete."
                )
                reply = await respond(history, brief, lang)
                doc_meta = {"document": {"title": page["title"], "url": page["url"],
                                         "page_id": page["id"]}}
                return {"reply": reply, "action": action, **doc_meta}

            # UC3 — update an existing Confluence report
            if action == "update_document":
                # An @-mentioned report IS the target — no disambiguation needed.
                target = mention_doc
                if target is None:
                    docs = await list_project_documents(sess["project_id"])
                    if not docs:
                        reply = await respond(history,
                            f'The user asked to update a Confluence report ("{req.message}"), but this project '
                            "has not created any Confluence reports yet. Tell them and offer to create one.", lang)
                        return {"reply": reply, "action": action}
                    matches = match_documents(docs, str(act.get("document_query") or req.message))
                    if len(matches) != 1:
                        listing = "; ".join(f'"{d["title"]}"' for d in docs[:8])
                        reply = await respond(history,
                            f'The user asked to update a Confluence report ("{req.message}") but it is unclear which '
                            f"one. Ask them to pick from the project's existing reports: {listing}.", lang)
                        return {"reply": reply, "action": action, "documents": docs[:8]}
                    target = matches[0]
                job["stage"] = "updating the Confluence report"
                existing = await conf_page_text(target["page_id"])
                spec = None
                dash_uid = target.get("dashboard_uid") or ""
                pick = str(act.get("dashboard_uid") or "").strip() or dash_uid
                if pick:
                    spec, dash_uid = await project_dash_spec(pick)
                panels = (spec.get("panels") if spec else []) or []
                insights_md = (spec.get("insights_md") if spec else "") or ""
                dash_url = f"{DATAPLANE_ENDPOINT}/d/{dash_uid}" if dash_uid else ""
                pdata = await collect_panel_data(panels)
                convo = _doc_convo_context(history)
                plan_doc = await run_doc_pipeline(doc_requirement, lang, panels, pdata, insights_md,
                                                  [], doc_ctx, convo,
                                                  existing=(existing["text"] if existing else ""), job=job)
                if not plan_doc.get("title"):
                    plan_doc["title"] = target["title"]
                title, storage, images = await assemble_doc_storage(
                    plan_doc, panels, project_name=proj_name, dash_url=dash_url, pdata=pdata)
                try:
                    page = await conf_update_page(target["page_id"], storage,
                                                  title=plan_doc.get("title") or target["title"])
                    up = await conf_upload_images(page["id"], images, job)
                    jlog(job, f"📎 uploaded {up}/{len(images)} chart image(s)")
                except Exception as e:
                    jlog(job, f"❌ Confluence update failed: {str(e)[:160]}")
                    reply = await respond(history,
                        f'The user asked to update a Confluence report. The update failed (internal, do not '
                        f"quote raw: {str(e)[:160]}). Apologize briefly and suggest trying again.", lang)
                    return {"reply": reply, "action": action, "error": True}
                page["space_key"] = target.get("space_key", "")
                await record_document(sess["project_id"], sid, page, dash_uid, owner=proj_owner)
                jlog(job, f"📄 updated Confluence report: {page['title']} → {page['url']}")
                brief = (
                    f'The user asked: "{req.message}". You updated the existing Confluence report '
                    f'"{page["title"]}" and published the new version. '
                    f"Give them this exact link to open it: {page['url']} . Keep it short and concrete."
                )
                reply = await respond(history, brief, lang)
                doc_meta = {"document": {"title": page["title"], "url": page["url"],
                                         "page_id": page["id"]}}
                return {"reply": reply, "action": action, **doc_meta}

        # ---- create / update dashboard ------------------------------------------
        # Update target: the dashboard in UI context, or one the planner picked
        # from this project. For creates, a picked dashboard serves as the base.
        if not current_spec and act.get("dashboard_uid"):
            current_spec, current_uid = await project_dash_spec(str(act["dashboard_uid"]))
        is_update = action == "update_dashboard" and current_spec is not None

        # Non-specific "build me a dashboard" requests get the full showcase
        # treatment: deeper exploration, a richer multi-viz build, and an art-
        # direction pass. Specific chart requests / updates keep the lean path.
        scope = str(act.get("dashboard_scope") or "").lower()
        if is_update:
            scope = "standard"
        elif scope not in ("showcase", "standard"):
            scope = "showcase" if re.search(
                r"(?i)comprehensive|overview|showcase|impress|beautiful|stunning|"
                r"toàn diện|tổng quan|ấn tượng|đẹp", requirement + " " + req.message) else "standard"
        if scope == "showcase":
            jlog(job, "✨ showcase scope: going all-out — deep exploration, full viz palette, art direction")
        # pick up any edits to the Grafana design templates before styling anything
        await refresh_design_standard()
        exploration, n_queries = await run_explorer(
            requirement, schema_text, "dashboard", current_spec, job,
            max_q=SHOWCASE_EXPLORE_QUERIES if scope == "showcase" else MAX_EXPLORE_QUERIES,
        )

        design = None
        validated: list[dict] = []
        skipped: list[dict] = []
        filters: list[dict] = []
        var_subs: dict[str, str] = {}
        verdict: dict = {"approved": True, "issues": [], "suggestions": []}
        feedback = ""
        prev_panels: list[dict] | None = None
        rounds_used = 0

        # QA loop: build → validate SQL → render every panel through Grafana →
        # QA agent verdict → revise, until approved / human input needed / budget.
        # A round where EVERY panel fails validation also loops back with the SQL
        # errors as feedback instead of giving up.
        reports: list[dict] = []
        for round_no in range(QA_MAX_ROUNDS):
            rounds_used = round_no + 1
            job["stage"] = "designing dashboard panels" if round_no == 0 else f"rebuilding per QA feedback (round {round_no + 1})"
            jlog(job, "🧱 The builder agent is designing the panels" if round_no == 0 else f"🧱 The builder agent is revising (round {round_no + 1})")
            design = await run_builder(
                requirement, schema_text, exploration,
                current_spec, feedback, prev_panels,
                lang if sess.get("language") in ("vi", "en") else "",
                scope=scope,
            )
            if not design or not design.get("panels"):
                break
            jlog(job, "🧱 panels: " + ", ".join(str(p.get("title"))[:40] for p in design["panels"][:12]))
            prev_panels = design["panels"]
            filters, var_subs = await prepare_filters(design.get("filters"), schema)
            if filters:
                jlog(job, "🎚 filters: " + ", ".join("$" + f["name"] for f in filters))
                # a breakdown panel must not be filtered by the column it groups by
                _strip_self_group_filters(design["panels"], filters)
            job["stage"] = "validating panel SQL against your data"
            validated, _previews, skipped = await validate_panels(requirement, design["panels"], schema_text, var_subs)
            for p in validated:  # style rule: no emojis in titles, ever
                p["title"] = strip_emoji(str(p.get("title") or "")) or p.get("title")
            for s in skipped:
                jlog(job, f"🔧 dropped '{s.get('title')}': {str(s.get('error'))[:120]}")
            if not validated:
                verdict = {"approved": False, "issues": [s["error"] for s in skipped[:3]], "suggestions": []}
                feedback = "Every panel failed SQL validation. Rebuild the full panel list fixing these errors:\n" + "\n".join(
                    f"- {s['title']}: {s['error']}" for s in skipped[:8]
                )
                jlog(job, "❌ every panel failed validation — rebuilding with the errors as feedback")
                continue
            reports = await qa_render_reports(validated, job, var_subs)
            job["stage"] = "QA agent reviewing the rendered output"
            jlog(job, f"🧪 The QA agent is reviewing {len(validated)} rendered panel(s) through Grafana")
            verdict = await run_qa(requirement, exploration, reports, skipped,
                                   design.get("insights_md", ""), schema_text, filters, scope)
            jlog(job, f"🧪 The QA agent's verdict: approved={verdict.get('approved')} score={verdict.get('score')}"
                      + (" needs_human" if verdict.get("needs_human") else ""))
            for pv in (verdict.get("panel_verdicts") or []):
                if not pv.get("pass"):
                    jlog(job, f"   ❌ {pv.get('title')}: {str(pv.get('issue'))[:140]}")
            if verdict.get("approved") or verdict.get("needs_human") or round_no == QA_MAX_ROUNDS - 1:
                break
            feedback = (verdict.get("revision_instructions") or "") + "\nIssues: " + "; ".join(
                (verdict.get("issues") or [])
                + [f"{pv.get('title')}: {pv.get('issue')}" for pv in (verdict.get("panel_verdicts") or []) if not pv.get("pass")]
            )
            prev_panels = validated

        if not design or not design.get("panels"):
            reply = await respond(history, (
                f'The user asked: "{req.message}", but you could not turn it into a concrete panel plan. '
                "Apologize briefly and ask them to rephrase or narrow the request — no technical jargon."
            ), lang)
            return {"reply": reply}
        if not validated:
            job["stage"] = "writing up what went wrong"
            reply = await respond(history, (
                f'The user asked: "{req.message}". You tried {rounds_used} time(s) to build the dashboard, '
                f"but every panel's query kept failing against the data. Internal error summary (do NOT quote SQL or raw "
                f"errors to the user): {'; '.join(s['error'][:120] for s in skipped[:4])}\n"
                "Explain in plain language that the dashboard could not be built this time, your best guess why, "
                "and suggest a simpler phrasing or what detail would help."
            ), lang)
            return {"reply": reply, "skipped": skipped}

        # A panel that renders NO data never ships: an empty/NULL/erroring tile is
        # worse than an omitted one. Drop deterministically from the FINAL Grafana
        # renders (plus QA-failed zero-stats, which are broken extractions in
        # practice) instead of trusting the revision loop to always converge.
        vmap = {pv.get("title"): pv for pv in (verdict.get("panel_verdicts") or [])}
        kept: list[tuple[dict, dict]] = []
        dropped_empty: list[str] = []
        dropped_viz: set[str] = set()   # viz kinds that were built but did not ship
        for i, p in enumerate(validated):
            rend = (reports[i].get("rendered") or {}) if i < len(reports) else {}
            flags = rend.get("flags") or []
            pv = vmap.get(p.get("title")) or {}
            empty = (
                rend.get("rows") == 0
                or any(f.startswith("RENDER ERROR") for f in flags)
                # rows exist but every numeric series is all-NULL → blank chart;
                # tables can still carry useful text columns, so spare them
                or (p.get("viz") != "table" and any(f.startswith("NOVALUES") for f in flags))
                or (p.get("viz") in _SINGLE_VALUE_VIZ and rend.get("stat_value", "?") is None)
                or (p.get("viz") in _SINGLE_VALUE_VIZ and rend.get("stat_value", "?") == 0 and pv.get("pass") is False)
            )
            if empty:
                dropped_empty.append(str(p.get("title")))
                dropped_viz.add(str(p.get("viz")))
                jlog(job, f"🚫 omitted '{p.get('title')}' — renders no data")
            else:
                kept.append((p, rend))
        if not kept:
            reply = await respond(history, (
                f'The user asked: "{req.message}". Every panel the team built rendered empty against the live '
                "data, so nothing was published (we never ship blank panels). Explain plainly, give your best "
                "guess why (likely over-filtering or fields that are empty in this data), and ask what to adjust."
            ), lang)
            return {"reply": reply, "skipped": skipped}
        validated = [p for p, _ in kept]

        uid = current_uid if is_update else "dash-" + secrets.token_hex(4)
        title = strip_emoji(design.get("title") or "") or "Analytics Dashboard"
        insights_md = design.get("insights_md") or ""

        # ART DIRECTION: new dashboards get a one-shot designer pass (hero header,
        # themed sections, per-panel styling). Updates reuse the stored design so
        # small edits never reshuffle the look — exactly the current rules.
        design_request = str(act.get("design_request") or "").strip()
        if is_update:
            stored_panels = [p for p in (current_spec or {}).get("panels") or [] if isinstance(p, dict)]
            # A degraded model round sometimes ASCII-strips Vietnamese titles
            # ('Tỷ lệ' -> 'Ty le'), silently unlinking sections and styles — when
            # the new title is just the diacritic-stripped twin of a stored one,
            # restore the original.
            folded = {}
            for sp in stored_panels:
                folded.setdefault(_fold_ascii(str(sp.get("title"))), str(sp.get("title")))
            for p in validated:
                t = str(p.get("title") or "")
                orig = folded.get(_fold_ascii(t))
                if orig and orig != t and t.isascii() and not orig.isascii():
                    jlog(job, f"🔤 restored diacritics on panel title: '{t}' -> '{orig}'")
                    p["title"] = orig
            orig_title = folded.get(_fold_ascii(title))
            if orig_title and orig_title != title and title.isascii() and not orig_title.isascii():
                title = orig_title
            art = (current_spec or {}).get("design") or {}
            # Visual-change requests (colors, header, sections...) can ONLY be
            # honored by re-running the designer — the stored design is otherwise
            # reused verbatim and the request would be silently ignored.
            if design_request:
                job["stage"] = "art director applying the requested design changes"
                jlog(job, f"🎨 The designer agent is applying your requested change: {design_request[:120]}")
                try:
                    art = await run_designer(requirement, title, insights_md, validated, reports,
                                             lang if sess.get("language") in ("vi", "en") else "", job,
                                             current_design=art, instruction=design_request)
                except Exception as e:
                    jlog(job, f"🎨 The designer agent's revision failed ({str(e)[:120]}) — keeping the stored design")
            # builders are told to copy "style" through on unchanged panels but
            # can't be trusted to — inherit stored styles by title deterministically
            prev_styles = {str(p.get("title")): p["style"] for p in stored_panels if p.get("style")}
            for p in validated:
                if not p.get("style") and str(p.get("title")) in prev_styles:
                    p["style"] = prev_styles[str(p.get("title"))]
        else:
            job["stage"] = "art director styling the dashboard"
            try:
                art = await run_designer(requirement, title, insights_md, validated, reports,
                                         lang if sess.get("language") in ("vi", "en") else "", job)
            except Exception as e:
                jlog(job, f"🎨 The designer agent's pass failed ({str(e)[:120]}) — shipping baseline styling")
                art = {}

        # clarity pass: cast numeric category columns to text and demote unreadable
        # many-row bargauges to bars, using the types Grafana actually rendered.
        _clarify_category_panels(validated)

        time_range = await compute_time_range(validated, var_subs)

        # FINAL empty-guard at the EXACT window that ships. QA rendered every
        # panel wide-open (all time), but the published dashboard pins its time
        # picker to compute_time_range's narrow span. A panel filtered on a date
        # column outside that window (or one the range-computation ignored)
        # renders fine wide-open yet "No data" live — the wide-open guard above
        # can't see it. Re-render each survivor at the ship window and drop any
        # that go empty there. Panels that define the window are covered by
        # construction, so dropping never shrinks it (no recompute needed).
        win_from, win_to = _range_to_ms(time_range)

        async def _live_render(p: dict) -> dict:
            fmt = "time_series" if p.get("viz") in _TIME_FIRST_VIZ else "table"
            try:
                a = await gf_ds_query(sub_for_grafana(p["sql"], var_subs), fmt, win_from, win_to)
                return summarize_rendered(p.get("viz", "table"), a)
            except Exception as e:
                return {"rows": 0, "flags": [f"RENDER ERROR: {str(e)[:200]}"]}

        live_results = await gather_bounded(6, *(_live_render(p) for p, _ in kept))
        final_kept: list[tuple[dict, dict]] = []
        for (p, rend), live in zip(kept, live_results):
            if isinstance(live, Exception):
                live = {"rows": 0, "flags": [f"RENDER ERROR: {str(live)[:200]}"]}
            live_empty = (
                live.get("rows") == 0
                or any(f.startswith("RENDER ERROR") for f in (live.get("flags") or []))
                or (p.get("viz") != "table" and any(f.startswith("NOVALUES") for f in (live.get("flags") or [])))
                or (p.get("viz") in _SINGLE_VALUE_VIZ and live.get("stat_value", "?") is None)
            )
            if live_empty:
                dropped_empty.append(str(p.get("title")))
                dropped_viz.add(str(p.get("viz")))
                jlog(job, f"🚫 omitted '{p.get('title')}' — renders no data in the dashboard's time window")
            else:
                final_kept.append((p, rend))
        if final_kept != kept:
            kept = final_kept
            validated = [p for p, _ in kept]
            if not kept:
                reply = await respond(history, (
                    f'The user asked: "{req.message}". Every panel rendered empty within the dashboard\'s '
                    "time window, so nothing was published (we never ship blank panels). Explain plainly, give "
                    "your best guess why (likely the data falls outside the default time range, or over-filtering), "
                    "and ask what to adjust."
                ), lang)
                return {"reply": reply, "skipped": skipped}

        dashboard = build_dashboard(uid, title, validated, insights_md, time_range, filters, art)
        gf = await gf_save_dashboard(dashboard)
        url = f"{DATAPLANE_ENDPOINT}{gf.get('url', '/d/' + uid)}"

        # Human-verifiable QA report: per panel, what Grafana ACTUALLY rendered
        # (rows, flags) + the QA agent's verdict + the panel id so the UI can
        # embed the live panel itself for the user to inspect.
        qa_report = []
        for p, rend in kept:
            pv = vmap.get(p.get("title")) or {}
            qa_report.append({
                "title": p.get("title"), "viz": p.get("viz"), "panel_id": p.get("panel_id"),
                "pass": bool(pv.get("pass", not rend.get("flags"))),
                "issue": str(pv.get("issue") or "")[:200],
                "rows": rend.get("rows"), "flags": (rend.get("flags") or [])[:3],
            })

        await dp_exec(
            "INSERT INTO _dashboards (uid, title, spec, project_id, session_id, updated_at)"
            " VALUES (%s, %s, %s::jsonb, %s, %s, now()) "
            "ON CONFLICT (uid) DO UPDATE SET title=EXCLUDED.title, spec=EXCLUDED.spec,"
            " project_id=EXCLUDED.project_id, session_id=EXCLUDED.session_id, updated_at=now()",
            [uid, title, json.dumps({"title": title, "requirement": requirement,
                                     "insights_md": insights_md, "filters": filters, "panels": validated,
                                     "qa": qa_report, "time_range": time_range,
                                     # last on purpose: context slices spec[:4000] and must see panels first
                                     "design": art}),
             sess["project_id"], sid],
        )

        job["stage"] = "publishing & writing the summary"
        jlog(job, f"📊 published '{title}' ({uid}) with {len(validated)} panel(s)")
        brief = (
            f'The user asked: "{req.message}".\n'
            f"You explored the data ({n_queries} queries) and {'updated' if is_update else 'built'} the dashboard \"{title}\" "
            f"with panels: {json.dumps([{'title': v.get('title'), 'viz': v.get('viz')} for v in validated], ensure_ascii=False)}.\n"
            f"Key findings from the real data: {json.dumps(exploration.get('findings') or [], ensure_ascii=False)}\n"
            f"A QA agent tested every panel's rendered output through Grafana ({rounds_used} build round(s)) — "
            f"each kept panel returns real data (we drop any that render empty).\n"
            "HONESTY — the panel list above is the COMPLETE set that shipped; the dashboard contains those and "
            "nothing else. You verified the QUERIES return data, not the final pixels, so do NOT claim a panel "
            "'displays perfectly', 'looks great', or 'renders beautifully'. Only claim a chart exists or is fixed "
            "if its title is in that list. If the user earlier said a panel that IS in the list was broken, you "
            "may confirm you rebuilt it so it now returns data and invite them to refresh and check.\n"
        )
        if not is_update and (art.get("header") or art.get("header_html") or art.get("sections")):
            brief += (
                "An art-direction pass styled the dashboard following the company design system (hero header, "
                "themed sections, insight cards, one coordinated palette across all visualizations) — you can "
                "mention it's built to look good, not just be correct.\n"
            )
        elif is_update:
            brief += (
                ("The art director re-ran and applied the requested visual changes.\n" if design_request else
                 "The dashboard's existing visual design (header, sections, colors) was kept as-is — do NOT claim "
                 "any visual/design change was made.\n")
            )
        if filters:
            brief += (
                "The dashboard has interactive filter dropdowns at the top: "
                + ", ".join(f["label"] for f in filters)
                + " — mention they can slice every panel with these.\n"
            )
        omitted_titles = list(dict.fromkeys(
            dropped_empty + [str(s.get("title")) for s in skipped]))
        if omitted_titles:
            brief += (
                f"NOT ON THE DASHBOARD — these were built but OMITTED because they returned no usable data "
                f"(empty/all-null, a SQL error, or nothing inside the time window): {', '.join(omitted_titles[:6])}. "
                "We never ship blank panels. If the user asked for or complained about any of these, you MUST tell "
                "them plainly it could NOT be shown this time and give the likely reason (the data is empty, "
                "over-filtered, or outside the default time range) — do NOT say it now works or imply it exists. "
                "Invite them to share context if a metric should be there.\n"
            )
        if verdict.get("needs_human") and verdict.get("questions"):
            brief += (
                "QA needs the data owner's input before this can be considered final — the dashboard is published as a draft. "
                "You MUST clearly ask the user these questions (keep their exact meaning): "
                + " | ".join(verdict["questions"][:3]) + "\n"
            )
        elif not verdict.get("approved"):
            brief += (
                "QA did NOT fully approve after all revision rounds. Be honest about the remaining issues: "
                + "; ".join((verdict.get("issues") or ["unspecified"])[:3]) + "\n"
            )
        if doc_ctx:
            brief += (
                f"\n{doc_ctx[:4000]}\nThe dashboard was built with this document as business context — "
                "where it explains or contrasts with the numbers, say so, citing the document by title.\n"
            )
        brief += (
            "Tell the user what the data revealed (lead with the most interesting numbers) and what the dashboard shows. "
            "The dashboard appears as a card below your message, with a per-panel verification view showing exactly what "
            "Grafana renders — invite them to check it and give feedback if anything looks off."
        )
        reply = await respond(history, brief, lang)

        # Deterministic claim-grounding backstop: even with the brief + rules,
        # the responder occasionally confirms a chart that isn't on the dashboard
        # (e.g. "the heatmap now works" when the heatmap was dropped or never
        # built). Catch any positive mention of an absent viz kind / omitted panel
        # and append a factual correction so a false confirmation never reaches
        # the user. Ground truth = what actually shipped (`validated`).
        shipped_viz = {str(p.get("viz")) for p in validated}
        absent = detect_absent_claims(
            reply, shipped_viz, omitted_titles,
            requested_text=f"{req.message}\n{requirement}", dropped_viz=dropped_viz)
        if absent:
            jlog(job, f"⚠️ reply referenced absent panel(s)/viz: {', '.join(absent[:4])} — appending correction")
            vi = sess.get("language") == "vi" or (
                sess.get("language") not in ("en",) and any(ord(c) > 127 for c in (req.message or "")))
            items = ", ".join(absent[:4])
            reply += (
                f"\n\n_Lưu ý: bảng điều khiển hiện chưa bao gồm {items} — phần này không thể hiển thị lần này "
                "(dữ liệu trống, bị lọc quá mức, hoặc nằm ngoài khoảng thời gian mặc định). Hãy cho tôi biết nếu "
                "bạn muốn điều chỉnh._"
                if vi else
                f"\n\n_Note: the dashboard does not currently include {items} — it couldn't be shown this time "
                "(the data came back empty, was over-filtered, or fell outside the default time range). Let me "
                "know if you'd like to adjust._"
            )

        verification = {
            "approved": bool(verdict.get("approved")),
            "needs_human": bool(verdict.get("needs_human")),
            "questions": (verdict.get("questions") or [])[:3],
            "score": verdict.get("score"),
            "issues": verdict.get("issues") or [],
        }
        return {
            "reply": reply,
            "dashboard_uid": uid,
            "dashboard_url": url,
            "dashboard_title": title,
            "panels": [{"title": v.get("title"), "viz": v.get("viz")} for v in validated],
            "skipped": skipped,
            "exploration_queries": n_queries,
            "qa_rounds": rounds_used,
            "verification": verification,
            "qa_report": qa_report,
            "time_range": time_range,
            "suggestions": (verdict.get("suggestions") or [])[:3],
        }

    # ---- run the planned action(s) in order, then compose ONE turn ----------
    # Usually one action. For a genuinely multi-intent message the planner
    # returns several; we run them in order (so a dashboard build precedes the
    # report that embeds it), then merge into a single assistant turn so live
    # output and reloaded history stay consistent.
    results: list[dict] = []
    for _i, _act in enumerate(plans):
        if len(plans) > 1:
            job["stage"] = f"step {_i + 1}/{len(plans)}: {_act.get('action')}"
            jlog(job, f"▶ action {_i + 1}/{len(plans)}: {_act.get('action')}")
        try:
            res = await _run_action(_act)
        except Exception as e:
            jlog(job, f"❌ action '{_act.get('action')}' failed: {str(e)[:160]}")
            _emsg = await respond(history, (
                f'You attempted part of the request (the "{_act.get("action")}" step) but it failed '
                "internally. Tell the user plainly that this part did not complete and suggest retrying."), lang)
            res = {"reply": _emsg, "error": True}
        if isinstance(res, dict):
            results.append(res)

    parts = [str(r.get("reply") or "").strip() for r in results if str(r.get("reply") or "").strip()]
    if len(parts) == 1:
        reply = parts[0]
    elif parts:
        reply = "\n\n".join(parts)
    else:
        reply = await respond(history, (
            f'The user said: "{req.message}". Acknowledge briefly and ask what they would like to do with their data.'), lang)

    # The card-bearing keys are mirrored into the saved turn's meta so the UI
    # re-renders dashboard / report cards when history reloads.
    _CARD_KEYS = ("dashboard_uid", "dashboard_title", "dashboard_url", "verification",
                  "qa_report", "time_range", "document")
    turn_meta: dict = {}
    payload: dict = {}
    for r in results:
        payload.update({k: v for k, v in r.items() if k != "reply"})
        for k in _CARD_KEYS:
            if k in r:
                turn_meta[k] = r[k]
    # Persist the reliability breakdown (only when something was retried/handled)
    # so the expandable notice is still there when the conversation is reopened.
    _turn_health = summarize_turn_health(_turn_events.get())
    if not _turn_health.get("ok"):
        turn_meta["health"] = _turn_health
    await save_turn(sid, "assistant", reply, turn_meta)
    payload["reply"] = reply
    payload["actions"] = [a.get("action") for a in plans]

    await log_request(
        session_id=sid, project_id=sess["project_id"], username=job.get("user", ""),
        user_msg=req.message, planner_model=ptrace.get("model", ""),
        planner_raw=ptrace.get("raw", ""), plan=(plan if isinstance(plan, dict) else {}),
        actions=plans, reply=reply, latency_ms=int((time.time() - t0) * 1000),
        activity=job.get("log") or [],
    )
    return payload



# ------------------------------------------------------------------ http api

@app.get("/")
async def index():
    return FileResponse(Path(__file__).parent / "ui" / "index.html")


@app.get("/health")
async def health():
    return {"status": "Healthy", "version": APP_VERSION}


@app.get("/api/config")
async def api_config(user: str = Depends(require_user)):
    return {"username": user, "grafana_base": DATAPLANE_ENDPOINT}


# ---- projects ----

class ProjectReq(BaseModel):
    name: str
    language: str = "auto"   # auto | en | vi — the project's reply/dashboard language


@app.get("/api/projects")
async def list_projects(user: str = Depends(require_user)):
    await ensure_meta()
    r = await dp_query(
        f"SELECT id, name, coalesce(language,'auto'), created_at::text FROM _projects"
        f" WHERE owner = '{user}' ORDER BY created_at DESC", max_rows=100)
    return {"projects": [{"id": i, "name": n, "language": lg, "created_at": c}
                         for i, n, lg, c in r["rows"]]}


@app.post("/api/projects")
async def create_project(req: ProjectReq, user: str = Depends(require_user)):
    await ensure_meta()
    name = req.name.strip()[:80] or "Untitled project"
    language = req.language if req.language in ("auto", "en", "vi") else "auto"
    pid = "p" + secrets.token_hex(4)
    await dp_exec("INSERT INTO _projects (id, owner, name, language) VALUES (%s, %s, %s, %s)",
                  [pid, user, name, language])
    return {"project": {"id": pid, "name": name, "language": language}}


class ProjectPatch(BaseModel):
    name: str | None = None
    language: str | None = None


@app.patch("/api/projects/{pid}")
async def patch_project(pid: str, req: ProjectPatch, user: str = Depends(require_user)):
    await ensure_meta()
    proj = await own_project(pid, user)
    name = (req.name or "").strip()[:80] or proj["name"]
    language = req.language if req.language in ("auto", "en", "vi") else proj["language"]
    await dp_exec("UPDATE _projects SET name = %s, language = %s WHERE id = %s",
                  [name, language, proj["id"]])
    return {"project": {"id": proj["id"], "name": name, "language": language}}


@app.delete("/api/projects/{pid}")
async def delete_project(pid: str, user: str = Depends(require_user)):
    """Remove the project and EVERYTHING in it: tables, dashboards, sessions."""
    await ensure_meta()
    proj = await own_project(pid, user)
    for phys in await project_tables(proj["id"]):
        try:
            await dp_exec(f'DROP TABLE IF EXISTS "{phys}"')
            await dp_exec("DELETE FROM _data_dictionary WHERE table_name = %s", [phys])
        except Exception:
            pass
    dash = await dp_query(f"SELECT uid FROM _dashboards WHERE project_id = '{proj['id']}'", max_rows=200)
    for (u,) in dash["rows"]:
        try:
            await gf_delete_dashboard(u)
        except Exception:
            pass
    await dp_exec("DELETE FROM _dashboards WHERE project_id = %s", [proj["id"]])
    await dp_exec(
        "DELETE FROM _conversations WHERE session_id IN (SELECT id FROM _sessions WHERE project_id = %s)",
        [proj["id"]])
    await dp_exec("DELETE FROM _sessions WHERE project_id = %s", [proj["id"]])
    await dp_exec(
        "DELETE FROM _ds_tables WHERE datasource_id IN (SELECT id FROM _datasources WHERE project_id = %s)",
        [proj["id"]])
    await dp_exec("DELETE FROM _datasources WHERE project_id = %s", [proj["id"]])
    # Drop our local record of Confluence reports, but never delete the pages
    # themselves — they live in the user's wiki and may be shared.
    await dp_exec("DELETE FROM _documents WHERE project_id = %s", [proj["id"]])
    await dp_exec("DELETE FROM _projects WHERE id = %s", [proj["id"]])
    return {"ok": True}


@app.get("/api/projects/{pid}/workspace")
async def workspace(pid: str, user: str = Depends(require_user)):
    """Everything the UI needs to render one project in a single call."""
    await ensure_meta()
    proj = await own_project(pid, user)
    ds_rows = (await dp_query(
        f"SELECT id, name, kind, (coalesce(knowledge,'') <> '') FROM _datasources"
        f" WHERE project_id = '{proj['id']}' ORDER BY created_at", max_rows=100))["rows"]
    tbl_rows = (await dp_query(
        f"SELECT t.datasource_id, t.logical_name, t.physical_table, t.row_count FROM _ds_tables t"
        f" JOIN _datasources d ON d.id = t.datasource_id WHERE d.project_id = '{proj['id']}' ORDER BY t.id",
        max_rows=500))["rows"]
    sess_rows = (await dp_query(
        f"SELECT id, title, datasource_ids, updated_at::text, coalesce(kind,'analysis'),"
        f" coalesce(datasource_id,'') FROM _sessions"
        f" WHERE project_id = '{proj['id']}' ORDER BY (coalesce(kind,'analysis') = 'curator'), updated_at DESC",
        max_rows=100))["rows"]
    dash_rows = (await dp_query(
        f"SELECT uid, title, updated_at::text FROM _dashboards"
        f" WHERE project_id = '{proj['id']}' ORDER BY updated_at DESC", max_rows=100))["rows"]
    documents = await list_project_documents(proj["id"])
    by_ds: dict[str, list] = {}
    for dsid, logical, phys, n in tbl_rows:
        by_ds.setdefault(dsid, []).append({"logical": logical, "physical": phys, "rows": n})
    return {
        "project": proj,
        "datasources": [{"id": i, "name": n, "kind": k, "has_knowledge": hk, "tables": by_ds.get(i, [])}
                        for i, n, k, hk in ds_rows],
        "sessions": [{"id": i, "title": t, "datasource_ids": d or [], "updated_at": u,
                      "kind": kd, "datasource_id": dsb}
                     for i, t, d, u, kd, dsb in sess_rows],
        "dashboards": [{"uid": u, "title": t, "updated_at": ts, "url": f"{DATAPLANE_ENDPOINT}/d/{u}"}
                       for u, t, ts in dash_rows],
        "documents": documents,
        "confluence_enabled": conf_enabled(),
    }


@app.get("/api/projects/{pid}/documents")
async def project_documents(pid: str, user: str = Depends(require_user)):
    """The 'Report' tab: every Confluence document created from this project."""
    await ensure_meta()
    proj = await own_project(pid, user)
    return {"documents": await list_project_documents(proj["id"]),
            "confluence_enabled": conf_enabled()}


# ---- data sources: chunked uploads, structure review, streaming import ----
# Big files can't travel as one request (the endpoint proxy 413s them) and
# can't be parsed in memory (4GB runtime). The UI slices the file into small
# chunks; the assembled file is ANALYZED first (structure proposal the user
# reviews) and then imported as a stream.

UPLOADS: dict[str, dict] = {}


def _gc_uploads():
    now = time.time()
    for uid in [u for u, v in UPLOADS.items() if now - v["created"] > UPLOAD_TTL]:
        try:
            Path(UPLOADS[uid]["path"]).unlink(missing_ok=True)
        except Exception:
            pass
        UPLOADS.pop(uid, None)


def _drop_upload(uid: str):
    u = UPLOADS.pop(uid, None)
    if u:
        try:
            Path(u["path"]).unlink(missing_ok=True)
        except Exception:
            pass


def _own_upload(uid: str, user: str) -> dict:
    u = UPLOADS.get(safe_id(uid))
    if not u or u["user"] != user:
        raise HTTPException(status_code=404, detail="upload not found (it may have expired — start again)")
    return u


class BeginUploadReq(BaseModel):
    filename: str
    size: int = 0


@app.post("/api/projects/{pid}/uploads")
async def begin_upload(pid: str, req: BeginUploadReq, user: str = Depends(require_user)):
    await ensure_meta()
    proj = await own_project(pid, user)
    _gc_uploads()
    if req.size > MAX_FILE_BYTES:
        raise HTTPException(status_code=400, detail="file exceeds the 2 GB per-file limit")
    active = sum(v.get("bytes", 0) for v in UPLOADS.values())
    if active + max(req.size, 0) > MAX_ACTIVE_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="upload capacity busy (5 GB in flight) — try again in a few minutes")
    uid = secrets.token_hex(8)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    path = UPLOAD_DIR / uid
    path.touch()
    UPLOADS[uid] = {"user": user, "pid": proj["id"], "path": str(path),
                    "name": (req.filename or "data")[:120], "bytes": 0,
                    "declared": req.size, "created": time.time()}
    return {"upload_id": uid}


@app.post("/api/uploads/{uid}/chunk")
async def upload_chunk(uid: str, request: Request, user: str = Depends(require_user)):
    u = _own_upload(uid, user)
    body = await request.body()
    if len(body) > UPLOAD_CHUNK_LIMIT:
        raise HTTPException(status_code=400, detail="chunk too large")
    if u["bytes"] + len(body) > MAX_FILE_BYTES:
        _drop_upload(uid)
        raise HTTPException(status_code=400, detail="file exceeds the 2 GB per-file limit")
    with open(u["path"], "ab") as f:
        f.write(body)
    u["bytes"] += len(body)
    return {"received": u["bytes"]}


@app.delete("/api/uploads/{uid}")
async def cancel_upload(uid: str, user: str = Depends(require_user)):
    _own_upload(uid, user)
    _drop_upload(uid)
    return {"ok": True}


async def _ds_sheet_map(dsid: str) -> dict[str, str]:
    """logical sheet name -> physical table for one data source."""
    r = await dp_query(
        f"SELECT logical_name, physical_table FROM _ds_tables WHERE datasource_id = '{safe_id(dsid)}'",
        max_rows=200)
    return {logical: phys for logical, phys in r["rows"]}


async def _import_target(pid: str, datasource_id: str, session_id: str,
                         user: str) -> tuple[dict, dict | None, str]:
    """Resolve + authorize the (project, datasource, session) trio every
    import-style endpoint receives."""
    proj = await own_project(pid, user)
    ds = await own_datasource(datasource_id, user) if datasource_id else None
    if ds and ds["project_id"] != proj["id"]:
        raise HTTPException(status_code=400, detail="data source belongs to another project")
    sid = ""
    if session_id:
        sess = await own_session(session_id, user)
        if sess["project_id"] == proj["id"]:
            sid = sess["id"]
    return proj, ds, sid


class AnalyzeReq(BaseModel):
    datasource_id: str = ""


@app.post("/api/uploads/{uid}/analyze")
async def analyze_uploaded(uid: str, req: AnalyzeReq, user: str = Depends(require_user)):
    """Stage 1 of an import: sample the file, detect pathologies (row-wrapped
    CSV, JSON-in-text columns), and produce a structure proposal the user
    reviews BEFORE anything is loaded."""
    await ensure_meta()
    u = _own_upload(uid, user)
    proj, ds, _ = await _import_target(u["pid"], req.datasource_id, "", user)
    jid = new_job(user)
    run_as_job(jid, lambda job: _analyze_upload(u, proj, ds, job))
    return {"job_id": jid}


async def _analyze_upload(u: dict, proj: dict, ds: dict | None, job: dict) -> dict:
    try:
        jlog(job, f"📦 analyzing '{u['name']}' ({u['bytes']:,} bytes)")
        job["stage"] = "sampling the file structure"
        sheets = file_sheets(u["path"], u["name"])
        existing = await _ds_sheet_map(ds["id"]) if ds else {}

        sheet_summaries, sheet_payload = [], []
        for logical, make_iter in sheets[:12]:
            # parse the first chunk in a worker thread — keeps /health alive so
            # the analyze step can't trip the liveness probe on a large file
            first = await asyncio.to_thread(lambda mi=make_iter: next(mi(), None))
            if first is None or first.empty:
                continue
            df = _slug_columns(first.head(2000).copy())
            df = coerce_datetimes(df)
            cols, json_cols = [], {}
            for c in df.columns:
                nonnull = df[c].dropna()
                samples = [str(v)[:80] for v in nonnull.head(3).tolist()]
                col_info = {
                    "name": c, "type": pg_type(df[c]),
                    "null_pct": round(100 * (1 - len(nonnull) / max(len(df), 1))),
                    "sample": samples,
                }
                # enum-like columns: the first rows rarely show every value —
                # report the distinct set across the WHOLE sampled slice so
                # the architect (and the user review) see real value lists
                try:
                    vc = nonnull.astype(str).str.slice(0, 60).value_counts()
                    if 0 < len(vc) <= 16:
                        col_info["values"] = [[v, int(n)] for v, n in vc.items()]
                except Exception:
                    pass
                cols.append(col_info)
                merged = _merged_json_paths(nonnull.head(10))
                if merged:
                    json_cols[c] = merged
            preview = [[None if (x is None or (isinstance(x, float) and math.isnan(x)))
                        else str(x)[:60] for x in row]
                       for row in df.head(5).itertuples(index=False, name=None)]
            sheet_summaries.append({
                "sheet": logical, "rows_sampled": len(df), "columns": cols,
                "json_columns": json_cols, "exists": logical in existing,
                "preview": {"columns": list(df.columns), "rows": preview},
            })
            sheet_payload.append({"sheet": logical, "columns": cols, "json_columns": json_cols})
            del df, first

        if not sheet_summaries:
            return {"reply": "⚠️ The file had no rows to analyze.", "error": True}

        job["stage"] = "drafting structure recommendations"
        jlog(job, f"🧠 The data architect agent is reviewing {len(sheet_summaries)} sheet(s)")
        plan = await llm_json(
            [{"role": "system", "content": STRUCTURE_RULES + "\n\n" + lang_directive(proj.get("language", "auto"))},
             {"role": "user", "content": json.dumps(sheet_payload, ensure_ascii=False, default=str)[:9000]}],
            task="profiler",
        ) or {}
        recs = []
        for rec in (plan.get("recommendations") or [])[:12]:
            if isinstance(rec, dict) and rec.get("source") and rec.get("path") and rec.get("column"):
                recs.append({
                    "sheet": str(rec.get("sheet") or sheet_summaries[0]["sheet"]),
                    "source": str(rec["source"]), "path": str(rec["path"]),
                    "column": slugify(str(rec["column"])),
                    "type": rec.get("type") if rec.get("type") in ("numeric", "text", "boolean", "timestamp") else "text",
                    "reason": str(rec.get("reason") or "")[:120],
                })
        conflicts = [s["sheet"] for s in sheet_summaries if s["exists"]]
        jlog(job, f"💡 {len(recs)} structure recommendation(s), {len(conflicts)} sheet conflict(s)")
        return {
            "needs_review": True,
            "proposal": {
                "description": str(plan.get("description") or "")[:500],
                "sheets": sheet_summaries,
                "recommendations": recs,
                "questions": [str(q)[:200] for q in (plan.get("questions") or [])[:4]],
                "domain_terms": [str(t)[:40] for t in (plan.get("domain_terms") or [])[:12]],
            },
            "conflicts": conflicts,
            "datasource_id": ds["id"] if ds else "",
        }
    except Exception as e:
        return {"reply": f"⚠️ Could not analyze the file: {e}", "error": True}


class ImportFileReq(BaseModel):
    datasource_id: str = ""
    datasource_name: str = ""
    notes: str = ""
    session_id: str = ""
    mode: str = ""                  # "" | "overwrite" | "append" (for sheet-name conflicts)
    transforms: list[dict] = []     # approved structure recommendations
    answers: list[str] = []         # the user's answers to the proposal questions
    domain_terms: list[str] = []


@app.post("/api/uploads/{uid}/import")
async def import_uploaded(uid: str, req: ImportFileReq, user: str = Depends(require_user)):
    """Stage 2: stream the assembled file into Postgres with the approved
    structure (transforms), then profile and refresh the knowledge document."""
    await ensure_meta()
    u = _own_upload(uid, user)
    proj, ds, sid = await _import_target(u["pid"], req.datasource_id, req.session_id, user)

    async def _run(job):
        try:
            sheets = file_sheets(u["path"], u["name"])
            result = await run_import(proj, ds, req.datasource_name or Path(u["name"]).stem,
                                      "import", sheets, u["name"], req.notes, req.mode,
                                      req.transforms, sid, job,
                                      answers=req.answers, domain_terms=req.domain_terms)
            if not result.get("needs_confirm"):
                _drop_upload(uid)
            return result
        except Exception as e:
            return {"reply": f"⚠️ Import failed: {e}", "error": True, "tables": []}

    jid = new_job(user)
    run_as_job(jid, _run)
    return {"job_id": jid}


class InsertReq(BaseModel):
    table_name: str
    csv_text: str
    datasource_id: str = ""
    datasource_name: str = ""
    notes: str = ""
    overwrite: bool = False
    session_id: str = ""


@app.post("/api/projects/{pid}/insert")
async def insert_data(pid: str, req: InsertReq, user: str = Depends(require_user)):
    """Direct insertion: pasted CSV/TSV text becomes a table in a data source."""
    await ensure_meta()
    proj, ds, sid = await _import_target(pid, req.datasource_id, req.session_id, user)
    logical = req.table_name.strip()[:60] or "data"
    content = req.csv_text.encode()
    jid = new_job(user)

    async def _run(job):
        try:
            df = read_pasted(content)
            if df.empty:
                return {"reply": "⚠️ No rows found in the pasted text.", "tables": []}
            return await run_import(proj, ds, req.datasource_name or "Inserted data", "insert",
                                    frame_sheets({logical: df}), "pasted data", req.notes,
                                    "overwrite" if req.overwrite else "", [], sid, job)
        except Exception as e:
            return {"reply": f"⚠️ Could not parse the pasted data: {e}", "error": True, "tables": []}

    run_as_job(jid, _run)
    return {"job_id": jid}


async def _ensure_curator_session(ds: dict, project_id: str) -> str:
    """Every data source gets a dedicated knowledge-curation conversation —
    it is the home of the whole import dialogue (understanding, questions,
    the user's answers and corrections)."""
    r = await dp_query(
        f"SELECT id FROM _sessions WHERE datasource_id = '{ds['id']}' AND kind = 'curator'", max_rows=1)
    if r["rows"]:
        return r["rows"][0][0]
    sid = "s" + secrets.token_hex(6)
    await dp_exec(
        "INSERT INTO _sessions (id, project_id, title, datasource_ids, kind, datasource_id)"
        " VALUES (%s, %s, %s, %s::jsonb, 'curator', %s)",
        [sid, project_id, f"📚 Knowledge: {ds['name']}"[:80], json.dumps([ds["id"]]), ds["id"]])
    return sid


@app.post("/api/datasources/{dsid}/curator")
async def get_or_create_curator(dsid: str, user: str = Depends(require_user)):
    """Entry point from the Data sources tab: jump into the knowledge-curation
    conversation for this source (created on demand for pre-curator sources)."""
    await ensure_meta()
    ds = await own_datasource(dsid, user)
    sid = await _ensure_curator_session(ds, ds["project_id"])
    return {"session_id": sid}


async def _attach_ds_to_session(sid: str, dsid: str):
    """A data source added during a conversation joins its selection."""
    try:
        r = await dp_query(f"SELECT datasource_ids FROM _sessions WHERE id = '{safe_id(sid)}'", max_rows=1)
        if not r["rows"]:
            return
        ids = r["rows"][0][0] or []
        if dsid not in ids:
            await dp_exec("UPDATE _sessions SET datasource_ids = %s::jsonb, updated_at = now() WHERE id = %s",
                          [json.dumps(ids + [dsid]), sid])
    except Exception:
        pass


def overall_dash_suggestion(ds_name: str, vi: bool) -> str:
    """The 'analyze everything' option — always offered alongside metric-specific
    builds so the user can get a comprehensive picture, not just one metric. The
    'overall/comprehensive/tổng quan' wording also trips the planner's showcase
    scope, so this builds the full multi-viz dashboard."""
    return (f"Phân tích tổng quan — dashboard toàn diện mọi insight quan trọng của {ds_name}" if vi
            else f"Overall analysis — a comprehensive dashboard of every key insight in {ds_name}")


def with_overall_suggestion(suggestions: list[str], ds_name: str, vi: bool) -> list[str]:
    """Guarantee the overall-analysis option is present (first) among the
    dashboard suggestions, without duplicating one the model already produced."""
    if not any(re.search(r"(?i)comprehensive|overall|overview|toàn diện|tổng quan|mọi insight|tất cả",
                         s or "") for s in (suggestions or [])):
        return [overall_dash_suggestion(ds_name, vi)] + list(suggestions or [])
    return list(suggestions or [])


async def run_import(proj: dict, ds: dict | None, ds_name: str, kind: str,
                     sheets: list[tuple[str, object]], origin: str, notes: str,
                     mode: str, transforms: list[dict], sid: str, job: dict,
                     answers: list[str] | None = None,
                     domain_terms: list[str] | None = None) -> dict:
    """Shared streaming import. Each sheet becomes one table of the data
    source. Conflicting sheet names need an explicit mode: 'overwrite'
    (drop + reload, same physical table so dashboards keep working) or
    'append' (rows added, columns aligned to the existing table)."""
    language = proj.get("language", "auto")
    existing = await _ds_sheet_map(ds["id"]) if ds else {}
    sheet_names = [logical for logical, _ in sheets]
    conflicts = [s for s in sheet_names if s in existing]
    if conflicts and mode not in ("overwrite", "append"):
        names = ", ".join(f"**{c}**" for c in conflicts)
        return {
            "needs_confirm": True,
            "conflicts": conflicts,
            "datasource_id": ds["id"] if ds else "",
            "reply": (f"Các sheet này đã tồn tại trong nguồn dữ liệu: {names}. "
                      "Hãy chọn: ghi đè, hoặc nối thêm các dòng mới."
                      if language == "vi" else
                      f"These sheets already exist in this data source: {names}. "
                      "Choose: overwrite them, or append the new rows."),
        }
    if not ds:
        dsid = "d" + secrets.token_hex(4)
        await dp_exec("INSERT INTO _datasources (id, project_id, name, kind) VALUES (%s, %s, %s, %s)",
                      [dsid, proj["id"], (ds_name or "Data")[:80], kind])
        ds = {"id": dsid, "project_id": proj["id"], "name": (ds_name or "Data")[:80]}
    try:
        curator_sid = await _ensure_curator_session(ds, proj["id"])
    except Exception:
        curator_sid = ""

    # Re-imports of the SAME data must not re-ask answered questions: pull the
    # newest knowledge doc the owner already curated for a same-named data
    # source (ANY of their projects) and hand it to the profiler as settled
    # facts (the user once answered "bỏ qua cột zaloid", then got asked again
    # after re-uploading the file into a new project).
    prior_doc = ""
    try:
        nm = ds["name"].replace("'", "''")
        owner_r = await dp_query(
            f"SELECT owner FROM _projects WHERE id = '{safe_id(proj['id'])}'", max_rows=1)
        owner = str(owner_r["rows"][0][0] if owner_r["rows"] else "").replace("'", "''")
        pr = await dp_query(
            f"SELECT coalesce(d.knowledge,'') FROM _datasources d"
            f" JOIN _projects p ON p.id = d.project_id"
            f" WHERE p.owner = '{owner}' AND lower(d.name) = lower('{nm}')"
            f" AND d.id <> '{ds['id']}' AND coalesce(d.knowledge,'') <> ''"
            f" ORDER BY d.created_at DESC LIMIT 1", max_rows=1)
        if pr["rows"] and pr["rows"][0][0]:
            prior_doc = pr["rows"][0][0]
            jlog(job, f"📚 found prior knowledge for '{ds['name']}' — carrying the confirmed facts over")
    except Exception:
        prior_doc = ""
    prof_notes = notes
    if prior_doc:
        prof_notes = ((notes + "\n\n") if notes else "") + (
            "PREVIOUSLY CONFIRMED KNOWLEDGE — the owner imported this same data before and already "
            "answered questions about it. Treat every fact below as settled: NEVER ask a clarification "
            "that this document already answers.\n" + prior_doc[:3500])

    results, suggestions, clarifications, descriptions = [], [], [], []
    for logical, make_iter in sheets:
        tfs = [t for t in (transforms or [])
               if str(t.get("sheet") or "") in ("", logical) or len(sheets) == 1]
        appended = logical in existing and mode == "append"
        replaced = logical in existing and mode == "overwrite"
        jlog(job, f"⬇️ {'appending to' if appended else 'loading'} sheet '{logical}'"
                  + (f" with {len(tfs)} column extraction(s)" if tfs else ""))
        if appended:
            phys = existing[logical]
            prev_types = await table_pg_types(phys)
            job["stage"] = f"appending to '{logical}'"
            r = await stream_load_table(phys, make_iter, tfs, job, logical, existing_types=prev_types)
            await dp_exec("UPDATE _ds_tables SET row_count = row_count + %s, updated_at = now()"
                          " WHERE physical_table = %s", [r["rows_inserted"], phys])
            if r.get("ignored_columns"):
                clarifications.append(
                    f"While appending to **{logical}** these new-file columns had no match and were "
                    f"skipped: {', '.join(r['ignored_columns'][:8])}. Tell me if they matter.")
        else:
            if replaced:
                phys = existing[logical]
                await dp_exec(f'DROP TABLE IF EXISTS "{phys}"')
                await dp_exec("DELETE FROM _data_dictionary WHERE table_name = %s", [phys])
            else:
                phys = f"t{secrets.token_hex(3)}_{slugify(logical)[:40]}"
            job["stage"] = f"loading '{logical}' into Postgres"
            r = await stream_load_table(phys, make_iter, tfs, job, logical)
            if replaced:
                await dp_exec("UPDATE _ds_tables SET row_count = %s, updated_at = now()"
                              " WHERE physical_table = %s", [r["rows_inserted"], phys])
            else:
                await dp_exec(
                    "INSERT INTO _ds_tables (datasource_id, logical_name, physical_table, row_count)"
                    " VALUES (%s, %s, %s, %s)",
                    [ds["id"], logical, phys, r["rows_inserted"]])
        r["logical"], r["replaced"], r["appended"] = logical, replaced, appended
        jlog(job, f"✅ '{logical}': {r['rows_inserted']:,} rows")
        try:
            job["stage"] = f"profiling '{logical}' (stats + data dictionary)"
            total = (await dp_query(f"SELECT row_count FROM _ds_tables WHERE physical_table = '{phys}'",
                                    max_rows=1))["rows"]
            profile = await profile_table(phys, r["columns"], prof_notes, language,
                                          total[0][0] if total else None)
            if profile.get("description"):
                descriptions.append(f"**{logical}**: {profile['description']}")
            suggestions += (profile.get("suggested_dashboards") or [])[:2]
            if profile.get("clarification"):
                clarifications.append(profile["clarification"])
        except Exception:
            pass
        results.append(r)

    job["stage"] = "writing the knowledge document"
    # human-curated notes from the previous import of this data carry over
    carried = []
    if prior_doc and "\n## Notes" in prior_doc:
        carried = [ln[2:].strip() for ln in prior_doc[prior_doc.index("\n## Notes"):].split("\n")
                   if ln.startswith("- ")][:8]
    try:
        # Build the document from the data dictionary first. The user's review
        # answers are NOT dumped here as raw "Question — Answer" notes (they read
        # like form confirmations and degrade downstream agent reasoning); they
        # are folded into the prose below.
        await regen_knowledge(ds["id"], domain_terms=domain_terms, extra_notes=carried)
    except Exception:
        pass
    # Integrate the review answers INTO the document as settled knowledge.
    if answers:
        job["stage"] = "folding your answers into the knowledge document"
        try:
            await fold_answers_into_knowledge(ds["id"], ds["name"], language, answers)
        except Exception:
            pass

    summary = "; ".join(
        f"**{r['logical']}** ({r['rows_inserted']:,} rows "
        f"{'appended' if r['appended'] else 'replaced' if r['replaced'] else 'loaded'}, "
        f"{len(r['columns'])} columns)" for r in results)
    vi = language == "vi"
    reply = (f"📥 Đã nạp dữ liệu vào **{ds['name']}**: {summary}." if vi
             else f"📥 Data loaded into **{ds['name']}**: {summary}.")
    if descriptions:
        reply += ("\n\n🔍 Tôi hiểu dữ liệu như sau:\n" if vi else "\n\n🔍 What I understood:\n") + "\n".join(descriptions)
    reply += ("\n\n📖 Tôi đã lưu hiểu biết này vào **tài liệu tri thức** của nguồn dữ liệu — hãy mở để kiểm tra "
              "và đính chính nếu có gì sai trước khi phân tích (bấm nút bên dưới)."
              if vi else
              "\n\n📖 I've captured this understanding in this data source's **knowledge document** — open it to "
              "review and correct anything before we analyze (use the button below).")
    if conf_enabled():
        reply += ("\n\n💡 Bạn cũng có thể bổ sung tri thức từ tài liệu Confluence — chỉ cần đưa tiêu đề trang, "
                  "đường dẫn hoặc page id, tôi sẽ đọc và tích hợp vào tri thức của nguồn dữ liệu này."
                  if vi else
                  "\n\n💡 You can also enrich this knowledge from a Confluence document — just give me the page "
                  "title, link or page id and I'll read it and fold it into this data source's knowledge.")
    # The overall-analysis ("analyze everything") build is ALWAYS offered first,
    # next to the metric-specific ones.
    suggestions = with_overall_suggestion(suggestions, ds["name"], vi)
    if clarifications:
        reply += (("\n\n❓ Trước khi phân tích, hãy giúp tôi làm rõ (trả lời ngay tại đây — "
                   "tôi sẽ ghi vào tri thức của nguồn dữ liệu):\n" if vi
                   else "\n\n❓ Before we analyze, please clarify (answer right here — I'll record "
                        "it in this data source's knowledge):\n")
                  + "\n".join(f"• {q}" for q in clarifications)
                  + ("\n\nBạn cũng có thể bắt đầu xây dashboard ngay với một gợi ý bên dưới — "
                     "tôi sẽ dùng những gì đã biết." if vi else
                     "\n\nYou can also start building right away with a suggestion below — "
                     "I'll work with what I know so far."))
    else:
        reply += ("\n\n✅ Tôi đã hiểu rõ nguồn dữ liệu này. Bước tiếp theo: xây dashboard — bấm một gợi ý "
                  "bên dưới để bắt đầu trong một cuộc hội thoại phân tích mới."
                  if vi else
                  "\n\n✅ I have a solid understanding of this data source. Next step: build a dashboard — "
                  "tap a suggestion below to start in a new analysis conversation.")
    # The import dialogue LIVES in the data source's knowledge conversation.
    # Chips + agent activity are saved as turn meta so the WHOLE outcome is one
    # message (the UI used to append a second, orphan "agent activity" bubble).
    turn_meta = {"dash_suggestions": suggestions[:3],
                 "datasource_id": ds["id"],
                 "activity": (job.get("log") or [])[-40:]}
    if curator_sid:
        await _save_upload_turns(curator_sid, origin, notes, reply, turn_meta)
    if sid:
        await _attach_ds_to_session(sid, ds["id"])
    return {"reply": reply, "tables": results, "suggestions": [],
            "dash_suggestions": suggestions[:3], "open_questions": clarifications[:4],
            "datasource_id": ds["id"], "curator_session_id": curator_sid}


async def _save_upload_turns(sid: str, filename: str, notes: str, reply: str,
                             meta: dict | None = None):
    try:
        user_msg = f"[Added data: {filename}]" + (f" — notes: {notes}" if notes.strip() else "")
        await save_turn(sid, "user", user_msg)
        await save_turn(sid, "assistant", reply, meta)
    except Exception:
        pass


# ---- knowledge documents ----

async def regen_knowledge(dsid: str, domain_terms: list[str] | None = None,
                          extra_notes: list[str] | None = None):
    """Rebuild a data source's knowledge document from the data dictionary,
    preserving the human-curated '## Notes' tail (and appending new notes)."""
    ds_row = (await dp_query(
        f"SELECT name, coalesce(knowledge,'') FROM _datasources WHERE id = '{safe_id(dsid)}'",
        max_rows=1))["rows"]
    if not ds_row:
        return
    ds_name, old_doc = ds_row[0]
    tail = ""
    if "\n## Notes" in old_doc:
        tail = old_doc[old_doc.index("\n## Notes"):]
    old_terms = ""
    if "\n## Domain terms" in old_doc:
        seg = old_doc[old_doc.index("\n## Domain terms"):]
        old_terms = seg.split("\n## ", 2)[1] if seg.count("\n## ") >= 2 else seg.lstrip("\n")

    tables = (await dp_query(
        f"SELECT logical_name, physical_table, row_count FROM _ds_tables"
        f" WHERE datasource_id = '{safe_id(dsid)}' ORDER BY id", max_rows=100))["rows"]
    lines = [f"# Knowledge — {ds_name}",
             f"_Updated {datetime.date.today().isoformat()} — analysis agents read this before every query._"]
    for logical, phys, n in tables:
        d = (await dp_query(
            f"SELECT description, columns_json FROM _data_dictionary WHERE table_name = '{phys}'",
            max_rows=1))["rows"]
        desc, cols = (d[0] if d else ("", {}))
        lines.append(f"\n## Table: {logical} ({(n or 0):,} rows)")
        lines.append(f"_Physical table: `{phys}`_")
        if desc:
            lines.append(desc)
        if cols:
            lines.append("\n| column | type | meaning |\n|---|---|---|")
            for c, info in list(cols.items())[:60]:
                t = info.get("type", "") if isinstance(info, dict) else ""
                m = info.get("desc", "") if isinstance(info, dict) else str(info)
                m = str(m)[:140]
                if isinstance(info, dict) and info.get("enum") and info.get("top"):
                    m += " — values: " + ", ".join(f"`{v}`" for v, _n in info["top"][:24])
                lines.append(f"| {c} | {t} | {m} |")
        try:
            sample = await dp_query(f'SELECT * FROM "{phys}" LIMIT 3', max_rows=3)
            jhints = _json_column_hints(sample)
            for col, paths in jhints.items():
                lines.append(f"\nJSON paths inside `{col}`: " + ", ".join(f"`{p}`" for p in paths[:16]))
        except Exception:
            pass
    terms = [t for t in (domain_terms or []) if t]
    if terms:
        lines.append("\n## Domain terms (keep verbatim, never translate)")
        lines += [f"- `{t}`" for t in terms[:12]]
    elif old_terms:
        lines.append("\n## " + old_terms.strip())
    doc = "\n".join(lines)
    if tail:
        doc += "\n" + tail.strip("\n")
    elif extra_notes:
        doc += "\n\n## Notes\n" + "\n".join(f"- {n}" for n in extra_notes if str(n).strip())
    if tail and extra_notes:
        doc += "\n" + "\n".join(f"- {n}" for n in extra_notes if str(n).strip())
    await dp_exec("UPDATE _datasources SET knowledge = %s WHERE id = %s", [doc[:60000], dsid])


async def fold_answers_into_knowledge(dsid: str, ds_name: str, language: str,
                                      answers: list[str]) -> None:
    """Integrate the user's import-time review answers INTO the knowledge document
    as natural, self-contained statements (column meanings, business rules, metric
    definitions, exclusions, domain terms) — instead of leaving them as raw
    "Question — Answer" notes. Those Q&A-style notes read like form confirmations
    and measurably hurt downstream reasoning (analysis agents are fed only the first
    ~2.5k chars of this document and treat it as authoritative)."""
    qa = [str(a).strip() for a in (answers or []) if str(a).strip()]
    if not qa:
        return
    row = (await dp_query(
        f"SELECT coalesce(knowledge,'') FROM _datasources WHERE id = '{safe_id(dsid)}'",
        max_rows=1))["rows"]
    if not row:
        return
    doc = row[0][0]
    lang = lang_directive(language)
    merged = await llm_json([
        {"role": "system", "content":
         "You are a knowledge-base editor for a data-analysis team. The user just answered the "
         "profiler's clarification questions while importing data. REWRITE the KNOWLEDGE DOCUMENT below "
         "to INTEGRATE the facts from those question/answer pairs as natural, settled statements where "
         "they belong (column meanings, business rules, metric definitions, exclusions, domain terms). "
         "Do NOT keep a 'Question — Answer' wording and do NOT add a Q&A or form-style section — the "
         "answers must read as established knowledge, not as a transcript. Keep everything already "
         "correct, never duplicate, and lose nothing true. Respond with ONE JSON object only, no fences: "
         '{"knowledge_md": "<the FULL revised markdown document>"}. '
         "Write knowledge_md in the SAME language as the existing document.\n\n" + lang
         + f"\n\nKNOWLEDGE DOCUMENT (current) for \"{ds_name}\":\n{doc[:9000] or '(empty)'}"},
        {"role": "user", "content":
         "Integrate these answered questions into the document as knowledge (each line is a question "
         "followed by the user's answer):\n" + "\n".join(f"- {p}" for p in qa)}],
        task="curator", max_tokens=8000) or {}   # full revised doc needs headroom or JSON truncates
    if (merged.get("knowledge_md") or "").strip():
        await dp_exec("UPDATE _datasources SET knowledge = %s WHERE id = %s",
                      [str(merged["knowledge_md"])[:60000], dsid])


@app.get("/api/datasources/{dsid}/knowledge")
async def get_knowledge(dsid: str, user: str = Depends(require_user)):
    await ensure_meta()
    ds = await own_datasource(dsid, user)
    r = await dp_query(f"SELECT coalesce(knowledge,'') FROM _datasources WHERE id = '{ds['id']}'", max_rows=1)
    return {"name": ds["name"], "knowledge": r["rows"][0][0] if r["rows"] else ""}


class KnowledgePut(BaseModel):
    knowledge: str


@app.put("/api/datasources/{dsid}/knowledge")
async def put_knowledge(dsid: str, req: KnowledgePut, user: str = Depends(require_user)):
    await ensure_meta()
    ds = await own_datasource(dsid, user)
    await dp_exec("UPDATE _datasources SET knowledge = %s WHERE id = %s", [req.knowledge[:60000], ds["id"]])
    return {"ok": True}


@app.delete("/api/datasources/{dsid}")
async def delete_datasource(dsid: str, user: str = Depends(require_user)):
    await ensure_meta()
    ds = await own_datasource(dsid, user)
    r = await dp_query(f"SELECT physical_table FROM _ds_tables WHERE datasource_id = '{ds['id']}'",
                       max_rows=200)
    for (phys,) in r["rows"]:
        try:
            await dp_exec(f'DROP TABLE IF EXISTS "{phys}"')
            await dp_exec("DELETE FROM _data_dictionary WHERE table_name = %s", [phys])
        except Exception:
            pass
    await dp_exec("DELETE FROM _ds_tables WHERE datasource_id = %s", [ds["id"]])
    await dp_exec(
        "DELETE FROM _conversations WHERE session_id IN"
        " (SELECT id FROM _sessions WHERE datasource_id = %s AND kind = 'curator')", [ds["id"]])
    await dp_exec("DELETE FROM _sessions WHERE datasource_id = %s AND kind = 'curator'", [ds["id"]])
    await dp_exec("DELETE FROM _datasources WHERE id = %s", [ds["id"]])
    return {"ok": True, "reply": f"🗑️ Data source **{ds['name']}** and its tables were removed."}


# ---- sessions (conversations) ----

class SessionReq(BaseModel):
    title: str = ""
    datasource_ids: list[str] = []


class SessionPatch(BaseModel):
    title: str | None = None
    datasource_ids: list[str] | None = None


async def _project_ds_ids(pid: str) -> set[str]:
    r = await dp_query(f"SELECT id FROM _datasources WHERE project_id = '{safe_id(pid)}'", max_rows=100)
    return {row[0] for row in r["rows"]}


@app.post("/api/projects/{pid}/sessions")
async def create_session(pid: str, req: SessionReq, user: str = Depends(require_user)):
    await ensure_meta()
    proj = await own_project(pid, user)
    valid = await _project_ds_ids(proj["id"])
    chosen = [d for d in req.datasource_ids if d in valid]
    sid = "s" + secrets.token_hex(6)
    title = req.title.strip()[:80] or "New conversation"
    await dp_exec(
        "INSERT INTO _sessions (id, project_id, title, datasource_ids) VALUES (%s, %s, %s, %s::jsonb)",
        [sid, proj["id"], title, json.dumps(chosen)])
    return {"session": {"id": sid, "title": title, "datasource_ids": chosen}}


@app.patch("/api/sessions/{sid}")
async def update_session(sid: str, req: SessionPatch, user: str = Depends(require_user)):
    await ensure_meta()
    sess = await own_session(sid, user)
    title = (req.title or "").strip()[:80] or sess["title"]
    if req.datasource_ids is not None:
        valid = await _project_ds_ids(sess["project_id"])
        ds_ids = [d for d in req.datasource_ids if d in valid]
    else:
        ds_ids = sess["datasource_ids"]
    await dp_exec(
        "UPDATE _sessions SET title = %s, datasource_ids = %s::jsonb, updated_at = now() WHERE id = %s",
        [title, json.dumps(ds_ids), sess["id"]])
    return {"session": {"id": sess["id"], "title": title, "datasource_ids": ds_ids}}


@app.delete("/api/sessions/{sid}")
async def delete_session(sid: str, user: str = Depends(require_user)):
    await ensure_meta()
    sess = await own_session(sid, user)
    await dp_exec("DELETE FROM _conversations WHERE session_id = %s", [sess["id"]])
    await dp_exec("DELETE FROM _sessions WHERE id = %s", [sess["id"]])
    return {"ok": True}


@app.get("/api/sessions/{sid}/messages")
async def session_messages(sid: str, user: str = Depends(require_user)):
    """Full history for UI restore — dashboard cards re-render from meta."""
    await ensure_meta()
    sess = await own_session(sid, user)
    r = await dp_query(
        f"SELECT role, content, meta FROM _conversations WHERE session_id = '{sess['id']}'"
        f" ORDER BY id LIMIT 200", max_rows=200)
    msgs = r["rows"]
    # conversation-memory stats for the UI: the agent reads the last
    # HISTORY_LIMIT turns each time; ~4 chars per token is close enough
    recent = msgs[-HISTORY_LIMIT:]
    return {"session": sess,
            "messages": [{"role": a, "content": b, "meta": c} for a, b, c in msgs],
            "context": {"window": HISTORY_LIMIT, "in_context": len(recent), "total": len(msgs),
                        "approx_tokens": sum(len(b or "") for _a, b, _c in recent) // 4}}


# ---- dashboards ----

@app.delete("/api/dashboards/{uid}")
async def delete_dashboard(uid: str, user: str = Depends(require_user)):
    await ensure_meta()
    safe_uid = re.sub(r"[^a-zA-Z0-9_-]", "", uid)
    if not safe_uid:
        return {"ok": False, "error": "invalid uid"}
    r = await dp_query(
        f"SELECT p.owner FROM _dashboards d JOIN _projects p ON p.id = d.project_id"
        f" WHERE d.uid = '{safe_uid}'")
    if not r["rows"] or r["rows"][0][0] != user:
        return {"ok": False, "error": "dashboard not found in your projects"}
    try:
        await gf_delete_dashboard(safe_uid)
        await dp_exec("DELETE FROM _dashboards WHERE uid = %s", [safe_uid])
        return {"ok": True, "reply": "🗑️ Dashboard deleted from Grafana."}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# SPA fallback: the frontend uses real subpath URLs (/p/<pid>, /p/<pid>/<tab>,
# /p/<pid>/chat/<sid>), so a refresh or deep-link on any of them must serve the
# app shell — the client-side router then restores state from location.pathname.
# Declared LAST so every explicit /api/... and /health route is matched first;
# unknown /api paths still 404 instead of silently returning HTML.
@app.get("/{full_path:path}")
async def spa_fallback(full_path: str):
    if full_path.startswith("api/") or full_path in ("health", "favicon.ico"):
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(Path(__file__).parent / "ui" / "index.html")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT)


