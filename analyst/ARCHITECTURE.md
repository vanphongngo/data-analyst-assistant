# Data Analyst Agent — architecture & navigation

A map of the `analyst/` service so you can jump straight to the right place
instead of reading the whole file. The agent is a single FastAPI app
(`app.py`) plus three extracted modules. It talks to a separate **data-plane**
runtime (Postgres + Grafana + db-api) over HTTP and, optionally, to Confluence.

## Modules (dependency direction: `core ← confluence ← app`, `core ← app`, `prompts ← app`)

| File | ~lines | Responsibility | Imports |
|------|--------|----------------|---------|
| **`core.py`** | ~90 | Cross-cutting primitives: `jlog`, `_nice_max`, `STYLE_GUIDE` (+ brand-palette helpers `_snap_hex`/`snap_to_brand`/`_rebuild_brand_colors`), `strip_emoji`. **`STYLE_GUIDE` is mutated in place, never reassigned** — every importer shares the live palette. | stdlib only |
| **`prompts.py`** | ~330 | All LLM prompt constants (`*_RULES`, `*_NOTE`, `_DESIGNER_RULES_TMPL`, `PRODUCT_GUIDE`). Pure strings, no logic. | none |
| **`confluence.py`** | ~615 | The whole Confluence feature: REST client (read+write), storage-XHTML builders (`cx_status`/`cx_code`/`cx_expand`/`cx_callout`/`cx_kpi_strip`/`cx_table`/`md_to_storage`/`_cx`), and the dependency-free **SVG chart renderer** (`render_chart_svg` + `_sc_*` — charts are drawn from data, not screenshots). Owns the `CONFLUENCE_*` config. | `core`, stdlib, `httpx` |
| **`app.py`** | ~4,670 | Everything else: config, jobs, auth, data-plane client, the multi-agent **doc pipeline**, workspace/DB model, Grafana build, design standard, LLM layer, data loading, the agent team, the `_chat` orchestrator, and all HTTP routes. | `core`, `confluence`, `prompts` |

Why this split: prompts and the Confluence/chart code are high-volume and
low-coupling, so extracting them shrinks the file an agent edits without
touching the tightly-coupled core (which shares runtime globals like `app`,
`JOBS`, `STYLE_GUIDE`, `dp_query`, `llm_*`). The doc *pipeline* stays in
`app.py` because it needs the LLM + data-plane layers; it imports the
rendering primitives from `confluence.py`.

## Where to edit X (grep these `# ---` banners in `app.py`)

| Task | Section banner / symbol |
|------|--------------------------|
| Background jobs / activity feed | `# --- async jobs` (`new_job`, `run_as_job`; `jlog` is in `core.py`) |
| Login / tokens | `# --- auth` |
| Run SQL against the data plane | `# --- data plane` (`dp_query`, `dp_exec`) |
| Confluence report data helpers | `# --- Confluence report data helpers` (`doc_panel_data`, `panel_to_storage`, `collect_panel_data`) |
| Confluence report writing/quality | `# === multi-agent doc team` (`run_doc_drafter`, `run_doc_reviewer`, `run_doc_pipeline`, `assemble_doc_storage`) |
| Projects/datasources/sessions/docs DB | `# --- workspace model + conversation memory` |
| Build a Grafana dashboard JSON | `# --- grafana` (`build_dashboard`) |
| Dashboard filter dropdowns / time macros | `# --- dashboard filter variables` |
| Panel styling whitelist | `# --- designer style vocabulary` |
| Org design standard (template absorb) | `# --- design standard` (`refresh_design_standard`, `_absorb_templates`) |
| Call the LLM | `# --- llm` (`llm_chat`, `llm_json`); model/task config near top (`MODELS`, `TASK_PARAMS`) |
| Prompt-building functions | `# --- prompts` (`designer_rules`, `lang_directive`); the prompt **text** is in `prompts.py` |
| File upload / parsing / import | `# --- data loading` |
| The agents | `# --- agents` (`run_explorer`, `run_builder`, `run_qa`, `run_designer`, `respond`) |
| Knowledge-source chat | `# --- curator flow` |
| Main turn router/orchestrator | `# --- chat flow` (`_chat` — routes planner → action handlers) |
| HTTP endpoints | `# --- http api` (projects / data sources / knowledge / sessions / dashboards) |

## The doc pipeline (Confluence reports), end to end

`_chat` (action `create_document`/`update_document`) →
`collect_panel_data` (run each panel SQL once) + `_doc_convo_context` →
`run_doc_pipeline`: `run_doc_drafter` (workhorse, emits a typed block model) →
`run_doc_reviewer` (editor-in-chief, `LLM_MODEL_DOC_REVIEW`, default gpt-5) →
revise loop (`DOC_QA_MAX_ROUNDS`) → `assemble_doc_storage` (block model →
Confluence storage XHTML + SVG chart attachments) → `conf_create/update_page`
+ `conf_upload_images`.

## Conventions

- New prompt text → `prompts.py` (+ import it in `app.py`). New shared helper
  used by `confluence.py` → `core.py` (never import `app` from `confluence`/`core`).
- Storage builders must stay XML well-formed (Confluence rejects malformed
  storage) and use only macros that render server-side from REST-created
  pages — **not** `ac:layout` columns and **not** the native `chart` macro
  (both fail via the REST storage API; see the deploy memory).
- Deploy: build `--platform linux/amd64`, push to `vcr.vngcloud.vn/...`, then
  `runtime.sh update` from the **repo root**. Each rollout needs explicit
  per-build authorization. Full recipe + live IDs live in the project memory.
