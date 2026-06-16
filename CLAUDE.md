# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A **Data Analyst Agent**: upload Excel/CSV, chat in natural language, get QA-verified
Grafana dashboards and Confluence reports. The natural-language work is done by a team of
role-specialized LLM "agents" orchestrated inside one Python (FastAPI) process.

It ships as **two separately deployed containers** that talk only over HTTPS:

- `analyst/` — the FastAPI backend + self-contained vanilla-JS SPA + the multi-agent LLM pipeline.
- `dataplane/` — one Debian container bundling Postgres + Grafana 11.5.2 + nginx + a `db_api.py`
  SQL-over-HTTP gateway (run together by supervisord).

The hard constraint that shapes the whole design: **AgentBase runtime endpoints proxy HTTP only**
— runtimes cannot speak the Postgres wire protocol to each other. That is why every query and
DDL goes through the db-api gateway (`X-API-Key`), and every Grafana operation goes through
Grafana's HTTP API.

## Read these first

Two architecture docs are kept current and are the real map — read them before non-trivial work
instead of re-deriving structure:

- [analyst/ARCHITECTURE.md](analyst/ARCHITECTURE.md) — module split inside `analyst/`, and a
  **"Where to edit X" table** mapping tasks to the `# ---` banner comments in `app.py` (grep those
  banners to navigate the ~5k-line file).
- [claudedocs/ARCHITECTURE.md](claudedocs/ARCHITECTURE.md) — full system architecture: auth/session
  model, ingestion pipeline, the message-processing pipeline, the multi-agent dashboard build
  pipeline, panel generation, the data model, and the deployment model.

## Module layout (`analyst/`)

Dependency direction is strict: `core ← confluence ← app`, `core ← app`, `prompts ← app`.
**Never import `app` from `core` or `confluence`.**

- [analyst/core.py](analyst/core.py) — cross-cutting primitives: `jlog`, `STYLE_GUIDE` (palette),
  brand-color snapping, `strip_emoji`. `STYLE_GUIDE` is **mutated in place, never reassigned** —
  every importer shares the live palette.
- [analyst/prompts.py](analyst/prompts.py) — all LLM prompt text as pure string constants. New
  prompt text goes here, then is imported into `app.py`.
- [analyst/confluence.py](analyst/confluence.py) — the whole Confluence feature: REST client,
  storage-XHTML builders, and a **dependency-free SVG chart renderer** (charts are redrawn from
  data, not screenshotted).
- [analyst/app.py](analyst/app.py) — everything else: config, jobs, auth, data-plane client, LLM
  layer, the agent team, the `_chat` orchestrator, the doc pipeline, and all HTTP routes.

## Commands

There is no build step, linter config, or automated test suite in the repo. `tests/` holds
**sample data fixtures** (`sample_campaign_data.xlsx`, `sample_ad_spend.csv`), not a test runner.

```bash
# Run the analyst backend locally (uvicorn on PORT, default 8080).
# Requires env vars exported (app.py reads os.environ directly — no dotenv autoload) AND a
# reachable data plane (DATAPLANE_ENDPOINT + DB_API_KEY) and LLM gateway.
cd analyst && python app.py

# Health check — proves which build a pod is actually serving (APP_VERSION is bumped every deploy)
curl https://<endpoint>/health        # -> {"status":"Healthy","version":"vNN"}

# Regenerate the sample fixtures in tests/
python scripts/make_sample_data.py

# Probe which MaaS LLM models are actually enabled/operable on the current key
python scripts/probe_models.py
```

### Build & deploy (GreenNode AgentBase)

Deploy tooling lives in `.claude/skills/agentbase/scripts/` (`runtime.sh` manages agent runtimes,
`cr.sh` the registry, `discovery.sh` lists resources). Run them from the **repo root**. Live
runtime/endpoint IDs are in project memory, not in the repo.

- **Build for amd64**: `docker build --platform linux/amd64 ...`. The Mac default is arm64, which
  causes "exec format error" in the runtime — always pass `--platform linux/amd64`.
- **Never reuse a tag.** Nodes cache images by tag and will re-run a stale cached image; **bump the
  tag** on every build (e.g. `data-analyst:v52` → `:v53`).
- **Bump `APP_VERSION`** ([analyst/app.py](analyst/app.py), near line 227) on every analyst deploy
  so `/health` confirms the live build.
- `runtime.sh update` needs `--flavor runtime-s2-general-2x4` + `--from-cr`. Registry pushes
  sometimes 500 — retry, and re-issue the runtime update after a failed push or the runtime stays
  on the old image. Healthy status is **`ACTIVE`** (not `RUNNING`).
- **Every rollout requires explicit per-build authorization** (a deploy of one specific build does
  not authorize the next). Redeploying the **data plane is safe** — each boot auto-restores the
  latest registry backup before serving.

## Conventions & non-obvious constraints

- **All config is env vars** ([analyst/app.py](analyst/app.py) top). Secrets live only in
  `.env.analyst` / `.env.dataplane` / `.env.confluence` / `.greennode.json` — all gitignored.
  Never put secrets in code or commits. `runtime.sh` reads the `.env.*` files and passes them to
  the runtime at deploy time.
- **Per-task LLM model selection** with same-tier fallback chains (`MODELS`, `FALLBACKS`,
  `TASK_PARAMS`). High-frequency roles (planner/explorer/responder/fixer) stay on the high-quota
  workhorse; quality-defining roles (builder/verifier/designer) use premium models capped at
  ~50 req/day. The layer switches between OpenAI-style `/chat/completions` and Anthropic-style
  `/messages` per model. **Do not point a high-frequency role at a 50-req/day preview model.**
- **The agent never speaks SQL to Postgres directly** — always via `dp_query`/`dp_exec`/`dp_load`/
  `dp_schema`. The db-api `/schema` hides all `_`-prefixed workspace tables from the agents.
- **Confluence storage builders must stay XML well-formed**, and may use only macros that render
  server-side from REST-created pages — **not** `ac:layout` columns and **not** the native `chart`
  macro (both fail via the REST storage API; that is why charts are rendered as SVG attachments).
- **Quality guards are deterministic and run inside the build pipeline** (not left to the LLM):
  empty-panel drop guards (two passes), `histogram` is excluded as a viz type (Grafana buckets it
  client-side so QA can't verify it renders — use SQL-binned barcharts), and the style vocabulary
  is whitelisted so a creative model can't emit an un-renderable panel.
- **Async job model**: chat/upload return a `job_id` immediately and run in an asyncio task (the
  endpoint proxy drops connections after ~50s); the SPA polls `GET /api/jobs/{id}`. The job table
  is process-local — the durable per-turn record is `_request_logs` (`GET /api/sessions/{sid}/trace`).
- The SPA (`analyst/ui/index.html`) is vanilla JS with **no framework and no build step**; markdown
  is rendered by a hand-written parser.
