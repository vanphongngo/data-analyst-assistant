#!/usr/bin/env python3
"""
Regenerate just the Grafana-dashboard and Confluence-report *viewing* clips, from
the artifacts an earlier full run already created — no full e2e, no extra LLM quota.

For each: open the page, toggle OFF the left panel to maximize the content, then
scroll DOWN to each section and PAUSE on it so the viewer can read it before moving
on (easier to follow than one non-stop scroll), under a single static subtitle.

Auto-discovers the newest dashboard + newest clawathonp report unless URLs are given.
Reuses the overlay + helpers from playwright_demo.py so the look matches the main video.

    python demo/view_dashboards.py
    DEMO_GRAFANA_URL=... DEMO_CONFLUENCE_DOC_URL=... python demo/view_dashboards.py
"""
import os
import sys
import json
import base64
import urllib.request

from playwright.sync_api import sync_playwright

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from playwright_demo import (  # noqa: E402  (reuse the exact same building blocks)
    OVERLAY_JS, VIEWPORT, SPEED, OUT_DIR, nap, cap,
    collapse_left_panel, scroll_sections,
)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HEADED = os.environ.get("HEADED", "0") == "1"
CLAWATHON_SPACE_ID = os.environ.get("CONFLUENCE_SPACE_ID", "")

# Fallbacks if discovery + env are both unavailable. Set these via env to your own
# deployment's URLs (no real endpoints are committed to this repo).
FALLBACK_GRAFANA = os.environ.get(
    "GRAFANA_DASHBOARD_URL", "https://your-grafana-endpoint.example.com/d/your-dashboard-uid"
)
FALLBACK_CONFLUENCE = os.environ.get(
    "CONFLUENCE_PAGE_URL", "https://your-domain.atlassian.net/wiki/spaces/SPACE/pages/000000"
)


def _load_env(path):
    e = {}
    try:
        for line in open(path):
            s = line.strip()
            if "=" in s and not s.startswith("#"):
                k, v = s.split("=", 1)
                e[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return e


def discover_urls():
    """Newest Grafana dashboard + newest clawathonp report (so the clips match the
    latest run). Returns (grafana_url_or_None, confluence_url_or_None)."""
    g = c = None
    try:
        env = _load_env(os.path.join(REPO, ".env.analyst"))
        ep = env["DATAPLANE_ENDPOINT"].rstrip("/")
        req = urllib.request.Request(
            ep + "/dbapi/query", method="POST",
            data=json.dumps({"sql": "SELECT uid FROM _dashboards ORDER BY updated_at DESC LIMIT 1",
                             "max_rows": 1}).encode(),
            headers={"Content-Type": "application/json", "X-API-Key": env["DB_API_KEY"]})
        rows = json.loads(urllib.request.urlopen(req, timeout=30).read()).get("rows") or []
        if rows and rows[0] and rows[0][0]:
            g = ep + "/d/" + rows[0][0]
    except Exception as e:
        print(f"  (grafana discovery failed: {str(e)[:80]})")
    try:
        cf = _load_env(os.path.join(REPO, ".env.confluence"))
        url = cf["CONFLUENCE_URL"].rstrip("/")
        auth = base64.b64encode(f'{cf["CONFLUENCE_EMAIL"]}:{cf["CONFLUENCE_API_KEY"]}'.encode()).decode()
        req = urllib.request.Request(
            url + f"/api/v2/spaces/{CLAWATHON_SPACE_ID}/pages?sort=-created-date&limit=1")
        req.add_header("Authorization", "Basic " + auth)
        req.add_header("Accept", "application/json")
        res = json.loads(urllib.request.urlopen(req, timeout=30).read()).get("results") or []
        if res:
            c = url + ((res[0].get("_links") or {}).get("webui") or "")
    except Exception as e:
        print(f"  (confluence discovery failed: {str(e)[:80]})")
    return g, c


def record_view(browser, url, kind, caption_text, out_name):
    print(f"\n▶ {kind}: {url}")
    ctx = browser.new_context(
        viewport=VIEWPORT, device_scale_factor=1,
        record_video_dir=OUT_DIR, record_video_size=VIEWPORT, locale="vi-VN",
    )
    ctx.add_init_script(OVERLAY_JS)
    pg = ctx.new_page()
    pg.set_default_timeout(30000)
    pg.goto(url, wait_until="domcontentloaded", timeout=60000)
    pg.wait_for_timeout(int(5000 * SPEED))           # let it render

    if kind == "confluence":
        for label in ("Accept all cookies", "Only necessary cookies", "Accept all"):
            try:
                btn = pg.get_by_role("button", name=label)
                if btn.count():
                    btn.first.click(timeout=2500)
                    pg.wait_for_timeout(500)
                    break
            except Exception:
                pass

    collapse_left_panel(pg, kind)                    # toggle the left panel → max content
    pg.wait_for_timeout(int(1500 * SPEED))
    try:
        pg.mouse.move(VIEWPORT["width"] / 2, VIEWPORT["height"] / 2)
    except Exception:
        pass
    cap(pg, caption_text)                            # single static subtitle
    nap(1.4)
    scroll_sections(pg, kind, pause=2.8 if kind == "confluence" else 2.6)  # scroll + pause per section
    pg.wait_for_timeout(int(1500 * SPEED))
    cap(pg, "")
    vid = pg.video
    ctx.close()                                      # finalizes the video
    try:
        dst = os.path.join(OUT_DIR, out_name)
        if os.path.exists(dst):
            os.remove(dst)
        os.rename(vid.path(), dst)
        print(f"🎬 {out_name}")
        return dst
    except Exception as e:
        print(f"  (could not rename video: {e})")
        return None


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    dg, dc = discover_urls()
    grafana = os.environ.get("DEMO_GRAFANA_URL") or dg or FALLBACK_GRAFANA
    confluence = os.environ.get("DEMO_CONFLUENCE_DOC_URL") or dc or FALLBACK_CONFLUENCE
    print("Regenerating Grafana + Confluence viewing clips (scroll + pause per section)")
    print(f"  grafana   : {grafana}")
    print(f"  confluence: {confluence}")
    print(f"  out: {OUT_DIR}   speed x{SPEED}   headed {HEADED}")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not HEADED,
                                    args=["--disable-blink-features=AutomationControlled"])
        try:
            record_view(browser, grafana, "grafana",
                        "The dashboard the agent just built", "grafana_view.webm")
            record_view(browser, confluence, "confluence",
                        "The Confluence report the agent just created", "confluence_view.webm")
        finally:
            browser.close()
    print("\n✅ Done.")


if __name__ == "__main__":
    main()
