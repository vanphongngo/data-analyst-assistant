<div align="center">

# 📊 Data Analyst Assistant

### _Talk to your data. Ship insights._

**Upload a spreadsheet, ask in plain language, and get QA-verified Grafana dashboards and
Confluence reports in minutes — no SQL, no warehouse, no setup.**

<br/>

[![Live Demo](https://img.shields.io/badge/▶%20Live%20Demo-Open%20the%20app-7C3AED?style=for-the-badge)](https://endpoint-ca3e638e-67ed-4763-92c4-f0ee39db7e19.agentbase-runtime.aiplatform.vngcloud.vn)

[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-backend-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Grafana](https://img.shields.io/badge/Grafana-11.5-F46800?logo=grafana&logoColor=white)](https://grafana.com/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-storage-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
![Multi-Agent](https://img.shields.io/badge/Multi--Agent-LLM%20pipeline-111111)

<br/>

<a href="https://endpoint-ca3e638e-67ed-4763-92c4-f0ee39db7e19.agentbase-runtime.aiplatform.vngcloud.vn">
  <img src="docs/landing.png" alt="Data Analyst Assistant — upload a file, chat, get a verified dashboard" width="880">
</a>

</div>

> ### 🔗 Live demo
> **[endpoint-ca3e638e-67ed-4763-92c4-f0ee39db7e19.agentbase-runtime.aiplatform.vngcloud.vn](https://endpoint-ca3e638e-67ed-4763-92c4-f0ee39db7e19.agentbase-runtime.aiplatform.vngcloud.vn)**
> Create an account on the landing page, upload a CSV/Excel file, and ask in plain language.

---

You're a business user, PO, or developer with a pile of data to analyze (campaign
tracking, user behaviour, ad spend...). But turning it into insight means writing long,
tangled queries, building every chart by hand, then writing the report from scratch —
slow, error-prone, and always stuck waiting on an analyst or engineer.

Let **Data Analyst Assistant** take that off your plate. Upload a file, ask in plain
language, and a few **minutes** later you've got a clear Grafana dashboard and a polished
Confluence report. No SQL, no warehouse, no setup.

**A whole team of agents works for you:**

- Reads the file you upload, proposes the data structure, and asks the right questions — nothing loads until you confirm
- Co-works with you to build the most accurate knowledge of your data, and remembers it for next time
- Writes the queries, runs the analysis, and surfaces the insights that matter most
- Builds a clear, focused Grafana dashboard
- Produces a tidy Confluence report and refines it with you until it's right

**All you do now:**

- Upload your file (and drop a related Confluence link if you have one)
- Ask in plain language
- Get a ready-built dashboard and report

**What you never touch again:**

- Writing long, confusing queries
- Building every chart and panel by hand
- Writing a report from scratch

→ Insights faster, more reliable — and you don't need to know SQL.

<details>
<summary><b>🇻🇳 Tiếng Việt</b></summary>

### Data Analyst Assistant — Talk to your data. Ship insights.

Bạn là business, PO hay developer, đang có một tập data cần phân tích (campaign tracking,
user behaviour, ad spend...). Nhưng để ra được insight, bạn phải viết query dài loằng
ngoằng, tự build từng chart, rồi ngồi gõ report từ đầu — chậm, dễ sai, và lúc nào cũng
phải chờ analyst hay engineer.

Hãy để **Data Analyst Assistant** lo phần đó cho bạn. Upload file lên, hỏi bằng tiếng
Việt, vài **phút** sau bạn có dashboard Grafana trực quan và report Confluence chuẩn
chỉnh. Không SQL, không kho dữ liệu, không setup.

**Cả một team agent lo cho bạn:**

- Đọc file bạn upload, đề xuất cấu trúc data và hỏi lại để hiểu đúng — không nạp gì cho tới khi bạn xác nhận
- Co-work với bạn để build một knowledge chuẩn nhất về data, và nhớ cho những lần phân tích sau
- Tự viết query, phân tích và rút ra những insight quan trọng nhất
- Build dashboard Grafana trực quan, đúng trọng tâm
- Tạo report Confluence gọn gàng, cùng bạn chỉnh sửa tới khi ưng

**Việc của bạn giờ chỉ còn:**

- Upload file (và đưa link Confluence liên quan nếu có)
- Yêu cầu phân tích bằng ngôn ngữ tự nhiên
- Nhận dashboard và report đã build chuẩn chỉnh

→ Insight nhanh hơn, đáng tin hơn — và bạn không cần biết SQL.

</details>

---

## How it works

A turn flows through a team of **role-specialized LLM agents** orchestrated inside one
Python process. The defining quality bar: **dashboards are verified against live Grafana
renders before they ship — an empty panel is never published.**

| Agent | Job |
|---|---|
| **Data architect** | Reads the uploaded file, proposes the table structure, asks clarifying questions before anything is loaded. |
| **Profiler / Curator** | Builds and maintains the *knowledge document* for each data source; remembers confirmed facts across sessions. |
| **Planner** (2-tier) | A fast triage pass for simple turns; escalates non-trivial requests to a deep reasoning model that returns an ordered action plan. |
| **Explorer** | A ReAct SQL loop that probes the data (ranges, distinct values, joins) before any chart is designed. |
| **Builder** | Turns the requirement + findings into a panel spec (viz type, SQL, units, filters, insights). |
| **Validator / Fixer** | Runs every panel's SQL against the live DB and repairs failures from the error message. |
| **QA Verifier** | Reviews each panel's *real rendered output* from Grafana vs. the requirement; loops the build until approved (or flags a question only the data owner can answer). |
| **Designer** | Art-directs the dashboard: hero header, themed sections, per-panel colors from the org palette. |
| **Responder** | Writes every user-facing reply in the project language, grounded in concrete results. |
| **Doc drafter / reviewer** | Produces and refines the Confluence report (charts redrawn as SVG, not screenshotted). |

---

## ✨ Highlights

- 🔬 **QA-verified dashboards** — every panel is rendered through Grafana's own query API and reviewed against the requirement. **An empty or broken panel is never shipped.**
- 🛡️ **Quality enforced in code, not prompts** — empty-panel drop guards (two passes), live SQL validation + auto-repair, and a whitelisted styling vocabulary all run inside the build pipeline, so a creative model can't emit an un-renderable panel.
- 🧠 **Two-tier planner** — a fast triage pass handles simple turns cheaply; non-trivial requests escalate to a deep reasoning model that returns an ordered action plan.
- 🗣️ **Natural language, bilingual** — ask in English or Tiếng Việt; replies stay in your project's language.
- ♻️ **Remembers your data** — each source gets a curated *knowledge document* that persists across sessions, so the agents never re-ask an answered question.
- 📝 **Confluence reports** — polished, with charts **redrawn as crisp SVG** (not screenshots).
- 🔌 **No SQL, no warehouse, no setup** — upload a file and chat; the platform handles ingestion, modelling, and rendering.
- ⚙️ **Resilient by design** — per-task model selection with same-tier fallbacks, retrying cross-service calls, and a registry-backed data plane that auto-restores on every boot.

---

## Architecture

Two **separately deployed containers** that communicate only over HTTPS — because the
hosting platform's endpoint proxy forwards HTTP only (it cannot tunnel the Postgres wire
protocol). That single constraint shapes the whole design: every query and DDL goes
through a SQL-over-HTTP gateway, and every Grafana operation goes through Grafana's HTTP
API.

```mermaid
graph TD
    subgraph Browser
        SPA["Single-Page Frontend<br/>analyst/ui/index.html<br/>vanilla JS, no framework"]
    end

    subgraph "Analyst container"
        API["FastAPI backend<br/>analyst/app.py"]
        JOBS["Async job table<br/>UI polls /api/jobs/{id}"]
        AGENTS["Multi-agent LLM team<br/>planner · explorer · builder ·<br/>validator/fixer · QA verifier ·<br/>designer · responder · profiler ·<br/>curator · doc drafter/reviewer"]
        CONF["confluence.py<br/>wiki I/O + SVG chart renderer"]
        CORE["core.py<br/>STYLE_GUIDE, color snapping, jlog"]
    end

    subgraph "LLM Gateway"
        LLM["/chat/completions + /messages<br/>per-task model selection + fallbacks"]
    end

    subgraph "Data Plane container"
        NGINX["nginx<br/>/ → Grafana, /dbapi/ → db-api,<br/>static /health"]
        DBAPI["db-api: SQL-over-HTTP<br/>dataplane/db_api.py (X-API-Key)"]
        GF["Grafana 11.5.2<br/>dashboards + /api/ds/query"]
        PG[("PostgreSQL<br/>analytics DB + Grafana DB")]
    end

    subgraph "Atlassian Cloud (optional)"
        WIKI["Confluence REST v2 + CQL<br/>read pages, create/update reports"]
    end

    SPA -->|"Bearer token, /api/* JSON"| API
    SPA -.->|"poll job_id"| JOBS
    SPA -.->|"iframe embed /d & /d-solo"| GF
    API --> JOBS
    API --> AGENTS
    AGENTS --> LLM
    API -->|"dp_request → /dbapi/ (X-API-Key)"| NGINX
    API -->|"save dashboard / ds query (admin auth)"| NGINX
    NGINX --> DBAPI
    NGINX --> GF
    DBAPI --> PG
    GF --> PG
    API --> CONF
    CONF --> WIKI
    AGENTS --> CORE
```

### Components

| Component | File(s) | Role |
|---|---|---|
| **Frontend SPA** | `analyst/ui/index.html` | Self-contained vanilla-JS app: login, project navigation, chat with live job polling, chunked upload + structure review, dashboard/report cards, Grafana panel embeds. No build step, no framework. |
| **FastAPI backend** | `analyst/app.py` | The single entrypoint: auth, projects/sessions/datasources REST, chunked streaming upload, the chat orchestrator (`_chat`), and every LLM agent function. |
| **Prompts** | `analyst/prompts.py` | All LLM prompt text as pure string constants. |
| **Confluence module** | `analyst/confluence.py` | REST client + storage-XHTML builders + a **dependency-free SVG chart renderer** (charts are redrawn from data, not screenshotted). |
| **Shared core** | `analyst/core.py` | `STYLE_GUIDE` palette, brand-color snapping, emoji stripping, `jlog` activity logging. |
| **db-api** | `dataplane/db_api.py` | SQL-over-HTTP gateway: `/query` (read-only), `/exec`, `/load` (bulk insert), `/schema`. Guarded by `X-API-Key`; hides all `_`-prefixed workspace tables from the agents. |
| **Postgres** | data-plane container | Analytics tables, workspace metadata (`_*` tables), and Grafana's own database. |
| **Grafana** | data-plane container | Renders dashboards; its `/api/ds/query` is used by QA to verify every panel exactly as the live view does. |
| **nginx** | data-plane container | Single HTTP front door: `/ → Grafana`, `/dbapi/ → db-api`, static `/health`. |

### The multi-agent dashboard build pipeline

The heart of the system. Several agents collaborate, and the result is verified against
live Grafana renders before publishing.

```mermaid
flowchart TD
    START["create / update dashboard"] --> EXP["EXPLORER<br/>ReAct SQL loop — probe the data"]
    EXP --> LOOP{"QA round &lt; max (3)?"}
    LOOP -->|build| BUILD["BUILDER<br/>panels + filters + insights"]
    BUILD --> VAL["VALIDATOR + FIXER<br/>run each SQL on live DB, repair on failure"]
    VAL --> ALLFAIL{"every panel failed?"}
    ALLFAIL -->|yes| FEED1["feed SQL errors back → rebuild"] --> LOOP
    ALLFAIL -->|no| REND["RENDER<br/>each panel via Grafana /api/ds/query<br/>→ deterministic QA facts + red flags"]
    REND --> QA["QA VERIFIER (LLM)<br/>rendered output vs requirement"]
    QA --> VERDICT{"approved? needs human? last round?"}
    VERDICT -->|no, retry| FEED2["feed QA revision instructions back"] --> LOOP
    VERDICT -->|yes / human / budget| DROP1["EMPTY-DROP GUARD #1<br/>drop panels with 0 rows / all-NULL / errored"]
    DROP1 --> DESIGN["DESIGNER<br/>header, sections, per-panel styles"]
    DESIGN --> RANGE["compute ship time-range<br/>(actual data span)"]
    RANGE --> DROP2["EMPTY-DROP GUARD #2<br/>re-render at ship window, drop any empty there"]
    DROP2 --> SAVE["build Grafana JSON → save dashboard<br/>+ persist spec for re-edit"]
    SAVE --> REPLY["RESPONDER summary + QA card + suggestions"]
```

**Why this matters:** quality guards are **deterministic and run inside the pipeline**, not
left to the LLM. Empty panels are dropped in two passes (wide-open, then at the live time
window), the `histogram` viz is excluded (Grafana buckets it client-side so QA can't verify
it renders — distributions are SQL-binned barcharts instead), and the styling vocabulary is
whitelisted so a creative model can never emit an un-renderable panel.

### Deployment model

```mermaid
graph TD
    SRC["analyst/ + Dockerfile<br/>python:3.13-slim"] --> IMG1["analyst image"]
    SRC2["dataplane/ + Dockerfile<br/>debian + Postgres + Grafana + nginx + db-api"] --> IMG2["data-plane image"]
    IMG1 --> CR["Container Registry"]
    IMG2 --> CR
    CR --> RT1["Analyst runtime<br/>SPA + /api/*, /health → APP_VERSION"]
    CR --> RT2["Data-plane runtime<br/>nginx :8080 → Grafana + db-api"]
    RT1 -->|"HTTPS only (DATAPLANE_ENDPOINT)"| RT2
    RT2 -->|"backup loop: pg_dump → push 'latest'"| CR
    CR -->|"boot: restore latest BEFORE serving"| RT2
```

The data plane is **registry-backed**: each boot auto-restores the latest `pg_dump` backup
before serving, so redeploying it is safe. The analyst backend tolerates the data plane
being replaced beneath it (schema re-verified on a timer; all cross-service calls retry).

> 📖 Full detail lives in **[claudedocs/ARCHITECTURE.md](claudedocs/ARCHITECTURE.md)**
> (system architecture: auth/session model, ingestion, message pipeline, panel generation,
> data model, deployment) and **[analyst/ARCHITECTURE.md](analyst/ARCHITECTURE.md)**
> (module split inside `analyst/` + a "where to edit X" map).

---

## Repository layout

```
analyst/        FastAPI backend + vanilla-JS SPA + the multi-agent LLM pipeline
  app.py          config, jobs, auth, data-plane client, agent team, _chat orchestrator, routes
  prompts.py      all LLM prompt text
  confluence.py   Confluence client + SVG chart renderer
  core.py         STYLE_GUIDE palette, color snapping, logging
  ui/index.html   the SPA
dataplane/      one container: Postgres + Grafana + nginx + db-api (supervisord)
demo/           Playwright demo scripts (endpoints are env-overridable placeholders)
scripts/        sample-data generator, model prober
tests/          sample data fixtures (Excel/CSV)
claudedocs/     full architecture documentation
```

> Module dependency direction is strict: `core ← confluence ← app`, `core ← app`,
> `prompts ← app`. Never import `app` from `core` or `confluence`.

---

## Running locally

There is no build step or framework — the backend is plain FastAPI and the SPA is a single
HTML file.

```bash
# Run the analyst backend (uvicorn on PORT, default 8080).
# Requires env vars exported AND a reachable data plane + LLM gateway.
cd analyst && python app.py

# Health check — proves which build is live (APP_VERSION bumps every deploy)
curl https://<endpoint>/health        # -> {"status":"Healthy","version":"vNN"}

# Regenerate the sample fixtures in tests/
python scripts/make_sample_data.py

# Probe which LLM models are enabled on the current key
python scripts/probe_models.py
```

### Configuration

All config is via environment variables (read at the top of `analyst/app.py`). Secrets are
**never** committed — they live only in gitignored `.env.*` files. Key variables:

| Variable | Purpose |
|---|---|
| `DATAPLANE_ENDPOINT`, `DB_API_KEY` | Reach the data-plane db-api gateway (`X-API-Key`). |
| `GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD` | Grafana HTTP API auth (dashboard save, ds query). |
| `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL_*` | LLM gateway + per-task model selection. |
| `APP_USERS`, `APP_AUTH_SECRET` | Built-in accounts + HMAC bearer-token signing. |
| `CONFLUENCE_*` | Optional — Confluence reporting. |

---

## Notes

- **Quality is enforced in code, not prompts.** Empty-panel drop guards, SQL validation,
  and a whitelisted style vocabulary all run inside the build pipeline.
- **The agent never speaks SQL to Postgres directly** — always through the db-api gateway.
- **Confluence charts are redrawn as SVG attachments**, not screenshotted, so reports stay
  crisp and the storage XHTML stays well-formed.
- **Async job model:** chat/upload return a `job_id` immediately and run in a background
  task; the SPA polls `GET /api/jobs/{id}` (the endpoint proxy drops long connections).
