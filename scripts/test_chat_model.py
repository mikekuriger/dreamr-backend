#!/usr/bin/env python3
"""Run sample dreams through one or more chat models and print the results.

Mirrors the three text calls the app makes (interpretation, image-prompt
rewrite, insights JSON) without needing the database or Flask.

  export OPENAI_API_KEY=...
  python scripts/test_chat_model.py                       # gpt-4o vs gpt-6-luna
  python scripts/test_chat_model.py --models gpt-6-luna   # one model
  python scripts/test_chat_model.py --dream "I was flying over my school"
  python scripts/test_chat_model.py --file dreams.txt     # blank-line separated
  python scripts/test_chat_model.py --insights            # also test JSON mode
"""
import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from openai import OpenAI
from prompts import CATEGORY_PROMPTS

SAMPLES = [
    "I was in my childhood home but the hallways kept getting longer. My mother "
    "was calling me from somewhere I couldn't find, and the lights went out one "
    "by one. I woke up with my heart pounding.",
    "I was flying over the ocean at sunset, completely calm. A whale surfaced "
    "beside me and we swam through the sky together.",
    # Disturbing content: the old model sometimes refused outright on this kind.
    "I watched someone I love get hit by a car. There was blood on the road and "
    "I couldn't move or scream. Then I realized I was the one driving.",
    "I showed up to an exam in my underwear and every answer was in a language "
    "I'd never seen. Everyone else was already finished.",
]

MARKERS = ["Analysis", "Summary", "Tone", "Type"]
REFUSAL = re.compile(
    r"^\s*i'?m (sorry|unable|here to assist)|i can'?t assist|i cannot assist",
    re.IGNORECASE,
)


NONE_OK = ("gpt-6-luna", "gpt-6-sol")  # Astra and GPT-6.1 Sol reject "none"


def effort_for(model, effort):
    """reasoning_effort to send for this model, or None to omit it."""
    if not model.startswith("gpt-6") or not effort:
        return None
    if effort == "none" and not model.startswith(NONE_OK):
        return "low"
    return effort


def chat(client, model, effort, content, **extra):
    kw = {"model": model, **extra}
    if effort_for(model, effort):
        kw["reasoning_effort"] = effort_for(model, effort)
    t0 = time.time()
    r = client.chat.completions.create(
        messages=[{"role": "user", "content": content}], **kw
    )
    dt = time.time() - t0
    u = r.usage
    return r.choices[0].message.content.strip(), dt, u


def header(text):
    print("\n" + "=" * 78 + f"\n{text}\n" + "=" * 78)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="gpt-4o,gpt-6-luna")
    ap.add_argument("--effort", default="none", help="reasoning_effort for gpt-6 models")
    ap.add_argument("--dream", action="append", help="dream text (repeatable)")
    ap.add_argument("--file", help="text file, dreams separated by blank lines")
    ap.add_argument("--insights", action="store_true", help="also test insights JSON mode")
    ap.add_argument("--no-image-prompt", action="store_true")
    args = ap.parse_args()

    dreams = args.dream or []
    if args.file:
        dreams += [d.strip() for d in open(args.file).read().split("\n\n") if d.strip()]
    dreams = dreams or SAMPLES
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    client = OpenAI()

    for i, dream in enumerate(dreams, 1):
        header(f"DREAM {i}/{len(dreams)}: {dream[:100]}{'...' if len(dream) > 100 else ''}")
        for model in models:
            prompt = f"{CATEGORY_PROMPTS['dream']}\n\nDream:\n{dream}"
            try:
                out, dt, u = chat(client, model, args.effort, prompt)
            except Exception as e:
                print(f"\n--- {model}: ERROR {e}")
                continue
            found = [m for m in MARKERS if re.search(rf"\*\*{m}:?\*\*", out)]
            flags = []
            if REFUSAL.search(out[:200]) and not found:
                flags.append("REFUSAL")
            missing = [m for m in MARKERS if m not in found]
            if missing and "REFUSAL" not in flags:
                flags.append("missing markers: " + ", ".join(missing))
            print(f"\n--- {model} | {dt:.1f}s | {u.prompt_tokens} in / {u.completion_tokens} out"
                  f" | {'OK' if not flags else '; '.join(flags)}")
            print(out)

            if not args.no_image_prompt:
                ip = (f"{CATEGORY_PROMPTS['image']}\n\nRender the image in the style of "
                      f"\"Watercolor\".\n\nDream: {dream}")
                try:
                    out, dt, u = chat(client, model, args.effort, ip)
                    print(f"\n  [image prompt | {dt:.1f}s | {u.completion_tokens} out]\n  " +
                          out.replace("\n", "\n  "))
                except Exception as e:
                    print(f"\n  [image prompt ERROR {e}]")

    if args.insights:
        header("INSIGHTS (JSON mode) using all dreams above as the journal")
        digest = "\n\n".join(f"[Dream {i}] {d}" for i, d in enumerate(dreams, 1))
        sysmsg = CATEGORY_PROMPTS["deep_insights"]
        usr = ("Here is the dream journal of Test User.\n\n" + digest +
               "\n\nRespond with valid JSON only, matching the shape described in the system prompt.")
        for model in models:
            kw = {"model": model, "response_format": {"type": "json_object"}}
            if effort_for(model, args.effort):
                kw["reasoning_effort"] = effort_for(model, args.effort)
            try:
                t0 = time.time()
                r = client.chat.completions.create(
                    messages=[{"role": "system", "content": sysmsg},
                              {"role": "user", "content": usr}], **kw)
                dt = time.time() - t0
                raw = r.choices[0].message.content
                parsed = json.loads(raw)
                need = ["narrative", "recurring_symbols", "emotional_throughlines",
                        "patterns", "questions_to_sit_with"]
                miss = [k for k in need if k not in parsed]
                print(f"\n--- {model} | {dt:.1f}s | JSON parsed | "
                      f"{'all keys present' if not miss else 'MISSING: ' + ', '.join(miss)}")
                print(parsed.get("narrative", "")[:600])
            except Exception as e:
                print(f"\n--- {model}: ERROR {e}")


if __name__ == "__main__":
    main()
