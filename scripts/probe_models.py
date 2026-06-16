"""Probe GreenNode MaaS models for chat/completions compatibility, latency, JSON discipline."""

import json
import os
import re
import sys
import time

import httpx

BASE = os.environ["LLM_BASE_URL"]
KEY = os.environ["LLM_API_KEY"]

CANDIDATES = [
    "openai/gpt-5",
    "gemini/gemini-3.1-pro-preview",
    "gemini/gemini-2.5-pro",
    "deepseek/deepseek-v4-pro",
    "deepseek/deepseek-v4-flash",
    "qwen/qwen3.7-plus",
    "qwen/qwen3-coder-plus",
    "qwen/qwen3-235b-a22b-instruct-2507",
    "minimax/minimax-m2.5",
    "openai/gpt-4o",
]

JSON_TASK = [
    {"role": "system", "content": "Respond with ONE JSON object only, no markdown fences, no extra text."},
    {"role": "user", "content": 'Schema: orders(order_id, amount_usd, created_at, country). '
     'Task: plan 2 Grafana panels for "revenue trend and top countries". '
     'Contract: {"panels":[{"title":str,"viz":"timeseries|barchart","sql":str}]} '
     'SQL must be PostgreSQL, timeseries first col aliased AS time.'},
]


def probe(model: str) -> dict:
    t0 = time.time()
    try:
        r = httpx.post(
            f"{BASE}/chat/completions",
            json={"model": model, "messages": JSON_TASK, "temperature": 0.2, "max_tokens": 2000},
            headers={"Authorization": f"Bearer {KEY}"},
            timeout=120.0,
        )
        dt = time.time() - t0
        if r.status_code != 200:
            return {"model": model, "ok": False, "latency": dt, "err": f"HTTP {r.status_code}: {r.text[:150]}"}
        body = r.json()
        content = body["choices"][0]["message"]["content"] or ""
        cleaned = re.sub(r"```(?:json)?", "", content).strip("` \n")
        s, e = cleaned.find("{"), cleaned.rfind("}")
        parsed = None
        if s != -1 and e > s:
            try:
                parsed = json.loads(cleaned[s:e + 1])
            except json.JSONDecodeError:
                pass
        fenced = "```" in content
        strict = parsed is not None and not fenced and content.strip().startswith("{")
        n_panels = len(parsed.get("panels", [])) if parsed else 0
        return {"model": model, "ok": True, "latency": dt, "json": parsed is not None,
                "strict": strict, "panels": n_panels, "len": len(content)}
    except Exception as ex:
        return {"model": model, "ok": False, "latency": time.time() - t0, "err": str(ex)[:150]}


for m in CANDIDATES:
    res = probe(m)
    if res["ok"]:
        print(f"{m:42s} {res['latency']:6.1f}s json={res['json']} strict={res['strict']} panels={res['panels']} len={res['len']}")
    else:
        print(f"{m:42s} {res['latency']:6.1f}s FAIL {res['err']}")
    sys.stdout.flush()
