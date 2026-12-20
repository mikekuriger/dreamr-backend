#!/usr/bin/env python3
"""Run Dreamr's real interpretation prompt across models and reasoning efforts.

Standalone: imports prompts.py only and touches no database.
The API key is read from OPENAI_API_KEY.

  bench.py                 show the plan, spend nothing
  bench.py --run           run it (resumes: finished cells are skipped)
  bench.py --run --only gpt-6-luna
  bench.py --run --images  also price one dream image at low/medium/high
  bench.py --report        rebuild report.html from results.json
"""
import argparse
import base64
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))
from prompts import CATEGORY_PROMPTS  # noqa: E402

OUT = HERE / "results"
RESULTS = OUT / "results.json"

# USD per 1M tokens, Standard tier, prompts under 272K.
# developers.openai.com/api/docs/pricing, read 2026-12-19.
PRICES = {
    #                 input, cached, cache_write, output
    "gpt-6-luna":    (0.10, 0.01, 0.125, 0.50),
    "gpt-6.1-terra": (1.00, 0.05, 1.25, 5.00),
    "gpt-6.2-sol":   (2.00, 0.10, 2.50, 10.00),
    "gpt-6.3-astra": (8.00, 0.40, 10.00, 40.00),
    "gpt-4o":        (2.50, 1.25, 2.50, 10.00),
}
IMAGE_MODEL = "gpt-image-2.6-flare"
IMG_TEXT_IN, IMG_IMAGE_IN, IMG_OUT = 5.00, 8.00, 30.00

ALL = ["low", "medium", "high", "xhigh", "max"]
EFFORTS = {
    "gpt-6-luna": ["none"] + ALL,
    "gpt-6.1-terra": ["none"] + ALL,
    "gpt-6.2-sol": ALL,
    "gpt-6.3-astra": ALL,
    "gpt-4o": [None],          # old production model, as a baseline
}
MAX_OUTPUT = 32000             # hard ceiling per call, reasoning included


def text_cost(model, u):
    inp, cached, write, out = PRICES[model]     # snapshot; the app's list is in ai_costs.py
    d = u.get("prompt_tokens_details") or {}
    c = d.get("cached_tokens") or 0
    w = d.get("cache_write_tokens") or 0
    plain = u["prompt_tokens"] - c - w
    return (plain * inp + c * cached + w * write + u["completion_tokens"] * out) / 1e6


def build_prompt(dream):
    return "\n\n".join([CATEGORY_PROMPTS["dream"], "Dream:\n" + dream["text"].strip()])


def run_cell(api, dream, model, effort):
    kw = dict(model=model, messages=[{"role": "user", "content": build_prompt(dream)}],
              max_completion_tokens=16000 if model == "gpt-4o" else MAX_OUTPUT)
    if effort:
        kw["reasoning_effort"] = effort
    row = dict(dream=dream["id"], model=model, effort=effort or "n/a", ok=False)
    t0 = time.monotonic()
    try:
        r = api.chat.completions.create(**kw)
        u = r.usage.model_dump()
        text = r.choices[0].message.content or ""
        row.update(
            ok=True, seconds=round(time.monotonic() - t0, 1), usage=u, output=text,
            finish=r.choices[0].finish_reason, served_model=r.model,
            reasoning_tokens=(u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0,
            cost=text_cost(model, u),
            # the app parses these four markers; a miss degrades the result
            format_ok=all(m in text for m in ("Analysis:", "Summary:", "Tone:", "Type:")))
    except Exception as e:
        row.update(seconds=round(time.monotonic() - t0, 1), error=f"{type(e).__name__}: {e}"[:400])
    return row


def run_images(api, dream, rows):
    prompt = api.chat.completions.create(
        model="gpt-6-luna", reasoning_effort="none",
        messages=[{"role": "user", "content": CATEGORY_PROMPTS["image"]
                   + "\n\nDream: " + dream["text"]}]).choices[0].message.content.strip()
    for quality in ("low", "medium", "high"):
        key = (dream["id"], IMAGE_MODEL, quality)
        if key in rows:
            continue
        t0 = time.monotonic()
        r = api.images.generate(model=IMAGE_MODEL, prompt=prompt, n=1,
                                size="1024x1024", quality=quality, moderation="low")
        u = r.usage.model_dump()
        d = u.get("input_tokens_details") or {}
        cost = ((d.get("text_tokens") or 0) * IMG_TEXT_IN
                + (d.get("image_tokens") or 0) * IMG_IMAGE_IN
                + u["output_tokens"] * IMG_OUT) / 1e6
        name = f"{dream['id']}-{quality}.png"
        (OUT / name).write_bytes(base64.b64decode(r.data[0].b64_json))
        rows[key] = dict(dream=dream["id"], model=IMAGE_MODEL, effort=quality, kind="image", ok=True,
                         seconds=round(time.monotonic() - t0, 1), usage=u, cost=cost, file=name)
        save(rows)
        print(f"image {dream['id']:10} {quality:7} ${cost:.4f}")


def save(rows):
    OUT.mkdir(exist_ok=True)
    RESULTS.write_text(json.dumps(list(rows.values()), indent=1))


def load():
    if not RESULTS.exists():
        return {}
    return {(r["dream"], r["model"], r["effort"]): r for r in json.loads(RESULTS.read_text())}


def report(dreams):
    data = json.dumps({"dreams": dreams, "rows": list(load().values())}).replace("<", "\\u003c")
    html = (HERE / "report_template.html").read_text().replace("/*DATA*/null", data)
    OUT.mkdir(exist_ok=True)
    (OUT / "report.html").write_text(html)
    print("wrote", OUT / "report.html")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--images", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--only", help="one model id")
    ap.add_argument("--budget", type=float, default=15.0, help="stop starting calls past this many USD")
    a = ap.parse_args()
    dreams = json.loads((HERE / "dreams.json").read_text())
    if a.report:
        return report(dreams)
    rows = load()
    todo = [(d, m, e) for d in dreams for m, es in EFFORTS.items() for e in es
            if (not a.only or m == a.only) and not rows.get((d["id"], m, e or "n/a"), {}).get("ok")]
    todo.sort(key=lambda t: PRICES[t[1]][3])     # cheapest first
    print(f"{len(todo)} text calls to make, budget ${a.budget:.2f}")
    if not a.run:
        for d, m, e in todo:
            print(f"  {d['id']:10} {m:14} {e or 'n/a'}")
        return

    from openai import OpenAI
    api = OpenAI(timeout=900, max_retries=1)
    OUT.mkdir(exist_ok=True)
    lock = threading.Lock()
    spent = [sum(r.get("cost", 0) for r in rows.values())]

    def one(t):
        d, m, e = t
        with lock:
            if spent[0] >= a.budget:
                return
        r = run_cell(api, d, m, e)
        with lock:
            spent[0] += r.get("cost", 0)
            rows[(r["dream"], r["model"], r["effort"])] = r
            save(rows)
            print(f"{r['dream']:10} {m:14} {r['effort']:7} {r['seconds']:6}s "
                  + (f"${r['cost']:.4f} {r['finish']}" if r["ok"] else r["error"][:150]), flush=True)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(one, todo))
    if a.images:
        for d in dreams:
            try:
                run_images(api, d, rows)
                spent[0] = sum(r.get("cost", 0) for r in rows.values())
            except Exception as e:
                print("image failed", d["id"], type(e).__name__, str(e)[:200])
    print(f"total spent so far: ${spent[0]:.2f}")
    report(dreams)


if __name__ == "__main__":
    main()
