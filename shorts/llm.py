"""OpenAI for the TEXT-only steps (captions in English letters, chapter start/end checks, planning).

Gemini is often busy on the free plan ("503 high demand"); OpenAI answers these text steps fast and reliably.
Gemini is still used for everything that has to WATCH video (it reads video directly).
Used only when OPENAI_API_KEY is set in .env; otherwise everything falls back to Gemini as before.
"""
import json
import os
import threading
import time

from pydantic import BaseModel, create_model

from .config import load_config

_client = None
_lock = threading.Lock()
_off_reason = ""          # set when OpenAI can't work at all (no credits / bad key): stop trying for this run


def available() -> bool:
    return (not _off_reason and bool(os.environ.get("OPENAI_API_KEY", "").strip())
            and load_config()["ai"].get("use_openai_for_text", True))


def model_name() -> str:
    return load_config()["ai"].get("openai_model", "gpt-5.4-mini")


def _get():
    global _client
    with _lock:
        if _client is None:
            from openai import OpenAI
            _client = OpenAI(timeout=120, max_retries=0)   # our own retry loop below
        return _client


def ask(prompt: str, schema, tries: int = 3):
    """One structured-JSON answer. `schema` is a pydantic model or list[str]. Raises if OpenAI keeps failing."""
    wrap = not (isinstance(schema, type) and issubclass(schema, BaseModel))
    model_cls = create_model("Answer", items=(schema, ...)) if wrap else schema
    last = None
    for attempt in range(tries):
        try:
            resp = _get().chat.completions.parse(
                model=model_name(), messages=[{"role": "user", "content": prompt}],
                response_format=model_cls, reasoning_effort="low")
            parsed = resp.choices[0].message.parsed
            if parsed is None:
                raise ValueError("empty answer")
            return parsed.items if wrap else parsed
        except Exception as e:                   # rate limit / network: short pause, try again
            last = e
            msg = str(e).lower()
            if any(k in msg for k in ("no credits", "insufficient_quota", "billing", "invalid_api_key",
                                      "incorrect api key", "401")):
                global _off_reason
                _off_reason = str(e)[:120]
                print(f"   OpenAI switched off for this run: {_off_reason}", flush=True)
                break
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"OpenAI failed: {str(last)[:150]}")


def romanize_text(segments: list[dict]) -> list[str]:
    """Whisper's Hindi (often Devanagari) lines -> Hinglish in English letters, one per line, same order."""
    items = [{"i": i, "text": s["text"]} for i, s in enumerate(segments)]
    prompt = (
        "These are speech-to-text lines from a Hindi-English (Hinglish) GTA 6 gaming live stream (the streamer "
        "talks Hinglish; the game characters speak English). The text may be in Devanagari and has mistakes.\n"
        f"Return EXACTLY {len(segments)} strings, one per line, same order (never merge or split lines):\n"
        "- Hindi written in English letters the way Indian youth type it (bhai, kya hua, chal, arre yaar)\n"
        "- English words in normal English spelling (police, mission, car), even if written in Devanagari\n"
        "- fix obvious speech-to-text mistakes, but don't invent words. No emojis, no Devanagari.\n"
        "- empty string for lines that are clearly game characters' scripted English dialogue or pure noise\n\n"
        + json.dumps(items, ensure_ascii=False))
    lines = ask(prompt, list[str])
    if len(lines) != len(segments):
        raise ValueError(f"got {len(lines)} lines for {len(segments)}")
    return [str(x) for x in lines]
