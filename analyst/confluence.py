"""Confluence wiki I/O + report rendering for the Data Analyst agent.

Self-contained feature module: the REST client (read + write), the storage-XHTML
builders (status/code/expand/callout/KPI/table/highlight), and the dependency-free
SVG chart renderer (charts are DRAWN from data, not screenshots). Depends only on
core (jlog, STYLE_GUIDE, _nice_max) + stdlib + httpx — never on app.py, so there is
no import cycle. The doc PIPELINE (drafter/reviewer/assemble) stays in app.py
because it needs the LLM + data-plane layers; it imports the builders from here.
"""
import asyncio
import datetime
import html as htmlmod
import math
import os
import re

import httpx

from core import jlog, STYLE_GUIDE, _nice_max


# Confluence (optional, read-only): when all three are set the planner may pull
# wiki pages as business context for answers/analyses/dashboards.
CONFLUENCE_URL = os.environ.get("CONFLUENCE_URL", "").rstrip("/")
CONFLUENCE_EMAIL = os.environ.get("CONFLUENCE_EMAIL", "")
CONFLUENCE_API_KEY = os.environ.get("CONFLUENCE_API_KEY", "")
CONFLUENCE_SPACE_KEY = os.environ.get("CONFLUENCE_SPACE_KEY", "")  # default space for new docs
CONFLUENCE_DOC_CHARS = 12_000   # combined document text budget per chat turn


# --------------------------------------------- Confluence (optional wiki I/O)


def conf_enabled() -> bool:
    return bool(CONFLUENCE_URL and CONFLUENCE_EMAIL and CONFLUENCE_API_KEY)


async def conf_request(method: str, path: str, *, params: dict | None = None,
                       json_body: dict | None = None) -> dict:
    # Retry transient transport errors / 429 / 5xx with backoff (Confluence Cloud
    # rate-limits and occasionally 5xx); 4xx is surfaced immediately (not transient).
    delay, last_exc = 0.6, None
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.request(
                    method, CONFLUENCE_URL + path, params=params, json=json_body,
                    auth=(CONFLUENCE_EMAIL, CONFLUENCE_API_KEY),
                    headers={"Accept": "application/json"},
                )
            if (resp.status_code == 429 or resp.status_code >= 500) and attempt < 2:
                await asyncio.sleep(delay); delay *= 2; continue
            if resp.status_code >= 400:
                raise RuntimeError(f"confluence {method} {path} -> {resp.status_code}: {resp.text[:300]}")
            return resp.json() if resp.content else {}
        except (httpx.TransportError, httpx.TimeoutException) as e:
            last_exc = e
            if attempt < 2:
                await asyncio.sleep(delay); delay *= 2; continue
            raise
    raise last_exc  # pragma: no cover


async def conf_get(path: str, params: dict | None = None) -> dict:
    return await conf_request("GET", path, params=params)


def conf_storage_text(xhtml: str) -> str:
    """Confluence 'storage' XHTML → readable plain text: headings become
    markdown, table cells pipe-separated. Regex-level fidelity is enough for
    prompt context (we never render this back)."""
    s = re.sub(r"(?is)<ac:parameter[^>]*>.*?</ac:parameter>", " ", xhtml)
    s = re.sub(r"(?i)</t[dh]>", " | ", s)
    s = re.sub(r"(?i)<h([1-6])[^>]*>", lambda m: "\n" + "#" * int(m.group(1)) + " ", s)
    s = re.sub(r"(?i)<li[^>]*>", "\n- ", s)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</(p|div|li|tr|h[1-6]|table|ul|ol|blockquote)>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = htmlmod.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r" ?\n ?", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


async def conf_fetch_page(page_id: str) -> dict | None:
    pid = re.sub(r"\D", "", str(page_id))
    if not pid:
        return None
    j = await conf_get(f"/api/v2/pages/{pid}", {"body-format": "storage"})
    text = conf_storage_text(((j.get("body") or {}).get("storage") or {}).get("value") or "")
    link = (j.get("_links") or {}).get("webui") or ""
    return {"id": pid, "title": j.get("title") or f"page {pid}",
            "url": CONFLUENCE_URL + link if link.startswith("/") else link,
            "text": text}


async def conf_search_pages(query: str, limit: int = 3) -> list[dict]:
    q = re.sub(r'["\\]', " ", query).strip()[:150]
    j = await conf_get("/rest/api/search",
                       {"cql": f'type=page and siteSearch ~ "{q}"', "limit": limit})
    out = []
    for r in (j.get("results") or [])[:limit]:
        c = r.get("content") or {}
        if c.get("id"):
            out.append({"id": str(c["id"]), "title": c.get("title") or ""})
    return out


def _conf_query_page_id(query: str) -> str | None:
    """Extract a page id from a confluence_query when the user gave one directly:
    a /pages/<id> URL, a 'page id 66014' phrase, or a bare numeric id."""
    m = (re.search(r"/pages/(\d+)", query)
         or re.search(r"\bpage\s*id\D{0,4}(\d{3,})", query, re.I)
         or re.fullmatch(r"\s*(\d{3,})\s*", query))
    return m.group(1) if m else None


async def conf_doc_context(query: str, job: dict | None = None) -> str:
    """Resolve a confluence_query (a page id/URL, or search keywords) into a
    prompt-ready block of document text. '' when nothing matches — Confluence
    being down must never break the analysis itself."""
    try:
        pid = _conf_query_page_id(query)
        pages = [{"id": pid}] if pid else await conf_search_pages(query, limit=3)
        budget = CONFLUENCE_DOC_CHARS
        parts: list[str] = []
        for p in pages:
            if budget < 800:
                break
            try:
                page = await conf_fetch_page(p["id"])
            except Exception as e:
                jlog(job, f"📄 Confluence page {p.get('id')} failed: {str(e)[:80]}")
                continue
            if not page or not page["text"]:
                continue
            take = page["text"][:budget]
            budget -= len(take)
            jlog(job, f"📄 read Confluence page: {page['title']} ({len(take):,} chars)")
            parts.append(f"--- {page['title']} ({page['url']}) ---\n{take}")
        if not parts:
            jlog(job, f"📄 no Confluence document matched: {query[:80]}")
            return ""
        return ("CONFLUENCE DOCUMENTS (read live from the team's wiki for this request — "
                "authoritative business context; combine it with the SQL data and attribute "
                "document facts to the document):\n" + "\n\n".join(parts))
    except Exception as e:
        jlog(job, f"📄 Confluence unavailable: {str(e)[:100]}")
        return ""


# --------------------------------------------- Confluence write + chart rebuild

_conf_space_cache: dict[str, str] = {}


async def conf_space_id(space_key: str | None = None) -> tuple[str, str]:
    """Resolve a space KEY to its numeric id (v2 write API needs the id).
    Falls back to the configured default, then to the first available space."""
    key = (space_key or CONFLUENCE_SPACE_KEY or "").strip()
    if key and key in _conf_space_cache:
        return _conf_space_cache[key], key
    if key:
        res = (await conf_get("/api/v2/spaces", {"keys": key, "limit": 1})).get("results") or []
        if res:
            _conf_space_cache[key] = res[0]["id"]
            return res[0]["id"], res[0]["key"]
    res = (await conf_get("/api/v2/spaces", {"limit": 1})).get("results") or []
    if not res:
        raise RuntimeError("no Confluence space available to write to")
    _conf_space_cache[res[0]["key"]] = res[0]["id"]
    return res[0]["id"], res[0]["key"]


def _conf_page_url(j: dict) -> str:
    link = (j.get("_links") or {}).get("webui") or ""
    if not link:
        return CONFLUENCE_URL
    return CONFLUENCE_URL + link if link.startswith("/") else link


async def conf_create_page(title: str, storage: str, space_key: str | None = None,
                           parent_id: str | None = None) -> dict:
    sid, skey = await conf_space_id(space_key)
    title = (title or "Untitled").strip()[:240]
    body = {"spaceId": sid, "status": "current", "title": title,
            "body": {"representation": "storage", "value": storage}}
    if parent_id:
        pp = re.sub(r"\D", "", str(parent_id))
        if pp:
            body["parentId"] = pp
    try:
        j = await conf_request("POST", "/api/v2/pages", json_body=body)
    except RuntimeError as e:
        # title clashes are the common 400 — Confluence requires unique titles per space
        if "title" in str(e).lower() or "400" in str(e):
            body["title"] = (title[:225] + f" — {datetime.date.today().isoformat()}")[:240]
            j = await conf_request("POST", "/api/v2/pages", json_body=body)
        else:
            raise
    return {"id": str(j["id"]), "title": j.get("title") or title,
            "space_key": skey, "url": _conf_page_url(j)}


async def conf_update_page(page_id: str, storage: str, title: str | None = None) -> dict:
    pid = re.sub(r"\D", "", str(page_id))
    cur = await conf_get(f"/api/v2/pages/{pid}", {"body-format": "storage"})
    ver = ((cur.get("version") or {}).get("number") or 1) + 1
    body = {"id": pid, "status": "current",
            "title": (title or cur.get("title") or "Untitled").strip()[:240],
            "version": {"number": ver, "message": "Updated by Data Analyst Agent"},
            "body": {"representation": "storage", "value": storage}}
    j = await conf_request("PUT", f"/api/v2/pages/{pid}", json_body=body)
    return {"id": pid, "title": j.get("title") or body["title"], "url": _conf_page_url(j)}


async def conf_upload_attachment(page_id: str, filename: str, data: bytes,
                                 mime: str = "image/svg+xml") -> bool:
    """Create-or-update an attachment on a page (PUT upserts by filename, so this
    is safe to re-run on report updates). Retried: a single transient failure
    here would otherwise leave a chart stale or missing on the published page."""
    pid = re.sub(r"\D", "", str(page_id))
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=40.0) as client:
                resp = await client.put(
                    CONFLUENCE_URL + f"/rest/api/content/{pid}/child/attachment",
                    auth=(CONFLUENCE_EMAIL, CONFLUENCE_API_KEY),
                    headers={"X-Atlassian-Token": "no-check"},
                    files={"file": (filename, data, mime)}, data={"minorEdit": "true"})
            if resp.status_code < 400:
                return True
        except Exception:
            pass
        if attempt < 2:
            await asyncio.sleep(1.5 * (attempt + 1))
    return False


async def conf_upload_images(page_id: str, images: list, job: dict | None = None) -> int:
    n = 0
    for fname, data, mime in images or []:
        try:
            if await conf_upload_attachment(page_id, fname, data, mime):
                n += 1
            else:
                jlog(job, f"📎 attachment {fname} upload returned an error")
        except Exception as e:
            jlog(job, f"📎 attachment {fname} failed: {str(e)[:80]}")
    return n


async def conf_page_text(page_id: str) -> dict | None:
    """Read an existing page's current title + plain text (for updates)."""
    try:
        page = await conf_fetch_page(page_id)
    except Exception:
        return None
    return page


# ---- storage-format (XHTML) builders --------------------------------------
# Grafana panels are rebuilt as SVG charts WE DRAW (not screenshots), uploaded as
# page attachments and embedded via <ac:image>. The native Confluence "chart"
# macro was abandoned: its plugin (confluence.extra.chart) only renders the chart
# image at EDITOR-SAVE time, so a page created through the REST storage API shows
# no chart at all (verified — body.export_view contained only the data table and
# the user saw the raw macro syntax). An uploaded image renders in EVERY context
# (view, export, PDF) with no client-side JS. The data table is still shown below
# each chart so the exact numbers are always present.

# Viz types that become an embedded chart image (others → KPI value or table only).
_CHARTABLE_VIZ = {"timeseries", "barchart", "piechart", "bargauge", "histogram"}


def _cx(s) -> str:
    return htmlmod.escape("" if s is None else str(s), quote=True)


def _cx_inline(s: str) -> str:
    """Escape, then re-apply a safe markdown subset (**bold**, `code`, ==highlight==)."""
    s = _cx(s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"==(.+?)==", r'<span style="background-color:#FFF59D">\1</span>', s)
    s = re.sub(r"`(.+?)`", r"<code>\1</code>", s)
    return s


def _humanize_col(name) -> str:
    """Turn a raw SQL column alias into a friendly header for reports — but leave
    already-friendly labels (spaces, any uppercase, non-ASCII) untouched. So
    'max_actions' -> 'Max actions', while 'Số hành động' / 'Metric' pass through."""
    s = str(name or "").strip()
    if not s or " " in s or any(c.isupper() for c in s):
        return s
    s = s.replace("_", " ").strip()
    return (s[:1].upper() + s[1:]) if s else s


def _cx_table_rows(columns: list, rows: list, max_rows: int) -> str:
    head = "".join(f"<th>{_cx(_humanize_col(c))}</th>" for c in columns)
    body = "".join(
        "<tr>" + "".join(f"<td>{_cx(v)}</td>" for v in row) + "</tr>"
        for row in rows[:max_rows])
    return f"<table><tbody><tr>{head}</tr>{body}</tbody></table>"


def cx_table(columns: list, rows: list, max_rows: int = 40) -> str:
    t = _cx_table_rows(columns, rows, max_rows)
    if len(rows) > max_rows:
        t += f"<p><em>… {len(rows) - max_rows:,} more rows</em></p>"
    return t


# ---- dependency-free SVG chart renderer (drawn from the data, not a screenshot)
_SC_W, _SC_H = 760, 430
_SC_AXIS, _SC_GRID, _SC_INK = "#8A93A6", "#E3E7EF", "#2B3140"


def _sc_palette() -> tuple[str, list[str]]:
    # Track the live design-standard palette; pad with extra hues for pie/many series.
    accents = list(STYLE_GUIDE.get("accents") or ["#3B6FE0"])
    accents += ["#4FA877", "#D46A62", "#3FA0C8", "#B0863C"]
    return STYLE_GUIDE.get("primary", "#3B6FE0"), list(dict.fromkeys(accents))


def _sc_num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        try:
            return float(str(v).replace(",", "").strip())
        except (TypeError, ValueError):
            return None


def _sc_fmt(v) -> str:
    if v is None:
        return ""
    a = abs(v)
    for div, suf in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if a >= div:
            return (f"{v / div:.1f}".rstrip("0").rstrip(".")) + suf
    if a >= 1 or v == 0:
        return f"{v:.0f}" if float(v).is_integer() else f"{v:.1f}"
    return f"{v:.2f}".rstrip("0").rstrip(".")


def _sc_trim(s, n: int) -> str:
    s = str(s)
    return s if len(s) <= n else s[: n - 1] + "…"


def _sc_series(columns: list, rows: list):
    """First column = category/x labels; each mostly-numeric remaining column = a series."""
    cats = [str(r[0]) if r and r[0] is not None else "" for r in rows]
    series = []
    for ci in range(1, len(columns)):
        vals = [_sc_num(r[ci]) if ci < len(r) else None for r in rows]
        if sum(1 for v in vals if v is not None) >= max(1, len(vals) // 2):
            series.append((str(columns[ci]), [v if v is not None else 0.0 for v in vals]))
    return cats, series


def _sc_open(title: str) -> list[str]:
    s = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{_SC_W}" height="{_SC_H}" '
         f'viewBox="0 0 {_SC_W} {_SC_H}" font-family="Inter,Segoe UI,Arial,sans-serif">',
         f'<rect width="{_SC_W}" height="{_SC_H}" rx="10" fill="#ffffff"/>']
    if title:
        s.append(f'<text x="20" y="28" font-size="16" font-weight="700" '
                 f'fill="{_SC_INK}">{_cx(_sc_trim(title, 64))}</text>')
    return s


def _sc_legend(s: list, x: float, y: float, items: list):
    for i, (name, color) in enumerate(items):
        yy = y + i * 20
        s.append(f'<rect x="{x}" y="{yy}" width="11" height="11" rx="2" fill="{color}"/>')
        s.append(f'<text x="{x + 17}" y="{yy + 10}" font-size="11.5" fill="{_SC_INK}">'
                 f'{_cx(_sc_trim(name, 18))}</text>')


def _sc_grid_y(s: list, x0, x1, top, bottom, mx):
    for i in range(5):
        val = mx * i / 4
        yy = bottom - (bottom - top) * i / 4
        s.append(f'<line x1="{x0}" y1="{yy:.1f}" x2="{x1}" y2="{yy:.1f}" stroke="{_SC_GRID}" stroke-width="1"/>')
        s.append(f'<text x="{x0 - 8}" y="{yy + 4:.1f}" font-size="10.5" text-anchor="end" '
                 f'fill="{_SC_AXIS}">{_cx(_sc_fmt(val))}</text>')


def _sc_mix(c1: str, c2: str, t: float) -> str:
    """Linear blend between two #rrggbb colours (t=0 → c1, t=1 → c2)."""
    t = 0.0 if t < 0 else 1.0 if t > 1 else t

    def _rgb(c):
        c = c.lstrip("#")
        return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    (r1, g1, b1), (r2, g2, b2) = _rgb(c1), _rgb(c2)
    return f"#{round(r1+(r2-r1)*t):02x}{round(g1+(g2-g1)*t):02x}{round(b1+(b2-b1)*t):02x}"


def _sc_heat_color(t: float, lo: str, mid: str, hi: str) -> str:
    """Map a 0..1 intensity to the heatmap ramp: light (low) → brand (mid) →
    deep/bold (high). The old single light→brand blend topped out at a mid blue,
    so peak cells never read as bold and high values were hard to tell from
    middling ones. A two-segment ramp pushes the top half toward a deep tone so
    high values stand out, while low cells stay light and legible."""
    t = 0.0 if t < 0 else 1.0 if t > 1 else t
    return _sc_mix(lo, mid, t / 0.5) if t <= 0.5 else _sc_mix(mid, hi, (t - 0.5) / 0.5)


_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_HOUR_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}):")


def _sc_xlabel(s: str) -> str:
    """Shorten an ISO date to MM-DD for a compact x-axis tick."""
    m = _DATE_RE.match(str(s))
    return f"{m.group(2)}-{m.group(3)}" if m else str(s)


def _sc_heatmap(title: str, columns: list, rows: list) -> str | None:
    """Render a 2-D heatmap image. Two accepted shapes:
      • wide  : col0 = x labels, every other column = a y bucket (its name) → cell value
      • 2-col : (timestamp, count) → x = date, y = hour-of-day (00h..23h), cell = count
    Returns None when the data isn't heatmap-shaped (caller falls back to a table)."""
    xlabels: list[str] = []
    ylabels: list[str] = []
    grid: list[list] = []  # grid[y][x]

    if len(columns) >= 3:
        xlabels = [str(r[0]) if r and r[0] is not None else "" for r in rows][:48]
        raw_y = [str(c) for c in columns[1:]][:48]
        ylabels = ([f"{int(y):02d}h" for y in raw_y]
                   if all(re.fullmatch(r"\d{1,2}", y) for y in raw_y) else raw_y)
        grid = [[_sc_num(rows[x][y + 1]) if (x < len(rows) and y + 1 < len(rows[x])) else None
                 for x in range(len(xlabels))] for y in range(len(ylabels))]
    elif len(columns) == 2:
        cells: dict = {}
        dates: list[str] = []
        seen: set = set()
        for r in rows:
            m = _HOUR_TS_RE.search(str(r[0]) if r and r[0] is not None else "")
            v = _sc_num(r[1]) if len(r) > 1 else None
            if not m or v is None:
                continue
            d, h = m.group(1), int(m.group(2))
            if d not in seen:
                seen.add(d); dates.append(d)
            cells[(d, h)] = (cells.get((d, h)) or 0) + v
        if not cells:
            return None
        xlabels = dates[:60]
        ylabels = [f"{h:02d}h" for h in range(24)]
        grid = [[cells.get((d, h)) for d in xlabels] for h in range(24)]
    else:
        return None

    flat = [v for row in grid for v in row if v is not None]
    if not xlabels or not ylabels or not flat:
        return None
    mx = max(flat) or 1.0
    primary, _ = _sc_palette()
    lo = "#EAF0FB"                          # near-zero: very light brand tint
    hi = _sc_mix(primary, "#0A1A3A", 0.55)  # high end: deep, bold (darkened brand)

    s = _sc_open(title)
    top, bottom, left, right = 52, _SC_H - 66, 64, _SC_W - 96
    nX, nY = len(xlabels), len(ylabels)
    cw, ch = (right - left) / nX, (bottom - top) / nY
    for yi in range(nY):
        yy = top + ch * yi
        for xi in range(nX):
            v = grid[yi][xi]
            xx = left + cw * xi
            # exponent ~0.85 (was 0.7) stops over-brightening low cells so the
            # ramp's contrast is spent where it matters — separating the highs.
            fill = "#F1F3F8" if v is None else _sc_heat_color((v / mx) ** 0.85, lo, primary, hi)
            s.append(f'<rect x="{xx:.1f}" y="{yy:.1f}" width="{cw + 0.8:.1f}" '
                     f'height="{ch + 0.8:.1f}" fill="{fill}"/>')
    ystep = 1 if nY <= 14 else 2
    for yi in range(0, nY, ystep):
        yy = top + ch * yi + ch / 2 + 3
        s.append(f'<text x="{left - 8}" y="{yy:.1f}" font-size="10" text-anchor="end" '
                 f'fill="{_SC_AXIS}">{_cx(_sc_trim(ylabels[yi], 9))}</text>')
    rot = nX > 8 or any(len(x) > 6 for x in xlabels)
    xstep = 1 if nX <= 16 else max(1, nX // 14)
    for xi in range(0, nX, xstep):
        cx = left + cw * xi + cw / 2
        lbl = _sc_trim(_sc_xlabel(xlabels[xi]), 12)
        if rot:
            s.append(f'<text x="{cx:.1f}" y="{bottom + 12:.1f}" font-size="9.5" text-anchor="end" '
                     f'fill="{_SC_AXIS}" transform="rotate(-40 {cx:.1f} {bottom + 12:.1f})">{_cx(lbl)}</text>')
        else:
            s.append(f'<text x="{cx:.1f}" y="{bottom + 14:.1f}" font-size="10" text-anchor="middle" '
                     f'fill="{_SC_AXIS}">{_cx(lbl)}</text>')
    # vertical colour scale (low → high)
    bx = right + 22
    seg = (bottom - top) / 40
    for i in range(40):
        yy = bottom - seg * (i + 1)
        s.append(f'<rect x="{bx}" y="{yy:.1f}" width="12" height="{seg + 0.8:.1f}" '
                 f'fill="{_sc_heat_color(i / 39, lo, primary, hi)}"/>')
    s.append(f'<text x="{bx + 16}" y="{top + 8:.0f}" font-size="9.5" fill="{_SC_AXIS}">{_cx(_sc_fmt(mx))}</text>')
    s.append(f'<text x="{bx + 16}" y="{bottom:.0f}" font-size="9.5" fill="{_SC_AXIS}">0</text>')
    s.append("</svg>")
    return "".join(s)


def _sc_bar_vertical(title, cats, series) -> str:
    primary, accents = _sc_palette()
    s = _sc_open(title)
    multi = len(series) > 1
    top, bottom, left = 50, _SC_H - 70, 56
    right = _SC_W - (150 if multi else 24)
    mx = _nice_max(max((max(v) for _n, v in series), default=1)) or 1
    _sc_grid_y(s, left, right, top, bottom, mx)
    n = len(cats)
    band = (right - left) / max(1, n)
    g = len(series)
    bw = band * 0.72 / max(1, g)
    rot = n > 6 or any(len(c) > 7 for c in cats)
    for i, cat in enumerate(cats):
        bx0 = left + band * i + band * 0.14
        for si, (_name, vals) in enumerate(series):
            v = vals[i]
            bh = (bottom - top) * (v / mx) if mx else 0
            bx = bx0 + si * bw
            color = (accents[si % len(accents)] if multi else primary)
            s.append(f'<rect x="{bx:.1f}" y="{bottom - bh:.1f}" width="{bw:.1f}" '
                     f'height="{bh:.1f}" rx="2" fill="{color}"/>')
            if not multi:
                s.append(f'<text x="{bx + bw / 2:.1f}" y="{bottom - bh - 5:.1f}" font-size="10.5" '
                         f'text-anchor="middle" fill="{_SC_INK}">{_cx(_sc_fmt(v))}</text>')
        cx = left + band * i + band / 2
        if rot:
            s.append(f'<text x="{cx:.1f}" y="{bottom + 14:.1f}" font-size="10.5" text-anchor="end" '
                     f'fill="{_SC_AXIS}" transform="rotate(-35 {cx:.1f} {bottom + 14:.1f})">'
                     f'{_cx(_sc_trim(cat, 16))}</text>')
        else:
            s.append(f'<text x="{cx:.1f}" y="{bottom + 16:.1f}" font-size="11" text-anchor="middle" '
                     f'fill="{_SC_AXIS}">{_cx(_sc_trim(cat, 14))}</text>')
    s.append(f'<line x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}" stroke="{_SC_AXIS}" stroke-width="1.2"/>')
    if multi:
        _sc_legend(s, right + 16, top, [(nm, accents[i % len(accents)]) for i, (nm, _v) in enumerate(series)])
    s.append("</svg>")
    return "".join(s)


def _sc_bar_horizontal(title, cats, series) -> str:
    primary, _ = _sc_palette()
    s = _sc_open(title)
    _name, vals = series[0]
    top, bottom, left, right = 50, _SC_H - 40, 150, _SC_W - 60
    mx = _nice_max(max(vals, default=1)) or 1
    n = len(cats)
    band = (bottom - top) / max(1, n)
    bh = band * 0.66
    for i, cat in enumerate(cats):
        v = vals[i]
        bw = (right - left) * (v / mx) if mx else 0
        by = top + band * i + (band - bh) / 2
        s.append(f'<rect x="{left}" y="{by:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="2" fill="{primary}"/>')
        s.append(f'<text x="{left - 8}" y="{by + bh / 2 + 4:.1f}" font-size="11" text-anchor="end" '
                 f'fill="{_SC_INK}">{_cx(_sc_trim(cat, 22))}</text>')
        s.append(f'<text x="{left + bw + 5:.1f}" y="{by + bh / 2 + 4:.1f}" font-size="10.5" '
                 f'fill="{_SC_AXIS}">{_cx(_sc_fmt(v))}</text>')
    s.append(f'<line x1="{left}" y1="{top}" x2="{left}" y2="{bottom}" stroke="{_SC_AXIS}" stroke-width="1.2"/>')
    s.append("</svg>")
    return "".join(s)


def _sc_line(title, cats, series) -> str:
    _primary, accents = _sc_palette()
    s = _sc_open(title)
    multi = len(series) > 1
    top, bottom, left = 50, _SC_H - 70, 56
    right = _SC_W - (150 if multi else 24)
    mx = _nice_max(max((max(v) for _n, v in series), default=1)) or 1
    _sc_grid_y(s, left, right, top, bottom, mx)
    n = len(cats)
    step = (right - left) / max(1, n - 1) if n > 1 else 0
    for si, (_name, vals) in enumerate(series):
        color = accents[si % len(accents)]
        pts = []
        for i, v in enumerate(vals):
            x = left + step * i if n > 1 else (left + right) / 2
            y = bottom - (bottom - top) * (v / mx) if mx else bottom
            pts.append(f"{x:.1f},{y:.1f}")
        s.append(f'<polyline fill="none" stroke="{color}" stroke-width="2.4" '
                 f'stroke-linejoin="round" points="{" ".join(pts)}"/>')
        for p in pts:
            x, y = p.split(",")
            s.append(f'<circle cx="{x}" cy="{y}" r="2.6" fill="{color}"/>')
    lblevery = max(1, n // 8)
    for i, cat in enumerate(cats):
        if i % lblevery and i != n - 1:
            continue
        x = left + step * i if n > 1 else (left + right) / 2
        s.append(f'<text x="{x:.1f}" y="{bottom + 16:.1f}" font-size="10" text-anchor="middle" '
                 f'fill="{_SC_AXIS}">{_cx(_sc_trim(cat, 12))}</text>')
    s.append(f'<line x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}" stroke="{_SC_AXIS}" stroke-width="1.2"/>')
    if multi:
        _sc_legend(s, right + 16, top, [(nm, accents[i % len(accents)]) for i, (nm, _v) in enumerate(series)])
    s.append("</svg>")
    return "".join(s)


def _sc_pie(title, cats, series) -> str:
    _primary, accents = _sc_palette()
    s = _sc_open(title)
    _name, vals = series[0]
    total = sum(v for v in vals if v > 0) or 1.0
    cx, cy, r = 210, _SC_H / 2 + 6, 150
    ang = -math.pi / 2
    legend = []
    for i, (cat, v) in enumerate(zip(cats, vals)):
        if v <= 0:
            continue
        frac = v / total
        a2 = ang + frac * 2 * math.pi
        large = 1 if frac > 0.5 else 0
        x1, y1 = cx + r * math.cos(ang), cy + r * math.sin(ang)
        x2, y2 = cx + r * math.cos(a2), cy + r * math.sin(a2)
        color = accents[i % len(accents)]
        s.append(f'<path d="M{cx},{cy} L{x1:.1f},{y1:.1f} A{r},{r} 0 {large} 1 '
                 f'{x2:.1f},{y2:.1f} Z" fill="{color}"/>')
        legend.append((f"{_sc_trim(cat, 16)} ({frac * 100:.0f}%)", color))
        ang = a2
    s.append(f'<circle cx="{cx}" cy="{cy}" r="{r * 0.55:.0f}" fill="#ffffff"/>')
    _sc_legend(s, 2 * cx + 30, 60, legend[:10])
    s.append("</svg>")
    return "".join(s)


def render_chart_svg(viz: str, title: str, columns: list, rows: list) -> str | None:
    """Rebuild a panel's data as an SVG chart string, or None if not chartable."""
    if not rows or not columns or len(columns) < 2:
        return None
    if viz == "heatmap":
        return _sc_heatmap(title, columns, rows)
    cats, series = _sc_series(columns, rows[:40])
    if not series or not cats:
        return None
    if viz == "piechart":
        return _sc_pie(title, cats, series)
    if viz == "timeseries":
        return _sc_line(title, cats, series)
    if viz in ("barchart", "bargauge", "histogram"):
        if len(series) == 1 and (len(cats) > 8 or any(len(c) > 10 for c in cats)):
            return _sc_bar_horizontal(title, cats, series)
        return _sc_bar_vertical(title, cats, series)
    return None


def cx_info_panel(body_storage: str, kind: str = "info") -> str:
    return (f'<ac:structured-macro ac:name="{kind}" ac:schema-version="1">'
            f'<ac:rich-text-body>{body_storage}</ac:rich-text-body></ac:structured-macro>')


# Native macros that render server-side from REST-created storage (verified: no
# editor-time dependency like the abandoned `chart` macro had). Used to make the
# report eye-catching — status lozenges, code blocks, collapsible detail, callouts.
_STATUS_COLORS = {"green": "Green", "red": "Red", "yellow": "Yellow",
                  "blue": "Blue", "purple": "Purple", "grey": "Grey", "gray": "Grey"}
# Callout style → the closest native panel macro (no native "success" macro: tip
# is the green one; error/danger fold into warning).
_CALLOUT_KIND = {"info": "info", "note": "note", "warning": "warning", "tip": "tip",
                 "success": "tip", "error": "warning", "danger": "warning"}


def cx_status(title: str, color: str = "Blue") -> str:
    col = _STATUS_COLORS.get(str(color).lower(), "Blue")
    return ('<ac:structured-macro ac:name="status" ac:schema-version="1">'
            f'<ac:parameter ac:name="colour">{col}</ac:parameter>'
            f'<ac:parameter ac:name="title">{_cx(str(title)[:40])}</ac:parameter>'
            '</ac:structured-macro>')


def cx_code(code: str, language: str = "sql") -> str:
    body = str(code or "").replace("]]>", "]] >")
    lang = re.sub(r"[^a-z0-9+#]", "", str(language or "text").lower()) or "text"
    return ('<ac:structured-macro ac:name="code" ac:schema-version="1">'
            f'<ac:parameter ac:name="language">{lang}</ac:parameter>'
            f'<ac:plain-text-body><![CDATA[{body}]]></ac:plain-text-body>'
            '</ac:structured-macro>')


def cx_expand(title: str, body_storage: str) -> str:
    return ('<ac:structured-macro ac:name="expand" ac:schema-version="1">'
            f'<ac:parameter ac:name="title">{_cx(title)}</ac:parameter>'
            f'<ac:rich-text-body>{body_storage}</ac:rich-text-body></ac:structured-macro>')


def cx_callout(md: str, style: str = "info", title: str = "") -> str:
    kind = _CALLOUT_KIND.get(str(style).lower(), "info")
    inner = (f"<p><strong>{_cx_inline(title)}</strong></p>" if title else "")
    inner += md_to_storage(md)
    return cx_info_panel(inner, kind)


def cx_kpi_strip(kpis: list) -> str:
    """A row of KPI cards (rendered as a one-row table so it reliably shows
    side-by-side in view/export/PDF — `ac:layout` columns are skipped because
    they render unreliably through the REST storage API)."""
    arrows = {"up": "▲", "down": "▼", "flat": "—"}
    loz = {"up": "Green", "down": "Red", "flat": "Grey"}
    cells = []
    for k in (kpis or [])[:6]:
        if not isinstance(k, dict):
            continue
        label, value = str(k.get("label") or ""), str(k.get("value") or "")
        if not value:
            continue
        trend = str(k.get("trend") or "").lower()
        note = str(k.get("note") or "").strip()
        cell = (f'<td style="text-align:center;vertical-align:top">'
                f'<p style="font-size:26px"><strong>{_cx(value)}</strong></p>'
                f'<p style="color:#8A93A6">{_cx(label)}</p>')
        if note:
            badge = (arrows.get(trend, "") + " " + note).strip()
            cell += f"<p>{cx_status(badge, loz.get(trend, 'Grey'))}</p>"
        cell += "</td>"
        cells.append(cell)
    if not cells:
        return ""
    return f"<table><tbody><tr>{''.join(cells)}</tr></tbody></table>"


def md_to_storage(md: str) -> str:
    """Minimal, safe markdown → Confluence storage XHTML (headings, ordered &
    bullet lists, bold/code/highlight, paragraphs). Enough for agent commentary."""
    out: list[str] = []
    list_tag: str | None = None

    def close():
        nonlocal list_tag
        if list_tag:
            out.append(f"</{list_tag}>"); list_tag = None

    for raw in (md or "").split("\n"):
        line = raw.strip()
        if not line:
            close(); continue
        hm = re.match(r"(#{1,6})\s+(.*)", line)
        if hm:
            close()
            lvl = min(len(hm.group(1)) + 1, 6)
            out.append(f"<h{lvl}>{_cx_inline(hm.group(2))}</h{lvl}>"); continue
        om = re.match(r"\d+[.)]\s+(.*)", line)
        lm = re.match(r"[-*]\s+(.*)", line)
        if om:
            if list_tag != "ol":
                close(); out.append("<ol>"); list_tag = "ol"
            out.append(f"<li>{_cx_inline(om.group(1))}</li>"); continue
        if lm:
            if list_tag != "ul":
                close(); out.append("<ul>"); list_tag = "ul"
            out.append(f"<li>{_cx_inline(lm.group(1))}</li>"); continue
        close()
        out.append(f"<p>{_cx_inline(line)}</p>")
    close()
    return "".join(out)
