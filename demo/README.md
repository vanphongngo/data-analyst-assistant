# Demo recorder

A Playwright script that drives the production **Data Analyst Assistant** end-to-end
and records a narrated video for presentations. It overlays a **highlighted mouse
pointer**, click ripples, and a step caption so viewers can follow every action,
and it deliberately paces interactions like a real user.

## What it does

1. Opens the landing page, pauses ~4s, then scrolls down slowly (and back up).
2. Clicks **Get started** and creates a brand-new account.
3. New-project wizard: types the project name `Camp luckywheel DLS_260401_109`.
4. Picks **Tiếng Việt** as the project language.
5. Opens the workspace and uploads `~/Downloads/lucky_DLS_260401_109.csv`.
6. Fills in the **Review import structure** form and imports.
7. Clicks **Read data docs from Confluence**, pastes the Confluence link, sends.
8. Clicks the recommended **overview dashboard** chip to build a dashboard.
9. Expands the live, QA-verified panels to view the results.
10. Clicks **Create Confluence report**.
11. Clicks the link to open the created Confluence document (new tab).

## Run it

```bash
# from the repo root — installs Playwright + Chromium into venv/, then runs
./demo/run.sh
```

Or manually:

```bash
pip install playwright && playwright install chromium
python demo/playwright_demo.py
```

The recorded `.webm` video path(s) are printed at the end and saved under
`demo/recordings/`. (Convert to mp4 if needed: `ffmpeg -i in.webm out.mp4`.)

## Safe smoke test first (recommended)

A full run creates **real** production data (account, project, Grafana dashboard,
Confluence page) and consumes LLM quota. To verify the cursor/scroll/recording
mechanics without touching anything, stop early:

```bash
DEMO_STOP_AFTER=scroll ./demo/run.sh   # landing + slow scroll showcase only
DEMO_STOP_AFTER=login  ./demo/run.sh   # also clicks "Get started" (no account)
```

## Configuration (environment variables)

| Variable | Default | Notes |
|---|---|---|
| `DEMO_URL` | production endpoint | landing page URL |
| `DEMO_CSV` | `~/Downloads/lucky_DLS_260401_109.csv` | file to upload |
| `DEMO_PROJECT` | `Camp luckywheel DLS_260401_109` | project name |
| `DEMO_CONFLUENCE_URL` | the Lucky Wheel page | link pasted into chat |
| `DEMO_USER` | `demo<timestamp>` | unique each run so signup succeeds |
| `DEMO_PASS` | `DemoPass123!` | ≥ 6 chars |
| `HEADED` | `0` | `1` to watch the browser live |
| `DEMO_SPEED` | `1.0` | `>1` slower/calmer, `<1` faster |
| `DEMO_OUT` | `demo/recordings` | video output directory |
| `DEMO_STOP_AFTER` | _(full run)_ | `scroll`, `login`, or `account` |
| `DEMO_T_IMPORT` | `1500` | seconds to wait for upload+analyze+import |
| `DEMO_T_DASH` | `1200` | seconds to wait for the dashboard build |
| `DEMO_T_CONFLUENCE` / `DEMO_T_REPORT` | `600` / `900` | agent wait budgets |

## Notes & caveats

- **Large file.** The CSV is ~108 MB; it uploads in 4 MB chunks, then is analyzed
  and loaded into Postgres. The import alone can take several minutes — the video
  will be long. Trim/speed it up in post, or point `DEMO_CSV` at a smaller sample.
- **Confluence auth.** The final click opens the document in a fresh browser tab
  that is *not* logged into Atlassian, so it may show a login wall rather than the
  page. To show the real document, run headed with your own Chrome profile (edit
  the script to use `launch_persistent_context(user_data_dir=...)`).
- **Video = page content only.** Playwright records the page surface, not the OS
  cursor — that's why the script injects its own highlighted pointer.
- The agent's recommended chips and replies are in Vietnamese (project language),
  so the script matches chips by CSS class (`.chip.conf`, `.chip.dash`) and by
  keyword, not by exact English text.
