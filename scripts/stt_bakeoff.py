"""STT bake-off: transcribe every audio file in samples/voice/ and score it against truth.json. OWNER: Pallavi.

    python -m scripts.stt_bakeoff            # uses STT_PROVIDER from .env (groq needs STT_API_KEY)
    python -m scripts.stt_bakeoff --no-extract

For each file: transcript, whether every number in the truth appears in the transcript, word error rate
(after lower-casing and dropping punctuation; no transliteration, so Devanagari output vs a romanized truth
counts as wrong words), and seconds taken. Then runs the real extract_quote tool (Gemini) on each transcript
and shows the rate it got. Costs a fraction of a cent. Not part of pytest.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
VOICE = ROOT / "samples" / "voice"
AUDIO_EXT = {".m4a", ".mp3", ".ogg", ".opus", ".wav", ".webm", ".flac", ".mp4", ".mpeg", ".mpga"}
from agent.stt import GROQ_PROMPT, transcribe_groq  # noqa: E402  (reads env at call time, not import)

# Spoken multipliers and a few number words (Latin and Devanagari) Whisper may write out
MULTIPLIERS = {"crore": 10**7, "करोड़": 10**7, "lakh": 10**5, "lac": 10**5, "लाख": 10**5,
               "hazaar": 1000, "hazar": 1000, "hajar": 1000, "thousand": 1000, "हज़ार": 1000, "हजार": 1000}
HUNDRED = {"sau": 100, "hundred": 100, "सौ": 100}
WORDS = {"ek": 1, "एक": 1, "do": 2, "दो": 2, "teen": 3, "तीन": 3, "char": 4, "चार": 4, "paanch": 5, "पांच": 5,
         "पाँच": 5, "das": 10, "दस": 10, "bees": 20, "बीस": 20, "pachas": 50, "पचास": 50}
DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")


def tokens(text: str) -> list[str]:
    text = text.translate(DEVANAGARI_DIGITS).lower()
    text = re.sub(r"(?<=\d),(?=\d)", "", text)  # 1,98,500 -> 198500
    # Devanagari vowel signs/virama are not \w in Python: keep them inside the word (0964-096F = danda, digits)
    return re.findall(r"\d+(?:\.\d+)?|(?:[^\W\d_]|[\u0900-\u0963\u0970-\u097F])+", text)


def numbers(text: str) -> list[Decimal]:
    """Spoken amounts as values: '1 lakh 98 hazaar 500' -> 198500, '14,500' -> 14500, 'SS 304' -> 304."""
    out: list[Decimal] = []
    total = cur = None
    prev_mult = False

    def flush():
        nonlocal total, cur
        if total is not None or cur is not None:
            out.append((total or 0) + (cur or 0))
        total = cur = None

    for t in tokens(text):
        n = Decimal(t) if t[0].isdigit() else (Decimal(WORDS[t]) if t in WORDS else None)
        if n is not None:
            if cur is not None and not prev_mult:
                flush()
            cur, prev_mult = n, False
        elif t in MULTIPLIERS and cur is not None:
            total, cur, prev_mult = (total or 0) + cur * MULTIPLIERS[t], None, True
        elif t in HUNDRED and cur is not None:
            cur, prev_mult = cur * HUNDRED[t], True
        else:
            flush()
            prev_mult = False
    flush()
    return out


def wer(ref: str, hyp: str) -> float:
    r, h = tokens(ref), tokens(hyp)
    d = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(h) + 1):
            prev, d[j] = d[j], min(d[j] + 1, d[j - 1] + 1, prev + (r[i - 1] != h[j - 1]))
    return d[len(h)] / max(len(r), 1)


def numbers_ok(truth: str, transcript: str) -> tuple[bool, list[Decimal]]:
    got = numbers(transcript)
    missing = [n for n in numbers(truth) if n not in got]
    return not missing, missing


def run_extract(text: str, party_kind: str) -> dict:
    from agent.llm import GeminiLLM
    from agent.tools.read_tools import ExtractIn, extract_quote
    ctx = SimpleNamespace(llm=GeminiLLM(), event=SimpleNamespace(raw_input_id=None))
    res = extract_quote(ExtractIn(text=text, party_kind=party_kind), ctx)
    return res.data


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-extract", action="store_true", help="skip the extract_quote (Gemini) step")
    ap.add_argument("--language", default="hi", help="Whisper language; 'none' = let Whisper detect it")
    ap.add_argument("--prompt", default=GROQ_PROMPT, help="Whisper initial prompt; 'none' = no prompt")
    args = ap.parse_args()
    language = None if args.language.lower() == "none" else args.language
    prompt = None if (args.prompt or "").lower() == "none" else args.prompt
    load_dotenv(ROOT / ".env")  # here, not at import: tests import the scoring helpers offline
    provider = os.getenv("STT_PROVIDER", "fake")
    if provider != "groq":
        print(f"STT_PROVIDER={provider}: the bake-off needs a real provider (set STT_PROVIDER=groq)")
        return 1
    truth = json.loads((VOICE / "truth.json").read_text(encoding="utf-8"))
    files = sorted(p for p in VOICE.iterdir() if p.suffix.lower() in AUDIO_EXT)
    rows = []
    for p in files:
        t0 = time.perf_counter()
        try:
            transcript = transcribe_groq(p.read_bytes(), p.name, language=language,
                                         prompt=prompt)["transcript"]
        except Exception as e:  # keep going: one bad file should not hide the rest
            transcript = f"<error: {e}>"
        secs = time.perf_counter() - t0
        exp = truth.get(p.name)
        if exp:
            ok, missing = numbers_ok(exp["text"], transcript)
            nums = "yes" if ok else "NO, missing " + ", ".join(str(m) for m in missing)
            w = f"{wer(exp['text'], transcript):.0%}"
        else:
            nums, w = "(no truth)", "-"
        rows.append((p.name, transcript, nums, w, f"{secs:.1f}", exp))

    print(f"\nProvider: groq / whisper-large-v3 / language={language or 'auto'} / prompt={'default' if prompt == GROQ_PROMPT else ('custom' if prompt else 'no')}   ({len(files)} files)\n")
    for name, tr, nums, w, secs, exp in rows:
        print(f"{name}\n  truth:      {exp['text'] if exp else '-'}\n  transcript: {tr}\n"
              f"  numbers ok: {nums}\n  WER:        {w}\n  seconds:    {secs}\n")
    print(f"{'file':<18} {'numbers ok':<26} {'WER':>5} {'secs':>5}")
    for name, _, nums, w, secs, _ in rows:
        print(f"{name:<18} {nums:<26} {w:>5} {secs:>5}")

    if args.no_extract:
        return 0
    print("\nextract_quote on each transcript (real Gemini):")
    print(f"{'file':<18} {'party':<12} {'rate':>10} {'unit':<8} {'gst':<10} {'basis':<10} missing")
    for name, tr, *_, exp in rows:
        kind = exp["party_kind"] if exp else "supplier"
        try:
            d = run_extract(tr, kind)
            print(f"{name:<18} {kind:<12} {str(d.get('rate')):>10} {str(d.get('unit')):<8} "
                  f"{str(d.get('gst_mode')):<10} {str(d.get('basis')):<10} {', '.join(d.get('missing_fields') or []) or '-'}")
        except Exception as e:
            print(f"{name:<18} {kind:<12} <error: {type(e).__name__}: {str(e)[:120]}>")
    return 0


if __name__ == "__main__":
    sys.exit(main())
