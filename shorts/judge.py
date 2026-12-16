"""AI judge: watches each candidate clip and decides whether it is Short-worthy (Gemini free tier)."""
import os
import re
import time
from pathlib import Path

from google import genai
from google.genai import errors, types
from pydantic import BaseModel

from .config import ROOT


class ScenePart(BaseModel):
    start_sec: float                # relative to the preview clip
    what: str


class Verdict(BaseModel):
    score: int                      # 1-10
    category: str                   # fail / funny / rage / stunt / chase / glitch / epic / other
    what_happens: str
    why_it_works: str
    works_without_context: bool
    has_copyrighted_music: bool
    best_start_sec: float           # relative to the preview clip
    best_end_sec: float
    title: str
    hook_text: str
    description: str
    hashtags: list[str]
    scenes: list[ScenePart]         # what the viewer sees, in order, inside the cut


def _version_key(name: str):
    return [int(x) for x in re.findall(r"\d+", name)]


class GeminiJudge:
    def __init__(self, ai_cfg: dict, channel: str, min_len: int, max_len: int):
        key = os.environ.get("GEMINI_API_KEY")
        if not key:
            raise SystemExit("GEMINI_API_KEY is missing. Put it in the .env file (see README).")
        # without a timeout a request can hang FOREVER when Gemini is overloaded (it happened: 40+ min on one
        # part). 5 min is plenty for a 10-min video part; on timeout the callers retry with a fresh upload.
        self.client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=300_000))
        self.model = ai_cfg["model"]
        self.backups = list(ai_cfg.get("fallback_models", []))
        self.exhausted: set[str] = set()     # models out of free quota / unavailable in this run
        self.pause = ai_cfg["seconds_between_calls"]
        self.max_retries = ai_cfg["max_retries"]
        self.channel = channel
        self.min_len, self.max_len = min_len, max_len
        self.template = (ROOT / "prompts" / "judge_prompt.md").read_text(encoding="utf-8")

    def _fallback_model(self) -> str:
        bad = ("lite", "image", "tts", "live", "audio", "embedding", "exp", "thinking")
        names = []
        for m in self.client.models.list():
            name = m.name.removeprefix("models/")
            actions = getattr(m, "supported_actions", None) or []
            if ("flash" in name and not any(b in name for b in bad) and "generateContent" in actions
                    and name not in self.exhausted):
                names.append(name)
        if not names:
            raise SystemExit("No Gemini Flash model available for this API key.")
        stable = [n for n in names if "preview" not in n] or names
        return max(stable, key=_version_key)

    def switch_model(self, reason) -> None:
        old = self.model
        self.exhausted.add(old)
        while self.backups and self.backups[0] in self.exhausted:
            self.backups.pop(0)
        self.model = self.backups.pop(0) if self.backups else self._fallback_model()
        print(f"     model '{old}' unavailable ({reason}), switching to '{self.model}'", flush=True)

    def _upload(self, path: Path):
        try:
            f = self.client.files.upload(file=str(path))
        except errors.APIError as e:
            if e.code in (400, 401, 403) and "key" in str(e).lower():
                raise SystemExit("Gemini API key is not valid. Check the key in the .env file.")
            raise
        waited = 0
        while f.state and f.state.name == "PROCESSING":
            if waited > 300:
                raise TimeoutError(f"Gemini took over 5 min to process {path.name}")
            time.sleep(2)
            waited += 2
            f = self.client.files.get(name=f.name)
        if f.state and f.state.name == "FAILED":
            raise RuntimeError(f"Gemini could not process {path.name}")
        return f

    def judge(self, clip: Path, length: float, why_flagged: str, chat: list[str]) -> Verdict:
        prompt = self.template.format(
            channel=self.channel, length=length, why_flagged=why_flagged,
            chat=" | ".join(chat) if chat else "(no chat)",
            min_len=self.min_len, max_len=self.max_len)
        prompt += "\n\n" + (ROOT / "prompts" / "title_style.md").read_text(encoding="utf-8")
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=Verdict,
            media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW,
            temperature=0.4,
        )
        uploaded = self._upload(clip)
        try:
            for attempt in range(1, self.max_retries + 1):
                try:
                    resp = self.client.models.generate_content(
                        model=self.model, contents=[uploaded, prompt], config=config)
                    v = resp.parsed or Verdict.model_validate_json(resp.text)
                    return self._fix_cut(v, length)
                except errors.APIError as e:
                    # retired model, or busy/out of free quota twice in a row: switch model
                    quota = e.code == 429 and "exceeded your current quota" in str(e)
                    if e.code == 404 or quota or (e.code == 503 and attempt >= 2):
                        self.switch_model(e.code)
                        continue
                    if e.code in (429, 500, 503) and attempt < self.max_retries:
                        wait = 30 * attempt
                        print(f"   Gemini busy/limit hit ({e.code}), waiting {wait}s...")
                        time.sleep(wait)
                        continue
                    raise
            raise RuntimeError("Gemini kept failing; try again later.")
        finally:
            try:
                self.client.files.delete(name=uploaded.name)
            except Exception:
                pass
            time.sleep(self.pause)

    def ask(self, contents: list, schema, media_low: bool = False, temperature: float = 0.4):
        """One JSON-structured request with retries and automatic model switching."""
        if all(isinstance(c, str) for c in contents):   # text only (plans, chapter endings): OpenAI first, if set up
            from . import llm
            if llm.available():
                try:
                    return llm.ask("\n\n".join(contents), schema)
                except Exception as e:
                    print(f"     OpenAI failed ({str(e)[:80]}), using Gemini", flush=True)
        config = types.GenerateContentConfig(
            response_mime_type="application/json", response_schema=schema, temperature=temperature,
            **({"media_resolution": types.MediaResolution.MEDIA_RESOLUTION_LOW} if media_low else {}))
        try:
            for attempt in range(1, self.max_retries + 1):
                try:
                    resp = self.client.models.generate_content(model=self.model, contents=contents, config=config)
                    if resp.parsed is not None:
                        return resp.parsed
                    raise ValueError("empty/invalid JSON from Gemini")
                except errors.APIError as e:
                    quota = e.code == 429 and "exceeded your current quota" in str(e)
                    if e.code == 404 or quota or (e.code == 503 and attempt >= 2):
                        self.switch_model(e.code)
                        continue
                    if e.code in (429, 500, 503) and attempt < self.max_retries:
                        print(f"     Gemini busy/limit ({e.code}), waiting {30 * attempt}s...", flush=True)
                        time.sleep(30 * attempt)
                        continue
                    raise
                except ValueError:
                    if attempt < self.max_retries:
                        continue
                    raise
            raise RuntimeError("Gemini kept failing; try again later.")
        finally:
            time.sleep(self.pause)

    def _fix_cut(self, v: Verdict, length: float) -> Verdict:
        """Keep the AI's cut inside the clip and within the allowed Short length."""
        s = min(max(0.0, v.best_start_sec), max(0.0, length - self.min_len))
        e = min(max(v.best_end_sec, s + self.min_len), length, s + self.max_len)
        v.best_start_sec, v.best_end_sec = round(s, 2), round(e, 2)
        v.score = max(1, min(10, v.score))
        return v
