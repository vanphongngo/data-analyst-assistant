# Data Analyst Agent — Architecture

> **Audience:** an engineer who needs to understand, operate, and extend this system.
> **Scope:** the `analyst/` FastAPI application (backend `APP_VERSION = "v52"`, `analyst/app.py:227`),
> its single-page frontend, the multi-agent LLM pipeline, the `dataplane/` companion
> (Postgres + Grafana + db-api), the Confluence reporting module, and the GreenNode
> AgentBase deployment model.

The product lets a user **upload Excel/CSV, chat in natural language, and receive
QA-verified Grafana dashboards and Confluence reports**. The natural-language work is
done by a team of role-specialized LLM "agents" orchestrated inside one Python process.

---

## Table of Contents

1. [Overview & Components](#1-overview--components)
2. [Request / Auth / Session Model](#2-request--auth--session-model)
3. [Data Ingestion](#3-data-ingestion-excelcsv--tables--knowledge)
4. [The Message-Processing Pipeline](#4-the-message-processing-pipeline)
5. [The Multi-Agent Dashboard Build Pipeline](#5-the-multi-agent-dashboard-build-pipeline)
6. [Panel / Visualization Generation](#6-panel--visualization-generation)
7. [Data Model](#7-data-model)
8. [Deployment Model (GreenNode AgentBase)](#8-deployment-model-greennode-agentbase)

---

## 1. Overview & Components

The system is two **separately deployed containers** that communicate only over HTTPS,
because the AgentBase endpoint proxy forwards HTTP only (it cannot tunnel the Postgres
wire protocol). See `analyst/app.py:25-27` and `dataplane/db_api.py:1-7`.

```mermaid
graph TD
    subgraph Browser
        SPA["Single-Page Frontend<br/>analyst/ui/index.html<br/>vanilla JS, no framework"]
    end

    subgraph "Analyst Runtime (Custom Agent container)"
        API["FastAPI backend<br/>analyst/app.py (APP_VERSION v52)"]
        JOBS["In-memory async job table<br/>JOBS dict — UI polls /api/jobs/{id}"]
        AGENTS["Multi-agent LLM team<br/>planner · explorer · builder ·<br/>validator/fixer · QA verifier · designer ·<br/>responder · profiler · curator · doc drafter/reviewer"]
        CONF["confluence.py<br/>wiki I/O + SVG chart renderer"]
        CORE["core.py<br/>STYLE_GUIDE, color snapping, jlog"]
    end

    subgraph "MaaS LLM Gateway (VNG Cloud)"
        LLM["/chat/completions + /messages<br/>per-task model selection + fallbacks"]
    end

    subgraph "Data Plane Runtime (one container)"
        DBAPI["db-api: SQL-over-HTTP<br/>dataplane/db_api.py<br/>(X-API-Key)"]
        PG[("PostgreSQL<br/>analytics DB + Grafana DB")]
        GF["Grafana 11.5.2<br/>dashboards + /api/ds/query"]
        NGINX["nginx<br/>/ → Grafana, /dbapi/ → db-api,<br/>/health static"]
    end

    subgraph "Atlassian Cloud (optional)"
        WIKI["Confluence REST v2 + CQL<br/>read pages, create/update reports"]
    end

    SPA -->|"Bearer token<br/>/api/* JSON"| API
    SPA -.->|"poll job_id"| JOBS
    SPA -.->|"iframe embed<br/>/d & /d-solo"| GF
    API --> JOBS
    API --> AGENTS
    AGENTS --> LLM
    API -->|"dp_request → /dbapi/<br/>X-API-Key"| NGINX
    API -->|"gf_save_dashboard<br/>/api/ds/query (admin auth)"| NGINX
    NGINX --> DBAPI
    NGINX --> GF
    DBAPI --> PG
    GF --> PG
    API --> CONF
    CONF --> WIKI
    AGENTS --> CORE
```

**Component responsibilities**

| Component | File(s) | Role |
|---|---|---|
| Frontend SPA | `analyst/ui/index.html` | Self-contained vanilla-JS app: login, project/workspace navigation, chat with live job polling, chunked upload + structure review, dashboard/report cards, Grafana panel embeds. No build step, no framework; markdown is rendered by a hand-written parser. |
| FastAPI backend | `analyst/app.py` (5264 lines) | The single entrypoint. Auth, projects/sessions/datasources REST, chunked upload + streaming import, the chat orchestrator (`_chat`), and every LLM agent function. Served by uvicorn on `PORT` (default 8080, `app.py:73`). |
| LLM agent team | functions in `app.py` + prompts in `analyst/prompts.py` | Role-specialized LLM calls, each pinned to a model tier with a fallback chain (`MODELS`, `FALLBACKS`, `app.py:101-154`). |
| Confluence module | `analyst/confluence.py` | Read/write REST client + storage-XHTML builders + a **dependency-free SVG chart renderer** that redraws panels as images (not screenshots). |
| Shared core | `analyst/core.py` | `STYLE_GUIDE` palette, brand-color snapping, emoji stripping, `jlog` activity logging, `_nice_max`. |
| db-api | `dataplane/db_api.py` | SQL-over-HTTP gateway: `/query` (READ ONLY transaction), `/exec`, `/load` (bulk insert), `/schema`. Guarded by `X-API-Key`. |
| Postgres | data-plane container | Holds the analytics tables, all workspace metadata (`_*` tables), and Grafana's own database. |
| Grafana | data-plane container | Renders dashboards; its `/api/ds/query` endpoint is used by QA to render every panel exactly as the live view does. Anonymous Viewer access is enabled for embedding (`dataplane/Dockerfile`). |
| nginx | data-plane container | Single HTTP front door: `/ → Grafana:3000`, `/dbapi/ → db-api:9000`, static `/health` (`dataplane/nginx.conf`). |

The backend never speaks SQL to Postgres directly; every query and DDL passes through
db-api (`dp_query`/`dp_exec`/`dp_load`/`dp_schema`, `app.py:356-369`), and every Grafana
operation goes through Grafana's HTTP API (`gf_save_dashboard` / `gf_ds_query`,
`app.py:1074-1112`). All outbound calls use `http_call`, a retry wrapper with exponential
backoff on transport errors / 429 / 5xx (`app.py:321-341`).

---

## 2. Request / Auth / Session Model

### Authentication — stateless HMAC bearer tokens

Accounts come from two sources: a fixed list parsed from the `APP_USERS` env var
(`"user:pass,user:pass"`, validated at `app.py:78-83`), and **self-service accounts**
created via `POST /api/signup`, which validates the username/password, PBKDF2-hashes the
password (`_hash_pw`, 200k iterations), stores it in the `_users` table, and caches it in
the in-memory `DB_USERS` map (reloaded from `_users` on boot in `ensure_meta`). On
`POST /api/login` an env-account password is compared with `hmac.compare_digest` and a
DB-account password is verified against its PBKDF2 hash (`_verify_pw`); either way a token
is minted by `make_token` (`app.py:272-274`):

```
token = "<username>.<expiry_epoch>.<sig>"      where sig = HMAC-SHA256(APP_AUTH_SECRET, "<username>.<expiry>")[:32]
```

`token_user` (`app.py:277-286`) reverses it: it recomputes the signature with
`hmac.compare_digest`, checks the expiry (`TOKEN_TTL = 7 days`), and confirms the
username still exists in `APP_USERS` or `DB_USERS`. Because the token is self-validating
there is **no server-side session store** to lose on restart. The `require_user` FastAPI dependency
(`app.py:289-293`) extracts the `Authorization: Bearer …` header and 401s on failure;
nearly every endpoint depends on it.

The frontend stores the token in `localStorage.da_token` and attaches it to every
`fetch` as a Bearer header; a 401 triggers client-side logout.

### Async jobs — the polling model

The AgentBase endpoint proxy drops a connection after ~50s, but deep exploration can take
60–90s. So chat and upload **do not block**: the endpoint creates an in-memory job and
returns a `job_id` immediately (`new_job`/`run_as_job`, `app.py:237-258`). The work runs
in an `asyncio` task that writes its result into the `JOBS` dict; the SPA polls
`GET /api/jobs/{jid}` (`app.py:309-316`) every ~2.5s, reading `stage` (a one-line status)
and `log` (the live activity feed produced by `jlog`) until `status == "done"`. Jobs are
owner-checked and garbage-collected after 30 minutes. **The job table is process-local**:
a pod restart loses in-flight jobs (the durable per-turn record is `_request_logs`, §7).

### Workspace hierarchy

```
user (env account)
  └─ project            (owns a language focus: auto | en | vi)
       ├─ datasource    (an imported file or pasted rows; holds a knowledge document)
       │     └─ table   (one per Excel sheet / CSV; physical Postgres table)
       ├─ session       (a conversation; kind = "analysis" | "curator")
       ├─ dashboard     (Grafana dashboard + stored spec)
       └─ document      (a Confluence report created from the project)
```

Projects never share data sources or context (`app.py:838-841`). Ownership is enforced at
every entry point by `own_project` / `own_session` / `own_datasource`
(`app.py:981-1013`), which join back to `_projects.owner` and 404 if the caller is not the
owner. IDs are validated against `^[a-zA-Z0-9_-]{1,64}$` by `safe_id` (`app.py:974-978`)
before being interpolated into SQL.

Conversation memory lives in Postgres (`_conversations`), loaded by `load_history`
(last `HISTORY_LIMIT = 20` turns, `app.py:1031-1037`) and appended by `save_turn`
(`app.py:1040-1044`), so context survives both turns and pod restarts. A session that
never explicitly selected data sources auto-adopts *all* of the project's sources on its
first chat turn (`app.py:3479-3488`).

---

## 3. Data Ingestion (Excel/CSV → tables → knowledge)

Large files cannot arrive as one request (the proxy 413s big bodies) and cannot be held
in RAM (the runtime is memory-bounded). Ingestion is therefore **chunked, two-staged, and
streaming**. Limits: 2 GB/file, 5 GB total in-flight, 16 MB/chunk (`app.py:202-209`).

```mermaid
flowchart TD
    A["User drags/drops a file"] --> B["POST /api/projects/{pid}/uploads<br/>begin_upload — reserve a temp file<br/>app.py:4555"]
    B --> C["POST /api/uploads/{uid}/chunk × N<br/>append bytes to disk<br/>app.py:4574"]
    C --> D["POST /api/uploads/{uid}/analyze (job)<br/>_analyze_upload<br/>app.py:4637"]
    D --> D1["file_sheets: split workbook into sheets<br/>parse FIRST chunk in a worker thread"]
    D1 --> D2["per column: pg_type, null %, sample,<br/>enum value list, JSON key paths<br/>(_merged_json_paths)"]
    D2 --> D3["DATA ARCHITECT agent (STRUCTURE_RULES)<br/>proposes JSON→column extractions,<br/>asks questions, lists domain terms"]
    D3 --> E["UI structure-review modal<br/>user adjusts/approves transforms,<br/>answers questions, resolves conflicts"]
    E --> F["POST /api/uploads/{uid}/import (job)<br/>run_import<br/>app.py:4853"]
    F --> F1["stream_load_table per sheet<br/>chunked parse → /dbapi/load<br/>app.py:2644"]
    F1 --> F2["PROFILER agent (profile_table)<br/>real stats + LLM data dictionary<br/>app.py:2809"]
    F2 --> F3["regen_knowledge<br/>rebuild the knowledge markdown<br/>app.py:5048"]
    F3 --> G["reply + dashboard suggestions<br/>saved to the data source's<br/>curator conversation"]
```

### Stage 1 — analyze (structure proposal)

`_analyze_upload` (`app.py:4637-4721`) samples up to 2000 rows of each sheet's first
chunk **in a worker thread** (so the liveness probe stays green on a large file),
slugifies columns, coerces datetimes, and for each column computes its inferred Postgres
type, null rate, sample values, and — when ≤16 distinct values — the full enum value list.
It detects text columns that actually hold JSON (`_merged_json_paths`/`_json_paths`,
`app.py:2279-2313`, which flatten dotted paths including `rewards[0].rewardAmount`).
The **data architect agent** (`STRUCTURE_RULES`, `prompts.py:302`) then recommends which
buried JSON values to extract into real columns, asks targeted questions, and lists
domain terms to keep verbatim. The result (`needs_review: true` + a `proposal`) drives a
review modal in the UI; nothing is loaded yet.

### Stage 2 — import (streaming load + profiling)

`import_uploaded` → `run_import` (`app.py:4736`, `4853-5033`):

- Each sheet becomes one table. New tables get a generated physical name
  `t<hex>_<slug>` (`app.py:4939`); a sheet-name conflict requires an explicit `mode`:
  `overwrite` (drop + reload the **same** physical table, so existing dashboards keep
  working) or `append` (rows added, columns aligned).
- `stream_load_table` (`app.py:2644`) parses the file in `CSV_CHUNK_ROWS`-sized chunks,
  applies the approved transforms, and bulk-loads each batch via `dp_load` keeping each
  request body under the nginx 64 MB cap.
- **Re-import carryover:** if the same owner imported a same-named data source before,
  its curated knowledge is fed to the profiler as "PREVIOUSLY CONFIRMED KNOWLEDGE" so the
  profiler never re-asks an answered question (`app.py:4890-4912`).
- For each loaded table, the **PROFILER agent** (`profile_table`, `app.py:2809-2834`)
  computes real stats — distinct counts, ranges, and exact enum value sets via
  `compute_column_stats` (`app.py:2749-2796`, sampled above `PROFILE_SAMPLE_ROWS` for huge
  tables) — and the LLM writes a description, per-column meanings, and dashboard
  suggestions. The result is upserted into `_data_dictionary` (`_dict_upsert`,
  `app.py:2799-2806`).
- Users' structure-review answers are persisted as dictionary notes
  (`add_dictionary_note`, `app.py:2837-2864`).

### Knowledge document generation

`regen_knowledge` (`app.py:5048-5109`) rebuilds a data source's **knowledge markdown**
deterministically from `_ds_tables` + `_data_dictionary`: a per-table column table
(name / type / meaning, with enum value lists), discovered JSON paths, a "Domain terms"
section, and a human-curated "## Notes" tail that is **preserved across regenerations**.
This knowledge document is authoritative: in every later chat turn it is appended to the
schema prompt and the agents are told to **trust it over inference**
(`app.py:3519-3532`). A dedicated **curator** conversation (`_curator_chat`,
`app.py:3211`) lets the data owner correct knowledge, restructure tables (extract JSON
into real columns via `ALTER TABLE … ADD COLUMN` + `UPDATE`), and import facts from a
Confluence page.

---

## 4. The Message-Processing Pipeline

Everything a user types in an analysis conversation enters at `POST /api/chat`
(`chat`, `app.py:3432-3438`), which validates the session, creates a job, and runs the
orchestrator `_chat` (`app.py:3459-4369`) in the background. Curator (knowledge)
conversations branch to `_curator_chat` instead (`app.py:3466`).

```mermaid
sequenceDiagram
    actor U as User
    participant FE as Frontend SPA
    participant API as POST /api/chat
    participant JOB as Async Job (_chat)
    participant PL as PLANNER (cascade)
    participant ACT as Action handler
    participant RS as RESPONDER
    participant DP as db-api / Grafana / Confluence
    participant DB as Postgres

    U->>FE: type a message (+ @mentions)
    FE->>API: {message, session_id, mentions}
    API->>DB: own_session / save_turn(user)
    API-->>FE: {job_id}
    FE->>JOB: poll GET /api/jobs/{id} (stage + log)
    JOB->>DB: load_history, schema_context, knowledge, dashboards
    JOB->>PL: fast triage planner (workhorse model)
    alt non-trivial / multi-intent / unsure
        PL->>PL: should_escalate_plan → deep planner (premium)
    end
    PL-->>JOB: {actions:[…], notes, confluence_query, …}
    opt confluence_query set
        JOB->>DP: conf_doc_context (read wiki page)
    end
    loop for each planned action (in order)
        JOB->>ACT: _run_action(action)
        ACT->>DP: SQL / explorer / build / report
        ACT->>RS: respond(history, brief, lang)
        RS-->>ACT: natural-language reply
    end
    JOB->>DB: save_turn(assistant) + log_request
    JOB-->>FE: result {reply, cards, qa_report, …}
    FE->>DP: embed live Grafana panels (iframe /d, /d-solo)
    FE-->>U: render reply + dashboard/report cards
```

### Step-by-step inside `_chat`

1. **Context assembly** (`app.py:3469-3568`). Load history; resolve the session's data
   sources (auto-select all if none chosen; fold in any `@`-mentioned sources); build the
   schema prompt via `schema_context` (`app.py:2886-2915`), which fetches the live schema
   filtered to the selected sources, 3-row samples, and lazily profiles any unprofiled
   table (`ensure_profiles`, `app.py:2867`). Append the curated knowledge, the project's
   existing dashboards, and any `@`-mentioned dashboard spec or Confluence report.

2. **PLANNER — a two-tier cascade** (`app.py:3606-3631`). The system prompt is
   `PLANNER_RULES` (`prompts.py:70`) plus the schema, the existing-dashboards context, and
   `_PLANNER_CONFLUENCE_NOTE` when Confluence is configured.
   - The **fast triage planner** (workhorse model) runs first with `_PLANNER_TRIAGE_NOTE`.
     It handles only easy, single, confident turns (chat / answer / remember / clarify)
     and is told to escalate everything else.
   - `should_escalate_plan` (`app.py:2183-2197`) escalates when the plan is unparseable,
     explicitly `{"escalate": true}`, multi-action (0 or >1), `"confident": false`, or its
     single action is non-trivial.
   - On escalation the **deep planner** (premium reasoning model) re-plans with
     `_PLANNER_DEEP_NOTE`. Both passes are logged into the trace.

   The planner returns an **ordered list of actions** (`plan_actions` normalizes both the
   `{"actions":[…]}` and legacy flat shapes, `app.py:2160-2175`). It also may return
   top-level `notes` (facts about the data → stored in the dictionary, `app.py:3661-3676`),
   a `confluence_query` (a wiki page read once and shared with every action this turn,
   `app.py:3648-3658`), and a `reply_hint`. A turn never dead-ends: an empty plan degrades
   to a clarifying chat reply (`app.py:3636-3641`).

3. **The planner action set.** Each action object carries an `"action"` plus the fields it
   needs. The full vocabulary (`prompts.py:84-116`, dispatched in `_run_action`,
   `app.py:3683`):

   | Action | Handler location | What it does |
   |---|---|---|
   | `chat` / `chitchat` | `app.py:3707` | Greetings, capability/how-to questions. Answered by the responder grounded in `PRODUCT_GUIDE` + the real data inventory. |
   | `clarify` | `app.py:3707` | Asks the user questions before acting (woven into a natural reply). |
   | `remember` | `app.py:3688` | The user stated a fact about the data; it is recorded in the dictionary (`notes`), then acknowledged. No analysis. |
   | `answer` | `app.py:3734` | One simple SQL lookup. The SQL is validated/repaired by `validate_sql`, run, and the responder states the number. |
   | `analyze` | `app.py:3762` | Deeper question with no dashboard: runs the **explorer** (ReAct SQL loop), optionally returns a result table, and the responder writes up the findings. |
   | `create_dashboard` / `update_dashboard` | `app.py:3966` | Builds or edits a dashboard via the full multi-agent build pipeline (§5). `dashboard_scope` (`showcase`/`standard`) and `design_request` modulate it. |
   | `confluence_knowledge` | `app.py:3802` | Reads a wiki page and folds durable facts into a data source's knowledge. |
   | `create_document` | `app.py:3850` | Writes a new Confluence report from a dashboard (or a prose analysis) via the doc pipeline. |
   | `update_document` | `app.py:3905` | Edits an existing Confluence report. |

4. **Run actions in order, compose one turn** (`app.py:4317-4369`). Usually a single
   action runs. For a genuinely multi-intent message the planner returns several and they
   run **in dependency order** (a dashboard build precedes a report that embeds it). Each
   action returns its own `reply`; the parts are concatenated into one assistant message.
   A failed action degrades to an apologetic reply rather than aborting the turn.

5. **RESPONDER** (`respond`, `app.py:3195-3203`). Every user-facing reply is written by a
   single conversational agent (`RESPONDER_RULES`, `prompts.py:351`) from the full history
   plus a per-action "brief" of concrete results. It writes naturally, in the project
   language, plain markdown only, and is explicitly told **not** to claim a panel "renders
   beautifully" (it verified queries, not pixels — `app.py:4241-4244`). `scrub_reply`
   strips any hallucinated HTML tags (`app.py:3185-3192`).

6. **Persist** (`app.py:4347-4368`). The assistant turn is saved via `save_turn`, with
   card-bearing keys (`dashboard_uid`, `verification`, `qa_report`, `document`, …) mirrored
   into the turn's `meta` so the UI re-renders cards on history reload. A full per-turn
   trace — planner model, raw planner output, parsed plan, actions, reply, latency, and the
   activity feed — is written to `_request_logs` via `log_request` (`app.py:1047`), readable
   through `GET /api/sessions/{sid}/trace` (`app.py:3441`).

---

## 5. The Multi-Agent Dashboard Build Pipeline

A `create_dashboard` / `update_dashboard` action runs the heart of the system
(`app.py:3966-4315`). Several role-specialized agents collaborate, and the result is
**verified against live Grafana renders** before publishing. Empty panels are never
shipped.

```mermaid
flowchart TD
    START["create/update_dashboard action"] --> SCOPE{"scope?<br/>showcase vs standard<br/>app.py:3976"}
    SCOPE --> EXP["EXPLORER (ReAct SQL loop)<br/>run_explorer — up to 8 (12 showcase) queries<br/>app.py:3011 / 3987"]
    EXP --> LOOP{"QA round &lt; QA_MAX_ROUNDS (3)?"}

    LOOP -->|build| BUILD["BUILDER<br/>run_builder → panels + filters + insights<br/>app.py:3066 / 4011"]
    BUILD --> FILT["prepare_filters<br/>validate $variables by executing them<br/>app.py:1318"]
    FILT --> VAL["VALIDATOR + FIXER<br/>validate_panels → validate_sql<br/>run each SQL, repair on failure<br/>app.py:2991 / 2921"]
    VAL --> ALLFAIL{"every panel failed SQL?"}
    ALLFAIL -->|yes| FEED1["feedback = SQL errors → rebuild"]
    FEED1 --> LOOP
    ALLFAIL -->|no| REND["qa_render_reports<br/>render each panel via Grafana /api/ds/query<br/>summarize_rendered → flags<br/>app.py:1175 / 1115"]
    REND --> QA["QA VERIFIER (LLM)<br/>run_qa — reviews rendered output vs requirement<br/>app.py:3096"]
    QA --> VERDICT{"approved?<br/>needs_human?<br/>last round?"}
    VERDICT -->|no, retry| FEED2["feedback = QA revision_instructions"]
    FEED2 --> LOOP
    VERDICT -->|yes / human / budget| DROP1["EMPTY-DROP GUARD #1 (wide-open)<br/>drop panels rendering 0 rows / all-NULL /<br/>NULL stat / errored<br/>app.py:4076-4104"]

    DROP1 --> DESIGN["DESIGNER (art director)<br/>run_designer — header, sections, per-panel styles<br/>(new dashboards; updates reuse stored design)<br/>app.py:3128"]
    DESIGN --> RANGE["compute_time_range<br/>min..max over timeseries panels<br/>app.py:1653"]
    RANGE --> DROP2["EMPTY-DROP GUARD #2 (ship window)<br/>re-render each survivor at the live time window,<br/>drop any that go empty there<br/>app.py:4170-4200"]
    DROP2 --> BUILDJSON["build_dashboard → Grafana JSON<br/>app.py:1892"]
    BUILDJSON --> SAVE["gf_save_dashboard (POST /api/dashboards/db)<br/>+ upsert _dashboards spec<br/>app.py:1074 / 4219"]
    SAVE --> REPLY["RESPONDER summary + QA card + suggestions"]
```

### Stages in detail

- **EXPLORER** (`run_explorer`, `app.py:3011-3063`). A ReAct loop: the explorer issues
  read-only SQL (`{"action":"query", …}`) up to `max_q` times — `MAX_EXPLORE_QUERIES = 8`,
  or `SHOWCASE_EXPLORE_QUERIES = 12` for open-ended "impress me" builds — checking distinct
  values, ranges, join overlap, and the exact aggregations it plans to chart. It finishes
  with an `understanding`, numeric `findings`, and `draft_panels` (`EXPLORER_RULES`,
  `prompts.py:145`). Errors count against the budget; the budget exhaustion forces a finish.

- **BUILDER** (`run_builder`, `app.py:3066-3091`). Turns the requirement + explorer
  findings into a panel spec: `title`, `insights_md`, optional interactive `filters`, and
  `panels` (viz / sql / unit / description). `BUILDER_RULES` (`prompts.py:167`) encode the
  design discipline; `SHOWCASE_BUILDER_NOTE` (`prompts.py:206`) adds variety rules
  (9–13 panels, ≥6 viz types, ≤2 of any type) for showcase scope. On a revision round it
  also receives the previous panels and the reviewer feedback.

- **prepare_filters** (`app.py:1318-1359`). Each declared filter is validated **by
  execution**: its column or SQL expression must read a real column and yield distinct
  values, or it is dropped. The resulting value lists (`subs`) are how `$variable`
  dropdowns are inlined wherever the app runs the SQL itself.

- **VALIDATOR + FIXER** (`validate_panels` → `validate_sql`, `app.py:2991`, `2921-2988`).
  Every panel's SQL is run against the live DB (with `$variables` and `$__timeFrom()/
  $__timeTo()` substituted). On failure the **fixer** model repairs it from the error
  message (2 retries). Static checks reject bind parameters, illegal Grafana macros, and
  the wrong variable usage form (`var_usage_error`/`sql_static_error`, `app.py:1387-1417`).
  Shape checks fail empty results, NULL single-values, and non-timestamp time columns.
  Panels that cannot be fixed are **skipped** (recorded for the user).

- **qa_render_reports** (`app.py:1175-1194`). Each surviving panel is run through Grafana's
  own `/api/ds/query` (`gf_ds_query`, `app.py:1084`) — **exactly what the rendered panel
  consumes** — and `summarize_rendered` (`app.py:1115-1172`) produces deterministic QA
  facts: field shapes, null ratios, the headline stat value, the series names, and red
  **flags** (`EMPTY`, `ALL-NULL`, `NOVALUES`, single-value-renders-NULL, time-field
  missing, etc.).

- **run_qa — the LLM verifier** (`app.py:3096-3125`). The QA agent (`QA_RULES`,
  `prompts.py:267`, plus `SHOWCASE_QA_NOTE` in showcase scope) reviews the requirement,
  the explorer findings, the insights block, and **every panel's real rendered output**.
  It returns `approved`, `needs_human` (+ `questions` only the data owner can answer),
  `score`, per-panel verdicts, dashboard issues, `revision_instructions`, and follow-up
  `suggestions`.

- **The QA loop** (`app.py:4007-4053`). Up to `QA_MAX_ROUNDS = 3` iterations of
  build → validate → render → verdict. The loop **also** restarts when *every* panel
  failed SQL validation, feeding the SQL errors back as build feedback. It stops on
  approval, `needs_human`, or budget exhaustion.

- **Empty-drop guard (two passes).** A panel that renders no data never ships — an empty
  tile is worse than an omitted one.
  - **Pass 1 — wide-open** (`app.py:4076-4104`): after the loop, drop any panel whose
    Grafana render returned 0 rows, raised a render error, had every numeric field all-NULL
    (charts only — tables may keep text columns), or whose stat/gauge value is NULL (or 0
    and QA failed it). If nothing survives, the build is reported as failed.
  - **Pass 2 — ship window** (`app.py:4170-4200`): QA rendered everything wide-open (all
    time), but the published dashboard pins its time picker to `compute_time_range`'s narrow
    span. A panel filtered on a date column outside that window renders fine wide-open yet
    "No data" live. So each survivor is re-rendered at the **exact ship window**
    (`_range_to_ms`, `app.py:1697`) and dropped if empty there.

- **DESIGNER (art director)** (`run_designer`, `app.py:3128-3182`). New dashboards get a
  one-shot styling pass: a hero header, themed sections, insight cards, and per-panel color
  decisions (`_DESIGNER_RULES_TMPL`, `prompts.py:219`, with the live palette substituted).
  **Updates reuse the stored design** so small edits never reshuffle the look — unless the
  planner supplied a `design_request`, which re-runs the designer with the change.

- **compute_time_range** (`app.py:1653-1690`). Sets the dashboard's default time picker to
  the actual data span (min..max across timeseries panels, +3% margin), instead of a
  generic `now-5y`, normalizing naive dates and `timestamptz` to comparable values.

- **build_dashboard → gf_save_dashboard** (`app.py:1892-2077`, `1074-1081`).
  `build_dashboard` assembles a gap-free 24-column Grafana JSON: hero header → insight
  cards → themed sections (uppercase divider bars) → balanced KPI rows (stat/gauge) →
  charts packed in pairs (full-width for timeseries/table/heatmap and many-category charts).
  Interactive filters become Grafana `templating` query variables. The JSON is POSTed to
  Grafana (`POST /api/dashboards/db`), and the full spec (panels, filters, qa report, time
  range, design) is upserted into `_dashboards` (`app.py:4219-4230`) so it can be re-edited
  and re-rendered later.

The final reply summarizes the findings, notes any dropped panels, surfaces QA
`needs_human` questions, and the UI shows a dashboard card plus a per-panel **"Verify
panels"** view (live `d-solo` Grafana iframes + the QA verdict).

---

## 6. Panel / Visualization Generation

### Supported viz types

`VIZ_TYPES = {timeseries, barchart, piechart, stat, table, gauge, bargauge, heatmap}`
(`app.py:184-185`). Two shape families drive validation, query format, and layout:
`_SINGLE_VALUE_VIZ = {stat, gauge}` (exactly 1 row/value) and
`_TIME_FIRST_VIZ = {timeseries, heatmap}` (first column is a timestamp `AS time`,
queried with Grafana's `time_series` format). Units are restricted to `GRAFANA_UNITS`
(`app.py:189`).

> **`histogram` is deliberately excluded** (`app.py:178-183`). Grafana's histogram panel
> buckets client-side, so QA — which inspects the `/api/ds/query` frame — cannot verify it
> actually paints. Distributions are built as **SQL-binned barcharts** instead (bucket in
> SQL → label + COUNT(\*) → the bars *are* the rows, always render and are verifiable).
> A stray `histogram` falls back to a table render.

### `_panel_json` — one panel spec → Grafana panel JSON

`_panel_json` (`app.py:1539-1650`) is the deterministic translator. It:

1. Coerces an unknown viz to `table`; picks the query `format`; sets a sensible default
   `unit` (`_DEFAULT_UNITS`, `app.py:1423-1424`, e.g. `locale` for stats, `short` for value
   axes).
2. Applies the **baseline per-viz config from the org design templates**: smooth blue
   lines, donut pies, LCD bar gauges, opacity heatmaps, primary-colored stats.
3. Overlays `PANEL_OPTIONS` (`app.py:1244-1303`) — the per-viz Grafana `options` block.
   *Critical example:* piechart/barchart need `reduceOptions.values=true`, otherwise Grafana
   collapses the whole table into one slice.
4. Overlays `TEMPLATE_VIZ_DEFAULTS`, absorbed at runtime from the Grafana template
   dashboards (see below).
5. Calls `_apply_style` with the panel's `style` dict (from the designer).
6. Applies viz-specific repairs: a wide heatmap (≥2 numeric bucket columns) sets
   `calculate=false` so the **columns become the Y-axis** (otherwise the count is bucketed
   onto Y); a gauge with no max derives a sensible ceiling (`_nice_max`); a many-category
   barchart goes horizontal; multi-series charts get `byName` color overrides walking the
   accent ramp, single-series get the primary color.

### `_apply_style` — validated styling vocabulary

`_apply_style` (`app.py:1467-1536`) merges a designer/builder `style` dict into the Grafana
field config. **Every key and value is whitelisted** (`_COLOR_MODES`, `_HEATMAP_SCHEMES`,
`_GF_COLOR_RE`, `app.py:1427-1436`) — unknown or malformed input is silently ignored, so a
creative model can never produce an un-renderable panel. It also enforces design guidance:
no `continuous-*` scale on lines/bars (muddy/flat), pie colors restricted to
palette-classic, semantic thresholds via `_semantic_steps` (`app.py:1441-1449`). Per-viz it
maps friendly keys to Grafana config: timeseries (`gradient`, `fill`, `smooth`, `stacked`,
`bars`, `points`), barchart (`horizontal`, `stacked`), piechart (`donut`, `labels`), stat
(`color_mode`), bargauge (`display_mode`), heatmap (`scheme`, `calculate`).

### Design system: templates, palette, header/cards/sections

The org **design standard lives in Grafana** as two dashboards tagged `template`.
`refresh_design_standard` (`app.py:1846-1871`, 10-minute cache) re-reads them and
`_absorb_templates` (`app.py:1801-1843`) distills the live palette into `STYLE_GUIDE`
(most-common fixed color → primary; `byName` override colors → accents; a 3-step threshold →
bad/warn/good) and per-viz config into `TEMPLATE_VIZ_DEFAULTS` — so editing a template in
Grafana restyles future dashboards **without a redeploy**. A baked snapshot in
`core.py:STYLE_GUIDE` keeps everything working when Grafana is unreachable. Any hex a model
emits is snapped to the nearest palette color (`snap_to_brand`/`_snap_hex`). The
designer's hero header, uppercase section bars, and insight cards are rendered
**deterministically** from parameterized HTML templates in `build_dashboard`
(`_HERO_HTML`/`_SECTION_BAR_HTML`/`_INSIGHT_CARD_HTML`, `app.py:1753-1778`); any legacy
free-form header HTML is sanitized server-side (`sanitize_header_html`, `app.py:1880-1889`).

### Template filters / variables (interactive dropdowns)

Builder-declared `filters` (validated by `prepare_filters`) become Grafana query
`templating` variables (`app.py:2051-2063`): multi-select, with an automatic "All" option.
The **only legal use of a `$variable` in panel SQL is `<expr> IN ($name)`** (enforced by
`var_usage_error`). The date/time filter is the dashboard time picker, wired via
`<timestamp> BETWEEN $__timeFrom() AND $__timeTo()` — the only two macros allowed. When the
app runs panel SQL itself (validation, QA render, time-range computation), `sub_for_grafana`
inlines the `$variables` and `sub_for_db` additionally expands the time macros to ISO
literals (`app.py:1362-1376`).

---

## 7. Data Model

Workspace tables (the `_`-prefixed tables) are created/upgraded idempotently by
`ensure_meta` (`app.py:849-933`), which **re-verifies the schema against the live DB every
60s** because the data plane can be replaced beneath a running agent (a reset plane starts
empty). `_data_dictionary` and `_dashboards` are created by the db-api on startup
(`dataplane/db_api.py:59-77`); the analyst adds `project_id`/`session_id` columns to
`_dashboards`. The db-api `/schema` endpoint deliberately hides all `_`-prefixed tables
from the agents (`dataplane/db_api.py:174`) — they only ever see the user's data tables.

```mermaid
erDiagram
    _projects ||--o{ _datasources : owns
    _projects ||--o{ _sessions : owns
    _projects ||--o{ _dashboards : owns
    _projects ||--o{ _documents : owns
    _datasources ||--o{ _ds_tables : "has tables"
    _datasources ||--o| _sessions : "curator session"
    _sessions ||--o{ _conversations : "turn history"
    _sessions ||--o{ _request_logs : "per-turn trace"
    _ds_tables ||--|| _data_dictionary : "profiles (by physical_table)"
    _dashboards ||--o| _documents : "embedded in (dashboard_uid)"

    _projects {
        text id PK
        text owner "env username"
        text name
        text language "auto|en|vi"
        timestamptz created_at
    }
    _datasources {
        text id PK
        text project_id FK
        text name
        text kind "import|paste"
        text knowledge "curated markdown doc"
        timestamptz created_at
    }
    _ds_tables {
        bigserial id PK
        text datasource_id FK
        text logical_name "sheet name"
        text physical_table UK "tXXXX_slug"
        bigint row_count
        timestamptz updated_at
    }
    _sessions {
        text id PK
        text project_id FK
        text title
        jsonb datasource_ids "selected sources"
        text kind "analysis|curator"
        text datasource_id "curator target"
        timestamptz updated_at
    }
    _conversations {
        bigserial id PK
        text session_id FK
        text role "user|assistant"
        text content
        jsonb meta "card keys for UI re-render"
        timestamptz created_at
    }
    _dashboards {
        text uid PK
        text title
        jsonb spec "panels,filters,qa,time_range,design"
        text project_id FK
        text session_id FK
        timestamptz updated_at
    }
    _documents {
        text id PK
        text project_id FK
        text session_id
        text page_id "Confluence page id"
        text space_key
        text title
        text url
        text dashboard_uid "embedded dashboard"
        text owner
        timestamptz updated_at
    }
    _data_dictionary {
        text table_name PK "= physical_table"
        text description
        jsonb columns_json "per-column type/desc/stats/enum"
        timestamptz updated_at
    }
    _request_logs {
        bigserial id PK
        text session_id FK
        text project_id
        text username
        text user_msg
        text planner_model
        text planner_raw
        jsonb plan
        jsonb actions
        text reply
        text error
        integer latency_ms
        jsonb activity
        timestamptz created_at
    }
    _users {
        text username PK "self-service accounts (POST /api/signup)"
        text pw_hash "pbkdf2$iters$salt$hash"
        timestamptz created_at
    }
```

**Key column notes**

- `_datasources.knowledge` is the regenerated markdown knowledge document (§3), capped at
  60k chars.
- `_ds_tables.physical_table` is `UNIQUE`; it is the real Postgres table name and the join
  key to `_data_dictionary.table_name`. `(datasource_id, logical_name)` is also unique.
- `_sessions.datasource_ids` (jsonb) is the explicit source scope; `kind="curator"` +
  `datasource_id` mark the dedicated per-source knowledge conversation.
- `_dashboards.spec` stores the entire build output — panels (with SQL and styles),
  filters, the QA report, the computed time range, and the design (intentionally serialized
  last because downstream context slices the spec to 4000 chars and must see panels first,
  `app.py:4227`).
- `_conversations.meta` carries the card-bearing keys so dashboard/report cards re-render
  when history reloads.
- `_data_dictionary.columns_json` holds, per column, the inferred type, the LLM/user
  description, and the real stats (`distinct`, `min`/`max`, `top` values, `enum` flag) —
  the substrate of the schema prompt every agent reads.
- `_request_logs` is the durable per-turn audit trail (the in-memory job log is lost on
  GC / restart). Exposed via `GET /api/sessions/{sid}/trace`.

Cascade deletes: deleting a project/datasource also drops the physical tables, the Grafana
dashboards, the curator sessions, and the dictionary rows (`app.py:4434-4464`,
`5132-5150`). Confluence pages themselves are **never** deleted — only the local
`_documents` record — because the wiki pages may be shared (`app.py:4460-4462`).

---

## 8. Deployment Model (GreenNode AgentBase)

> *No secrets, credentials, or env values are reproduced here. The flow is described
> conceptually; concrete IDs/endpoints live in runtime memory and env files outside the
> repo.*

### Two runtimes on AgentBase

The system runs as **two AgentBase "Custom Agent" runtimes**, each a Docker image the user
builds and pushes to their pre-provisioned container registry, then deploys via the
runtime service. The deploy tooling lives in `.claude/skills/agentbase/scripts/`
(`runtime.sh` manages agent runtimes; `cr.sh` manages the registry; `discovery.sh` lists
resources). The key platform constraint, called out throughout the code, is that
**AgentBase endpoints proxy HTTP only** — runtimes cannot speak the Postgres wire protocol
to each other, which is exactly why the db-api SQL-over-HTTP gateway exists.

```mermaid
graph TD
    subgraph Build_and_Push
        SRC["analyst/ source + Dockerfile<br/>(python:3.13-slim, CMD python app.py)"] --> IMG1["analyst image"]
        SRC2["dataplane/ source + Dockerfile<br/>(debian + Postgres + Grafana + nginx + db-api)"] --> IMG2["data-plane image"]
        IMG1 --> CR["Container Registry (per-user repo)"]
        IMG2 --> CR
    end

    subgraph AgentBase
        CR --> RT1["Analyst runtime<br/>serves the SPA + /api/*<br/>EXPOSE 8080, /health → APP_VERSION"]
        CR --> RT2["Data-plane runtime<br/>nginx :8080 → Grafana/:3000 + db-api/:9000<br/>/health static"]
        RT1 -->|HTTPS only<br/>DATAPLANE_ENDPOINT| RT2
    end

    RT2 -->|"backup loop: pg_dump → push 'latest'"| CR
    CR -->|"boot: restore latest BEFORE serving"| RT2
    LLMG["MaaS LLM gateway"] --- RT1
    WIKI["Confluence Cloud (optional)"] --- RT1
```

### Analyst runtime

`analyst/Dockerfile`: `python:3.13-slim`, install `requirements.txt`
(fastapi/uvicorn/httpx/pandas/openpyxl/python-multipart), copy the `.py` files and `ui/`,
`EXPOSE 8080`, `CMD python app.py`. Configuration is entirely via env vars
(`app.py:65-77`): the data-plane endpoint + `DB_API_KEY`, Grafana admin/editor
credentials, the LLM API key/base URL, `APP_USERS` and `APP_AUTH_SECRET`, and the optional
Confluence variables. On startup a background bootstrap retries `ensure_meta` (schema) and
`ensure_editor_account` (a Grafana Editor user for human hand-edits) until the data plane
answers (`app.py:212-222`).

`GET /health` returns `{"status": "Healthy", "version": APP_VERSION}` (`app.py:4380-4382`).
`APP_VERSION` is **bumped on every deploy** (`v52`, `app.py:226-227`) so `/health` proves
which build a possibly-stale pod is actually serving — the canonical post-deploy check.

### Data-plane runtime

`dataplane/Dockerfile`: a single Debian image bundling PostgreSQL, Grafana 11.5.2, nginx,
and the db-api (run together by supervisord). nginx is the only public port (8080):
`/ → Grafana`, `/dbapi/ → db-api`, and a static `/health` that stays green even while a
large restore runs. Grafana is configured for anonymous Viewer access and embedding so the
SPA can iframe `/d` and `/d-solo` panels.

**Persistence — registry-backed.** On AgentBase the container registry is the only durable
store; a pod boots from the *empty* cluster baked into the image. So `bootstrap.sh`
(`dataplane/bootstrap.sh`) restores the latest `pg_dump` backup from the registry **before**
Grafana/db-api are allowed to start (gated on `/run/dp-ready`), and a backup loop
periodically dumps and pushes a new `latest`. If a restore's state is indeterminate the pod
serves the empty DB but **never pushes**, so it cannot clobber a good backup. Net effect:
**redeploying the data plane is safe** — every boot auto-restores, with RPO bounded by the
backup interval.

### Operational model

The analyst backend tolerates the data plane being replaced under it: `ensure_meta` and
`ensure_editor_account` re-verify and rebuild on a timer (`app.py:849-867`, `1204-1238`),
`refresh_design_standard` re-absorbs the Grafana templates (`app.py:1846`), and all
cross-service calls retry transient failures (`http_call`, `conf_request`). The LLM layer
(`llm_chat`, `app.py:2085-2107`) tries a per-task primary model, then same-tier fallbacks,
then a global floor, switching between the OpenAI-style `/chat/completions` and
Anthropic-style `/messages` APIs per model — so a single model's quota exhaustion or error
degrades gracefully instead of failing the turn.

---

## 9. Recent Changes (v52)

| # | Area | Change | Where |
|---|---|---|---|
| 1 | Frontend | New project now appears immediately on the overview (the create handler re-renders the list instead of requiring a page refresh). | `ui/index.html` `npCreate` → `renderProjects()` |
| 2 | Language | The selected project language is now honored on **every** path: the `lang_directive` is injected into the **planner** system prompt (its `reply_hint`s were previously English), and the hardcoded "no data yet" reply is localized. The responder already enforced language. | `app.py` `_planner_base`, no-data branch |
| 3 | Auth | **Self-service sign-up** added: `POST /api/signup` (PBKDF2-hashed passwords in the new `_users` table, cached in `DB_USERS`), `login` falls back to DB accounts, `token_user` accepts them, and a "Create account" button on the login screen. Env `APP_USERS` is unchanged. | `app.py` `signup`/`login`/`token_user`/`ensure_meta`; `ui/index.html` `doSignup` |
| 4 | Knowledge | A plain curator message that states durable facts now **auto-rewrites the Knowledge Document** to fold them in (previously it only saved terse dictionary notes and acknowledged). | `app.py` `_curator_chat` (auto-rewrite block) |
| 5 | Panels (empty) | A breakdown panel filtered by the same column it `GROUP BY`s self-blanks when the selector narrows. `_strip_self_group_filters` drops such self-referential `IN ($var)` clauses deterministically; a prompt + QA rule reinforces it. | `app.py` `_strip_self_group_filters`; `prompts.py` |
| 6 | Panels (clarity) | A numeric first column made bargauges render as an unreadable LCD grid and barcharts render empty. `_clarify_category_panels` (run against the types Grafana actually rendered) casts the category column to text and demotes many-row bargauges to bars; prompt + QA rules reinforce casting numeric category keys. | `app.py` `_clarify_category_panels`; `prompts.py` |

Both panel guards are **deterministic** and run inside the build pipeline (after QA render,
before `build_dashboard`), so they hold even when the LLM ignores the prompt guidance. The
existing live dashboard `dash-37a4d6de` was also hand-patched to the corrected forms.
