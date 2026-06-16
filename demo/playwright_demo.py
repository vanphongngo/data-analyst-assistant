#!/usr/bin/env python3
"""
End-to-end demo recorder for the Data Analyst Assistant (production).

Drives the whole product flow in a real Chromium browser, records the session to
an .webm video, and overlays a *highlighted mouse pointer* + a step caption so a
viewer can follow exactly what is happening. Every interaction is deliberately
slowed down and paced with pauses, the way a human would use the app.

Flow (mirrors the SPA in analyst/ui/index.html):
  1.  Open the landing page, wait, then scroll slowly down (and back up).
  2.  Click "Get started", create a brand-new account.
  3.  New-project wizard: type the project name.
  4.  Pick "Tiếng Việt" as the project language.
  5.  Open the workspace and upload the CSV from ~/Downloads.
  6.  Fill in the "Review import structure" form and import.
  7.  In the curator conversation, click "Read data docs from Confluence",
      paste the Confluence link and send.
  8.  Click the recommended "overview dashboard" chip to build a dashboard.
  9.  View the built dashboard (expand the live verified panels).
  10. Click "Create Confluence report".
  11. Click the link to open the created Confluence document.

Nothing here is hard-coded to brittle text where it can be avoided: clicks target
the same ids / classes / handlers the SPA actually renders.

Run it with demo/run.sh (installs Playwright + Chromium into the repo venv), or:
    pip install playwright && playwright install chromium
    python demo/playwright_demo.py

Useful environment overrides are documented in demo/README.md.
"""

import os
import sys
import time
import datetime

try:
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
except ModuleNotFoundError:
    sys.exit(
        "Playwright is not installed.\n"
        "  pip install playwright && playwright install chromium\n"
        "or just run:  demo/run.sh"
    )

# --------------------------------------------------------------------------- #
# Configuration — every value can be overridden with an environment variable.
# --------------------------------------------------------------------------- #
BASE_URL = os.environ.get(
    "DEMO_URL",
    "https://your-analyst-endpoint.example.com/",
)
CSV_PATH = os.path.expanduser(
    os.environ.get("DEMO_CSV", "~/Downloads/lucky_DLS_260401_109.csv")
)
PROJECT_NAME = os.environ.get("DEMO_PROJECT", "Camp luckywheel DLS_260401_109")
CONFLUENCE_URL = os.environ.get(
    "DEMO_CONFLUENCE_URL",
    "https://your-domain.atlassian.net/wiki/spaces/SPACE/pages/000000/Your+Report",
)
# A fresh, unique account every run so "Create account" always succeeds.
USERNAME = os.environ.get("DEMO_USER") or ("demo" + datetime.datetime.now().strftime("%m%d%H%M%S"))
PASSWORD = os.environ.get("DEMO_PASS", "DemoPass123!")

# Notes / answers typed into the import review form (optional fields in the app).
REVIEW_NOTES = os.environ.get(
    "DEMO_REVIEW_NOTES",
    "Dữ liệu tracking chiến dịch Lucky Wheel — mỗi dòng là một sự kiện người dùng.",
)
REVIEW_ANSWER = os.environ.get(
    "DEMO_REVIEW_ANSWER",
    "Mỗi dòng là một sự kiện; phân tích theo kênh, phần thưởng và thời gian.",
)

HEADED = os.environ.get("HEADED", "0") == "1"
SPEED = float(os.environ.get("DEMO_SPEED", "1.0"))  # >1 = slower/calmer, <1 = faster
OUT_DIR = os.path.abspath(
    os.environ.get("DEMO_OUT", os.path.join(os.path.dirname(__file__), "recordings"))
)
# Stop early for a safe smoke test without touching production data:
#   DEMO_STOP_AFTER=login   -> land on the sign-in screen, then stop (no account)
#   DEMO_STOP_AFTER=scroll  -> just the landing + scroll showcase
STOP_AFTER = os.environ.get("DEMO_STOP_AFTER", "").strip().lower()

VIEWPORT = {"width": 1440, "height": 900}

# Agent steps call LLMs and can take a while; be generous. (seconds)
# Generous budgets: under premium-model rate-limiting each LLM step backs off and
# retries, so a dashboard build that normally takes ~5 min can take ~20 min but still
# completes. These give headroom so a slow-but-working run is captured, not aborted.
T_IMPORT = int(os.environ.get("DEMO_T_IMPORT", "1800"))      # upload + analyze + import a large CSV
T_CONFLUENCE = int(os.environ.get("DEMO_T_CONFLUENCE", "1200"))
T_DASH = int(os.environ.get("DEMO_T_DASH", "2700"))          # build/QA can be slow when throttled
T_REPORT = int(os.environ.get("DEMO_T_REPORT", "1800"))

# --------------------------------------------------------------------------- #
# Injected overlay: a highlighted cursor, click ripples, and a step caption.
# Added with add_init_script so it survives navigations and is part of the page
# (Playwright's video captures page content, not the OS cursor — so we draw one).
# --------------------------------------------------------------------------- #
OVERLAY_JS = r"""
(() => {
  if (window.__demoOverlay) return;
  window.__demoOverlay = true;

  const css = `
  #__demoCursor{position:fixed;left:0;top:0;width:28px;height:28px;margin:-14px 0 0 -14px;
    border:2.5px solid #7c5cf0;border-radius:50%;background:rgba(124,92,240,.16);
    box-shadow:0 0 0 2px rgba(255,255,255,.7),0 6px 18px rgba(124,92,240,.55);
    pointer-events:none;z-index:2147483647;transition:width .12s,height .12s,background .12s;will-change:transform}
  #__demoCursor::after{content:'';position:absolute;left:50%;top:50%;width:6px;height:6px;
    margin:-3px 0 0 -3px;border-radius:50%;background:#7c5cf0}
  #__demoCursor.down{width:20px;height:20px;margin:-10px 0 0 -10px;background:rgba(124,92,240,.42)}
  .__demoRipple{position:fixed;left:0;top:0;width:16px;height:16px;margin:-8px 0 0 -8px;border-radius:50%;
    border:2px solid #7c5cf0;pointer-events:none;z-index:2147483646;animation:__demoRip .6s ease-out forwards}
  @keyframes __demoRip{from{opacity:.85;transform:scale(.4)}to{opacity:0;transform:scale(3.4)}}
  /* Top-center so it never covers the chat composer or the agent's reply text. */
  #__demoCaption{position:fixed;left:50%;top:16px;transform:translateX(-50%) translateY(-12px);
    max-width:82vw;background:rgba(16,18,28,.92);color:#fff;
    font:600 15px/1.4 'IBM Plex Sans',system-ui,sans-serif;padding:10px 20px;border-radius:11px;
    box-shadow:0 12px 34px rgba(0,0,0,.4);z-index:2147483645;opacity:0;
    transition:opacity .3s ease,transform .3s ease;pointer-events:none;letter-spacing:.01em;
    border:1px solid rgba(124,92,240,.55)}
  #__demoCaption.on{opacity:1;transform:translateX(-50%) translateY(0)}
  `;

  const mount = () => {
    const root = document.documentElement;
    const style = document.createElement('style');
    style.textContent = css;
    root.appendChild(style);

    const cursor = document.createElement('div');
    cursor.id = '__demoCursor';
    cursor.style.transform = 'translate(' + (window.innerWidth/2) + 'px,' + (window.innerHeight/2) + 'px)';
    const cap = document.createElement('div');
    cap.id = '__demoCaption';
    root.appendChild(cursor);
    root.appendChild(cap);

    window.__demoSetCaption = (t) => {
      if (!t) { cap.classList.remove('on'); return; }
      cap.textContent = t; cap.classList.add('on');
    };
    const move = (e) => { cursor.style.transform = 'translate(' + e.clientX + 'px,' + e.clientY + 'px)'; };
    document.addEventListener('mousemove', move, true);
    document.addEventListener('mousedown', (e) => {
      cursor.classList.add('down');
      const r = document.createElement('div');
      r.className = '__demoRipple';
      r.style.transform = 'translate(' + e.clientX + 'px,' + e.clientY + 'px)';
      root.appendChild(r);
      setTimeout(() => r.remove(), 650);
    }, true);
    document.addEventListener('mouseup', () => cursor.classList.remove('down'), true);
  };

  if (document.documentElement) mount();
  else document.addEventListener('DOMContentLoaded', mount);
})();
"""


def nap(seconds: float):
    """A human-paced pause, globally scaled by DEMO_SPEED."""
    time.sleep(max(0.0, seconds) * SPEED)


class Demo:
    def __init__(self, page):
        self.page = page
        self.cx = VIEWPORT["width"] / 2
        self.cy = VIEWPORT["height"] / 2

    # ---- narration -------------------------------------------------------- #
    def caption(self, text: str):
        print(f"  · {text}")
        try:
            self.page.evaluate("t => window.__demoSetCaption && window.__demoSetCaption(t)", text)
        except Exception:
            pass

    def clear_caption(self):
        try:
            self.page.evaluate("() => window.__demoSetCaption && window.__demoSetCaption('')")
        except Exception:
            pass

    # ---- pointer movement ------------------------------------------------- #
    def glide(self, x: float, y: float, duration: float = 0.7):
        """Move the mouse to (x, y) along a smooth ease-in-out path."""
        duration *= SPEED
        steps = max(24, int(duration / 0.016))
        sx, sy = self.cx, self.cy
        for i in range(1, steps + 1):
            t = i / steps
            e = t * t * (3 - 2 * t)  # smoothstep
            self.page.mouse.move(sx + (x - sx) * e, sy + (y - sy) * e)
            time.sleep(duration / steps)
        self.cx, self.cy = x, y

    def _center(self, locator):
        locator.scroll_into_view_if_needed(timeout=20000)
        nap(0.25)
        box = locator.bounding_box()
        if not box:
            raise RuntimeError("element has no bounding box (not visible)")
        return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2

    def click(self, locator, caption: str = None, glide: float = 0.7, settle: float = 0.7):
        if caption:
            self.caption(caption)
        cx, cy = self._center(locator)
        self.glide(cx, cy, duration=glide)
        nap(0.3)
        locator.click()
        nap(settle)

    def hover(self, locator, glide: float = 0.6):
        cx, cy = self._center(locator)
        self.glide(cx, cy, duration=glide)
        nap(0.3)

    def type_text(self, locator, text: str, caption: str = None, delay: int = 55, click_first: bool = True):
        if caption:
            self.caption(caption)
        if click_first:
            self.click(locator, settle=0.2, glide=0.6)
        self.page.keyboard.type(text, delay=delay)
        nap(0.5)

    # ---- scrolling -------------------------------------------------------- #
    def smooth_scroll(self, selector: str, target_top: float, duration_ms: int = 1600):
        """Eased scroll of a specific scroll container to an absolute scrollTop."""
        self.page.evaluate(
            """([sel, to, ms]) => new Promise(resolve => {
                const el = document.querySelector(sel) || document.scrollingElement;
                const start = el.scrollTop, dist = to - start, t0 = performance.now();
                function step(now){
                  const t = Math.min(1, (now - t0) / ms);
                  const e = t < .5 ? 2*t*t : 1 - Math.pow(-2*t + 2, 2)/2; // easeInOutQuad
                  el.scrollTop = start + dist * e;
                  if (t < 1) requestAnimationFrame(step); else resolve();
                }
                requestAnimationFrame(step);
            })""",
            [selector, target_top, duration_ms],
        )

    def scroll_height(self, selector: str):
        return self.page.evaluate(
            "sel => { const el = document.querySelector(sel); return el ? el.scrollHeight - el.clientHeight : 0; }",
            selector,
        )

    # ---- waits ------------------------------------------------------------ #
    def wait_visible(self, selector: str, timeout_s: int = 30):
        self.page.wait_for_selector(selector, state="visible", timeout=timeout_s * 1000)

    def wait_agent_reply(self, timeout_s: int, busy_grace_s: int = 25):
        """
        Wait for the agent to finish the current turn.

        The SPA shows a #typing-row bubble while a chat job runs and removes it
        when the reply renders. We first (best-effort) wait for it to appear, then
        wait for it to disappear.
        """
        try:
            self.page.wait_for_selector("#typing-row", state="attached", timeout=busy_grace_s * 1000)
        except PWTimeout:
            pass  # reply may already be in flight / instant
        self.page.wait_for_selector("#typing-row", state="detached", timeout=timeout_s * 1000)
        nap(1.2)

    def last_bot_bubble(self):
        return self.page.locator(".msg-row.bot:not(#typing-row)").last

    def read_latest_reply(self, pxps: float = 110, hold: float = 1.6):
        """Make the agent's latest reply fully readable: bring its TOP to the top of
        the chat viewport, pause, then scroll DOWN through it slowly so the viewer can
        read start→end — instead of the app's default jump to the very bottom."""
        page = self.page
        # 1) align the reply's top just below the top of the #messages viewport
        page.evaluate(
            """() => {
                const msgs = document.getElementById('messages');
                if (!msgs) return;
                const rows = msgs.querySelectorAll('.msg-row.bot:not(#typing-row)');
                const last = rows[rows.length - 1];
                if (!last) return;
                const mr = msgs.getBoundingClientRect(), lr = last.getBoundingClientRect();
                msgs.scrollTop += (lr.top - mr.top) - 14;
            }"""
        )
        nap(hold)
        # 2) reveal the rest of the reply slowly, if it runs below the fold
        extra = page.evaluate(
            """() => {
                const msgs = document.getElementById('messages');
                if (!msgs) return 0;
                const rows = msgs.querySelectorAll('.msg-row.bot:not(#typing-row)');
                const last = rows[rows.length - 1];
                if (!last) return 0;
                const mr = msgs.getBoundingClientRect(), lr = last.getBoundingClientRect();
                return Math.max(0, Math.round(lr.bottom - mr.bottom) + 12);
            }"""
        )
        if extra and extra > 12:
            start = page.evaluate("() => document.getElementById('messages').scrollTop")
            dur = max(1500, int(extra / max(40, pxps / SPEED) * 1000))
            self.smooth_scroll("#messages", start + extra, duration_ms=dur)
            nap(1.2)


def checkpoint(name: str) -> bool:
    """Return True if the script should stop after this checkpoint."""
    return STOP_AFTER == name


# --------------------------------------------------------------------------- #
# The demo itself.
# --------------------------------------------------------------------------- #
def cap(pg, text):
    """Set the step caption on an arbitrary page (e.g. a popped-out Grafana tab).
    The overlay is installed via add_init_script on the CONTEXT, so popups have it too."""
    try:
        pg.evaluate("t => window.__demoSetCaption && window.__demoSetCaption(t)", text)
    except Exception:
        pass


def smooth_scroll_linear(pg, pxps=150):
    """One continuous, constant-velocity scroll of the page's largest scroll
    container from top to bottom — smooth and gradual, pixel by pixel, no bursts,
    slow enough to read. `pxps` = scroll speed in CSS px/second (÷ DEMO_SPEED)."""
    eff = max(40, pxps / SPEED)
    try:
        pg.evaluate(
            """(pxps) => new Promise(res => {
                let best = document.scrollingElement || document.documentElement;
                let range = (best.scrollHeight - best.clientHeight) || 0;
                for (const el of document.querySelectorAll('*')) {
                    const r = el.scrollHeight - el.clientHeight;
                    const oy = getComputedStyle(el).overflowY;
                    if (r > range && (oy === 'auto' || oy === 'scroll')) { best = el; range = r; }
                }
                best.scrollTop = 0;
                if (range < 40) { setTimeout(res, 400); return; }
                const ms = Math.max(4000, (range / pxps) * 1000);
                const t0 = performance.now();
                (function step(now){
                    const t = Math.min(1, (now - t0) / ms);
                    best.scrollTop = range * t;           // linear → constant, readable speed
                    if (t < 1) requestAnimationFrame(step); else res();
                })(performance.now());
            })""",
            eff,
        )
    except Exception:
        pass


def scroll_to(pg, target, duration_ms):
    """Eased scroll of the page's largest scroll container to an absolute scrollTop."""
    try:
        pg.evaluate(
            """([target, ms]) => new Promise(res => {
                let best = document.scrollingElement || document.documentElement;
                let range = (best.scrollHeight - best.clientHeight) || 0;
                for (const el of document.querySelectorAll('*')) {
                    const r = el.scrollHeight - el.clientHeight;
                    const oy = getComputedStyle(el).overflowY;
                    if (r > range && (oy === 'auto' || oy === 'scroll')) { best = el; range = r; }
                }
                const start = best.scrollTop, dist = Math.min(target, range) - start, t0 = performance.now();
                (function step(now){
                    const t = Math.min(1, (now - t0) / ms);
                    const e = t < .5 ? 2*t*t : 1 - Math.pow(-2*t + 2, 2)/2;
                    best.scrollTop = start + dist * e;
                    if (t < 1) requestAnimationFrame(step); else res();
                })(performance.now());
            })""",
            [target, duration_ms],
        )
    except Exception:
        pass


def scroll_sections(pg, kind, pause=2.6, step_ms=1100):
    """Reveal content one section at a time: smooth-scroll to each section boundary,
    then PAUSE so the viewer can read it before moving on — far easier to follow than
    a single non-stop scroll. Sections = headings (Confluence) / panels (Grafana),
    with a screenful-paging fallback when no anchors are found."""
    info = pg.evaluate(
        """(kind) => {
            let best = document.scrollingElement || document.documentElement;
            let range = (best.scrollHeight - best.clientHeight) || 0;
            for (const el of document.querySelectorAll('*')) {
                const r = el.scrollHeight - el.clientHeight;
                const oy = getComputedStyle(el).overflowY;
                if (r > range && (oy === 'auto' || oy === 'scroll')) { best = el; range = r; }
            }
            const ch = best.clientHeight || window.innerHeight;
            const sel = kind === 'confluence'
                ? 'h1,h2,h3,h4'
                : '[data-viz-panel-key],.react-grid-item,[class*="dashboard-row"]';
            const br = best.getBoundingClientRect();
            let tops = [0];
            best.querySelectorAll(sel).forEach(a => {
                const ar = a.getBoundingClientRect();
                if (ar.height < 8) return;
                const top = (ar.top - br.top) + best.scrollTop - 18;
                if (top > 8) tops.push(top);
            });
            tops.sort((a, b) => a - b);
            let out = [];
            for (const s of tops) {
                const v = Math.min(Math.max(0, s), range);
                if (!out.length || v - out[out.length - 1] >= ch * 0.5) out.push(Math.round(v));
            }
            if (out.length <= 2 && range > ch) {            // few/no anchors → page by page
                out = [0];
                for (let y = ch * 0.82; y < range; y += ch * 0.82) out.push(Math.round(y));
            }
            if (range - (out.length ? out[out.length - 1] : 0) > 12) out.push(range);  // end at bottom
            return { stops: out };
        }""",
        kind,
    )
    stops = (info or {}).get("stops") or [0]
    for s in stops:
        scroll_to(pg, s, int(step_ms * SPEED))
        nap(pause)   # hold on this section so it can be read


def page_click(pg, loc, glide=0.6):
    """Glide THIS page's pointer to a locator and click it — works on popup tabs
    (Grafana/Confluence), where the cursor overlay follows that page's mouse events."""
    try:
        loc.scroll_into_view_if_needed(timeout=8000)
    except Exception:
        pass
    box = loc.bounding_box()
    if not box:
        loc.click()
        return
    cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    sx = getattr(pg, "_demo_x", VIEWPORT["width"] / 2)
    sy = getattr(pg, "_demo_y", VIEWPORT["height"] / 2)
    dur = glide * SPEED
    steps = max(18, int(dur / 0.016))
    for i in range(1, steps + 1):
        t = i / steps
        e = t * t * (3 - 2 * t)
        pg.mouse.move(sx + (cx - sx) * e, sy + (cy - sy) * e)
        time.sleep(dur / steps)
    pg._demo_x, pg._demo_y = cx, cy
    nap(0.25)
    loc.click()
    nap(0.4)


def collapse_left_panel(pg, kind):
    """Toggle off the left nav (Grafana) / sidebar (Confluence) to maximize content."""
    names = {
        "grafana": ["Close menu", "Collapse menu", "Toggle menu"],
        "confluence": ["Collapse sidebar", "Collapse navigation", "Hide sidebar"],
    }[kind]
    for name in names:
        try:
            loc = pg.get_by_role("button", name=name)
            if loc.count() == 0:
                loc = pg.get_by_text(name, exact=True)
            loc = loc.filter(visible=True)
            if loc.count():
                page_click(pg, loc.first)
                pg.wait_for_timeout(int(700 * SPEED))
                return True
        except Exception:
            continue
    print(f"  · ({kind}: left-panel toggle not found — leaving it open)")
    return False


def view_grafana(d, bot):
    """Open the dashboard in Grafana, collapse the left nav to maximize space, and
    scroll the full dashboard smoothly & gradually in the new tab."""
    link = bot.locator('a.open:has-text("Grafana")')
    if link.count() == 0:
        print("  · (no 'Open in Grafana' link found — skipping Grafana view)")
        return
    link = link.last
    try:
        link.scroll_into_view_if_needed(timeout=10000)
    except Exception:
        pass
    nap(0.6)
    try:
        with d.page.context.expect_page(timeout=20000) as pop:
            d.click(link, caption="Open the dashboard in Grafana", settle=0.3)
        graf = pop.value
    except PWTimeout:
        print("  · (Grafana tab did not open — skipping)")
        return
    try:
        graf.wait_for_load_state("domcontentloaded", timeout=30000)
    except Exception:
        pass
    graf.bring_to_front()
    graf.wait_for_timeout(int(4500 * SPEED))    # let Grafana render the panels
    collapse_left_panel(graf, "grafana")         # hide the left nav → full-width content
    graf.wait_for_timeout(int(1500 * SPEED))     # let panels reflow
    # A single, static subtitle — reads as the freshly-built dashboard, not "scrolling".
    cap(graf, "The dashboard the agent just built")
    nap(1.2)
    scroll_sections(graf, "grafana", pause=2.6)  # scroll to each section, then pause to read
    graf.wait_for_timeout(int(1200 * SPEED))
    cap(graf, "")
    try:
        graf.close()
    except Exception:
        pass
    d.page.bring_to_front()
    nap(0.8)


def answer_for(question: str) -> str:
    """Pick a relevant, data-specific answer for one of the agent's import questions
    (the data is event-level Lucky Wheel campaign tracking). Falls back to a general
    but still on-topic statement so an answer is never off-topic."""
    s = (question or "").lower()
    table = [
        (("thời gian", "ngày", "giờ", "timestamp", "múi giờ", "time"),
         "Mốc thời gian theo múi giờ Việt Nam (UTC+7); cần phân tích theo ngày và theo giờ trong ngày."),
        (("phần thưởng", "reward", "quà", "giải", "trúng"),
         "reward_type là loại phần thưởng trao cho người chơi; reward_amount là giá trị/mệnh giá tương ứng."),
        (("kênh", "channel", "nguồn", "source"),
         "Kênh là nơi người dùng tham gia (app, web, đối tác) — dùng để so sánh hiệu quả theo từng kênh."),
        (("trạng thái", "status", "mã", "code", "lỗi", "error"),
         "Mã trạng thái thể hiện kết quả xử lý mỗi lượt: thành công hoặc các loại lỗi."),
        (("sự kiện", "event", "hành động", "action", "loại"),
         "Mỗi dòng là một sự kiện của người dùng (quay thưởng / nhận thưởng); event_type phân loại hành động."),
        (("người dùng", "user", "khách", "định danh", "id"),
         "user_id định danh người chơi; một người dùng có thể phát sinh nhiều lượt."),
        (("đơn vị", "currency", "giá trị", "vnd", "tiền", "amount", "mệnh giá"),
         "Giá trị phần thưởng tính bằng điểm hoặc VND tùy cấu hình của chiến dịch."),
    ]
    for keys, ans in table:
        if any(k in s for k in keys):
            return ans
    return REVIEW_ANSWER


def run(d: Demo):
    page = d.page

    # 1) Landing page -------------------------------------------------------- #
    d.caption("Opening the Data Analyst Assistant")
    page.goto(BASE_URL, wait_until="domcontentloaded", timeout=60000)
    d.wait_visible("#view-landing.on", timeout_s=30)
    nap(4.0)  # let the hero animation settle — pause ~4s as requested

    d.caption("A team of agents turns your data into dashboards & reports")
    max_top = d.scroll_height("#view-landing")
    # Scroll down slowly in a few human-like segments, pausing to "read".
    for frac in (0.28, 0.55, 0.82, 1.0):
        d.smooth_scroll("#view-landing", max_top * frac, duration_ms=int(2000 * SPEED))
        nap(1.6)
    nap(1.0)
    d.caption("Let's try it — back to the top")
    d.smooth_scroll("#view-landing", 0, duration_ms=int(1600 * SPEED))
    nap(1.2)

    if checkpoint("scroll"):
        d.caption("Smoke test complete (landing + scroll)")
        nap(2.0)
        return

    # 2) Get started + create an account ------------------------------------ #
    get_started = page.locator(".land-hero").get_by_role("button", name="Get started")
    if get_started.count() == 0:
        get_started = page.get_by_role("button", name="Get started").first
    d.click(get_started, caption="Click ‘Get started’")
    d.wait_visible("#view-login.on", timeout_s=20)
    nap(0.8)

    if checkpoint("login"):
        d.caption("Reached the sign-in screen (smoke test stop)")
        nap(2.5)
        return

    d.caption("Create a new account")
    d.type_text(page.locator("#login-user"), USERNAME, caption="Pick a username")
    d.type_text(page.locator("#login-pass"), PASSWORD, caption="Choose a password")
    d.click(page.get_by_role("button", name="Create account"), caption="Create the account")
    # A brand-new account (0 projects) lands directly on the new-project wizard.
    d.wait_visible("#view-newproject.on", timeout_s=30)
    d.wait_visible("#np-name", timeout_s=20)
    nap(1.0)

    if checkpoint("account"):
        d.caption(f"Account created: {USERNAME}")
        nap(2.5)
        return

    # 3) New project: name --------------------------------------------------- #
    d.type_text(
        page.locator("#np-name"),
        PROJECT_NAME,
        caption="Name the project",
        delay=45,
    )
    nap(0.5)
    # The "Continue / Tiếp tục" button lives next to the name input.
    d.click(page.locator(".np-input-row button.primary"), caption="Continue")
    page.wait_for_selector(".np-opts", state="visible", timeout=15000)
    nap(0.8)

    # 4) New project: language = Tiếng Việt ---------------------------------- #
    d.click(
        page.locator(".np-opts").get_by_role("button", name="Tiếng Việt"),
        caption="Select ‘Tiếng Việt’ as the project language",
    )
    d.wait_visible("#np-create", timeout_s=15)
    nap(0.8)

    # 5) Open the workspace & upload the CSV --------------------------------- #
    d.click(page.locator("#np-create"), caption="Open the workspace")
    d.wait_visible("#tab-sources.on", timeout_s=25)
    nap(1.0)

    if not os.path.exists(CSV_PATH):
        raise FileNotFoundError(
            f"CSV not found: {CSV_PATH}\nSet DEMO_CSV to the correct path."
        )

    d.caption("Upload the campaign CSV from Downloads")
    upload_btn = page.get_by_role("button", name="Upload a file")
    if upload_btn.count() == 0:  # fall back to the dropzone if the onboarding card isn't shown
        upload_btn = page.locator(".dropzone")
    # pickUpload() programmatically clicks the hidden <input type=file>, which
    # Playwright intercepts as a file chooser.
    with page.expect_file_chooser(timeout=15000) as fc_info:
        d.click(upload_btn, caption="Upload a file", settle=0.2)
    fc_info.value.set_files(CSV_PATH)
    print(f"  · uploading {os.path.basename(CSV_PATH)} "
          f"({os.path.getsize(CSV_PATH)/1_048_576:.0f} MB) — this can take a while…")

    # 6) Review import structure form ---------------------------------------- #
    d.caption("Uploading & analyzing the file…")
    page.wait_for_selector("#m-review.open", state="visible", timeout=T_IMPORT * 1000)
    nap(1.2)
    d.caption("The agent proposes a structure — review & complete the form")

    # Answer each of the agent's questions with a RELEVANT, data-specific reply:
    # read the question text and pick a fitting answer (not a one-size-fits-all line).
    q_texts = page.evaluate(
        """() => [...document.querySelectorAll('#rv-questions input')].map(inp => {
            const prev = inp.previousElementSibling;
            return prev ? (prev.textContent || '').trim() : '';
        })"""
    )
    questions = page.locator("#rv-questions input")
    for i in range(questions.count()):
        qt = q_texts[i] if i < len(q_texts) else ""
        d.type_text(questions.nth(i), answer_for(qt), delay=22)
    notes = page.locator("#rv-notes")
    if notes.count():
        d.type_text(notes, REVIEW_NOTES, caption="Add a note for the agent", delay=22)
    d.click(page.locator("#rv-go"), caption="Import with this structure")

    # 7) Curator conversation: read docs from Confluence --------------------- #
    d.caption("Importing into the database…")
    # After import the curator conversation opens with next-step chips.
    page.wait_for_selector(".chip.conf", state="visible", timeout=T_IMPORT * 1000)
    nap(1.5)

    d.click(
        page.locator(".chip.conf").first,
        caption="Choose ‘Read data docs from Confluence’",
    )
    # The chip prefills the composer; append the Confluence link and send.
    nap(0.6)
    d.caption("Paste the Confluence link")
    d.hover(page.locator("#input"))
    page.locator("#input").click()
    page.keyboard.press("End")
    page.keyboard.type(CONFLUENCE_URL, delay=12)
    nap(0.8)
    page.keyboard.press("Enter")
    d.caption("The agent is reading the Confluence documentation…")
    d.wait_agent_reply(T_CONFLUENCE)
    nap(1.0)
    d.caption("What the agent learned from the Confluence docs")
    d.read_latest_reply()   # let the viewer read the agent's summary fully

    # 8a) View the knowledge document the agent just updated from Confluence ---- #
    bot = d.last_bot_bubble()
    kn_btn = bot.locator(".act-toggle", has_text="tri thức")
    if kn_btn.count() == 0:
        kn_btn = bot.locator("button", has_text="tri thức")
    if kn_btn.count():
        d.click(kn_btn.first, caption="See what the agent learned — open the knowledge document")
        try:
            page.wait_for_selector("#m-knowledge.open", state="visible", timeout=15000)
            page.wait_for_selector("#kn-view", state="visible", timeout=10000)
            nap(1.5)
            d.caption("The knowledge document — built from the data + Confluence")
            rng = d.scroll_height("#kn-view")
            for f in (0.34, 0.68, 1.0):
                d.smooth_scroll("#kn-view", rng * f, duration_ms=int(1700 * SPEED))
                nap(1.4)
            d.smooth_scroll("#kn-view", 0, duration_ms=int(1400 * SPEED))
            nap(0.8)
            cb = page.locator("#m-knowledge").get_by_role("button", name="Close")
            if cb.count():
                d.click(cb.last, caption="Close")
            else:
                page.evaluate("() => window.closeModal && closeModal('m-knowledge')")
            nap(0.8)
        except PWTimeout:
            print("  · (knowledge modal didn't open — skipping scroll)")
    else:
        print("  · (no 'updated knowledge document' button — skipping)")

    # 8) Build the recommended overview dashboard ---------------------------- #
    d.caption("Pick the recommended overview dashboard")
    bot = d.last_bot_bubble()
    prefer = ("tổng quan", "overview", "toàn cảnh", "tổng hợp")
    avoid = ("confluence", "báo cáo", "report")
    target = None
    try:
        # Wait briefly for a dashboard-suggestion chip in the latest reply.
        bot.locator(".chip.dash").first.wait_for(state="visible", timeout=20000)
        dash_chips = bot.locator(".chip.dash")
        fallback = None
        for i in range(dash_chips.count()):
            txt = (dash_chips.nth(i).inner_text() or "").strip().lower()
            if any(a in txt for a in avoid):
                continue
            if fallback is None:
                fallback = dash_chips.nth(i)
            if any(p in txt for p in prefer):
                target = dash_chips.nth(i)
                break
        target = target or fallback or dash_chips.first
    except PWTimeout:
        target = None

    if target is not None:
        d.click(target, caption="Build the overview dashboard")
    else:
        # No suggestion chip — just ask for it directly in the composer.
        d.caption("Ask the agent to build an overview dashboard")
        d.type_text(
            page.locator("#input"),
            "Xây dựng dashboard tổng quan các chỉ số chính trong dữ liệu của tôi",
            delay=25,
        )
        page.keyboard.press("Enter")
    d.caption("The agent team is building & QA-checking the dashboard…")
    d.wait_agent_reply(T_DASH)

    # 9) View the built dashboard -------------------------------------------- #
    d.caption("The dashboard is ready — let's look at it")
    bot = d.last_bot_bubble()
    dash_card = bot.locator(".dash-card").last
    try:
        dash_card.scroll_into_view_if_needed(timeout=10000)
    except Exception:
        pass
    nap(1.0)
    verify_btn = bot.get_by_role("button", name="Verify panels")
    if verify_btn.count():
        d.click(verify_btn.first, caption="Open the live, QA-verified panels")
        nap(1.5)
        # Slowly scroll through the rendered panels.
        for frac in (0.4, 0.8, 1.0):
            d.smooth_scroll("#messages", d.scroll_height("#messages") * frac, duration_ms=int(1600 * SPEED))
            nap(1.5)
    else:
        d.hover(dash_card)
        nap(2.0)

    # 9b) Click into the live Grafana dashboard and scroll through it slowly.
    bot = d.last_bot_bubble()
    view_grafana(d, bot)

    # 9c) Collaborate with the agent — a follow-up question for insights -------- #
    d.caption("Collaborate with the agent — ask a follow-up question")
    followup = os.environ.get(
        "DEMO_FOLLOWUP",
        "Cho tôi vài insight chính từ dữ liệu Lucky Wheel này — theo kênh và loại phần thưởng.",
    )
    d.type_text(page.locator("#input"), followup, caption="Ask for insights", delay=22)
    nap(0.5)
    page.keyboard.press("Enter")
    d.caption("The agent is analyzing and answering…")
    d.wait_agent_reply(T_DASH)
    nap(1.0)
    d.caption("Read the agent's full answer")
    d.read_latest_reply()   # show the whole reply start→end, not just the bottom
    nap(1.0)

    # 10) Create a Confluence report ----------------------------------------- #
    d.caption("Turn this dashboard into a Confluence document")
    # The report chip lives on the earlier *dashboard* reply (the latest reply is the
    # insights answer), so search ALL bot bubbles, most-recent first.
    report_chip = None
    all_chips = page.locator(".msg-row.bot:not(#typing-row) .chip.dash")
    try:
        all_chips.first.wait_for(state="visible", timeout=20000)
        n = all_chips.count()
        for i in range(n - 1, -1, -1):
            txt = (all_chips.nth(i).inner_text() or "").strip().lower()
            if "confluence" in txt or "báo cáo" in txt or "report" in txt:
                report_chip = all_chips.nth(i)
                break
    except PWTimeout:
        report_chip = None

    if report_chip is not None:
        d.click(report_chip, caption="Create a Confluence report")
    else:
        d.type_text(
            page.locator("#input"),
            "Tạo báo cáo Confluence từ dashboard này",
            caption="Ask for a Confluence report",
            delay=25,
        )
        page.keyboard.press("Enter")
    d.caption("The agent is writing the Confluence document…")
    d.wait_agent_reply(T_REPORT)

    # 11) Open the created document ------------------------------------------ #
    d.caption("The document is published — open it")
    bot = d.last_bot_bubble()
    doc_link = bot.locator('a.open:has-text("Confluence")')
    if doc_link.count() == 0:
        doc_link = bot.locator('a[href*="atlassian"]')
    doc_link = doc_link.last
    doc_link.scroll_into_view_if_needed(timeout=10000)
    nap(0.8)
    # The link opens in a new tab — capture it and slowly scroll the whole report.
    try:
        with page.context.expect_page(timeout=20000) as pop_info:
            d.click(doc_link, caption="Open the Confluence document")
        doc_page = pop_info.value
        doc_page.wait_for_load_state("domcontentloaded", timeout=30000)
        doc_page.bring_to_front()
        doc_page.wait_for_timeout(int(4000 * SPEED))  # let charts/macros render
        # best-effort: dismiss the Atlassian cookie banner so the report is unobstructed
        for label in ("Accept all cookies", "Only necessary cookies", "Accept all"):
            try:
                btn = doc_page.get_by_role("button", name=label)
                if btn.count():
                    btn.first.click(timeout=2500)
                    doc_page.wait_for_timeout(500)
                    break
            except Exception:
                pass
        collapse_left_panel(doc_page, "confluence")   # hide the space sidebar → full-width report
        doc_page.wait_for_timeout(int(1200 * SPEED))
        # A single, static subtitle — reads as the freshly-created report, not "scrolling".
        cap(doc_page, "The Confluence report the agent just created")
        nap(1.2)
        scroll_sections(doc_page, "confluence", pause=2.8)  # scroll to each section, pause to read
        doc_page.wait_for_timeout(int(1200 * SPEED))
        cap(doc_page, "")
    except PWTimeout:
        # No popup (e.g. blocked) — at least the click is shown.
        nap(4.0)

    d.caption("End-to-end flow complete 🎉")
    nap(3.0)


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    print("Data Analyst Assistant — demo recorder")
    print(f"  url        : {BASE_URL}")
    print(f"  account    : {USERNAME} / {PASSWORD}")
    print(f"  project    : {PROJECT_NAME}")
    print(f"  csv        : {CSV_PATH}")
    print(f"  output dir : {OUT_DIR}")
    print(f"  headed     : {HEADED}   speed x{SPEED}   stop_after: {STOP_AFTER or '(full run)'}")
    print()

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=not HEADED,
            args=["--disable-blink-features=AutomationControlled", "--start-maximized"],
        )
        context = browser.new_context(
            viewport=VIEWPORT,
            device_scale_factor=1,
            record_video_dir=OUT_DIR,
            record_video_size=VIEWPORT,
            locale="vi-VN",
        )
        context.add_init_script(OVERLAY_JS)
        page = context.new_page()
        page.set_default_timeout(30000)
        d = Demo(page)

        video_paths = []
        try:
            run(d)
            print("\n✅ Demo flow finished.")
        except Exception as exc:
            print(f"\n❌ Demo stopped: {type(exc).__name__}: {exc}")
            try:
                shot = os.path.join(OUT_DIR, "failure.png")
                page.screenshot(path=shot, full_page=False)
                print(f"   screenshot: {shot}")
            except Exception:
                pass
        finally:
            # Collect video handles before closing (path resolves after close).
            for pg in context.pages:
                try:
                    if pg.video:
                        video_paths.append(pg.video)
                except Exception:
                    pass
            context.close()
            browser.close()

        for v in video_paths:
            try:
                print(f"🎬 video: {v.path()}")
            except Exception:
                pass


if __name__ == "__main__":
    main()
