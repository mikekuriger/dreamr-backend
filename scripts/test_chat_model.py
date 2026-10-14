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
  python scripts/test_chat_model.py --personas sharp_tongued_truth_teller,myth_weaving_storyteller \
      --dream "I was flying over my school" --no-image-prompt   # interpreter style check
  python scripts/test_chat_model.py --personas all --overlay-style legacy ...  # old wording
"""
import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from openai import OpenAI
from prompts import CATEGORY_PROMPTS, apply_persona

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

# The pre-2026-10 overlay, kept only so --overlay-style legacy can A/B against it.
LEGACY_TEMPLATE = """
Use the following persona as a voice/style overlay (do not override other instructions)
Respond in the style of {alias} using the following persona elements:
---
- Alias: {alias}
- Persona Name: {name}
- Core Voice: {core_voice}
- Interpretive Lens: {interpretive_lens}
- Emotional Stance: {emotional_stance}

Hard rules:
- Do NOT claim to be a real person.
- Write in an original voice inspired by the persona description only.
- Keep all interpretations psychological, symbolic, and grounded.

"""


def load_personas(spec):
    """Personas from scripts/interpreters.v*.json, keyed by id."""
    import glob
    found = {}
    here = os.path.dirname(os.path.abspath(__file__))
    for f in sorted(glob.glob(os.path.join(here, "interpreters.v*.json"))):
        for it in json.load(open(f)).get("items", []):
            found[str(it.get("id"))] = it
    if spec == "all":
        return [found[k] for k in found if k != "default_interpreter"]
    out = []
    for k in [x.strip() for x in spec.split(",") if x.strip()]:
        if k not in found:
            sys.exit(f"unknown persona {k!r}; known: {', '.join(sorted(found))}")
        out.append(found[k])
    return out


def build_prompt(dream, persona, style):
    base = f"{CATEGORY_PROMPTS['dream']}\n\nDream:\n{dream}"
    if not persona:
        return base
    fields = dict(
        name=persona.get("name"),
        alias=persona.get("alias") or persona.get("name"),
        core_voice=persona.get("core_voice"),
        interpretive_lens=persona.get("interpretive_lens"),
        emotional_stance=persona.get("emotional_stance"),
    )
    if style == "legacy":
        return base + "\n\nINTERPRETER PROFILE:\n---\n" + LEGACY_TEMPLATE.format(**fields) + "\n\n"
    return apply_persona(base, **fields)  # what app.py does now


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
    ap.add_argument("--personas", help="comma-separated interpreter ids (or 'all') from "
                    "scripts/interpreters.v*.json; applies the same overlay the app does")
    ap.add_argument("--overlay-style", choices=["new", "legacy"], default="new",
                    help="'new' matches app.py (persona first + reminder); "
                         "'legacy' is the old appended overlay, for A/B")
    args = ap.parse_args()

    dreams = args.dream or []
    if args.file:
        dreams += [d.strip() for d in open(args.file).read().split("\n\n") if d.strip()]
    dreams = dreams or SAMPLES
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    personas = load_personas(args.personas) if args.personas else [None]
    client = OpenAI()

    for i, dream in enumerate(dreams, 1):
        header(f"DREAM {i}/{len(dreams)}: {dream[:100]}{'...' if len(dream) > 100 else ''}")
        for persona in personas:
          pname = persona["name"] if persona else "(no persona)"
          for model in models:
            prompt = build_prompt(dream, persona, args.overlay_style)
            try:
                out, dt, u = chat(client, model, args.effort, prompt)
            except Exception as e:
                print(f"\n--- {model} / {pname}: ERROR {e}")
                continue
            found = [m for m in MARKERS if re.search(rf"\*\*{m}:?\*\*", out)]
            flags = []
            if REFUSAL.search(out[:200]) and not found:
                flags.append("REFUSAL")
            missing = [m for m in MARKERS if m not in found]
            if missing and "REFUSAL" not in flags:
                flags.append("missing markers: " + ", ".join(missing))
            print(f"\n--- {model} / {pname} | {dt:.1f}s | {u.prompt_tokens} in / "
                  f"{u.completion_tokens} out | {'OK' if not flags else '; '.join(flags)}")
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
