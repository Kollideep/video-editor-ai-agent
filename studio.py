"""Shorts Studio: a small web app on your PC (http://localhost:8000).

  PLAN     - give a stream (YouTube link or upload). The AI watches it and suggests Shorts and/or long videos, each
             with a title, what it is about, the scenes in it, and a preview of exactly that cut.
  ONE CLIP - give a link, a time (26:50) and a few words about what happens there. The AI finds the cut.
  CONVERT  - turns a suggestion into the finished video, with download, title, description and tags to copy.
  CHANGE   - write what you don't like ("start later", "remove the ending") and the video is updated.

Start it with studio.bat (or: .venv\\Scripts\\python.exe studio.py). Only this PC can open it.
share.bat also makes a password-protected link for other phones and PCs (shorts/sharing.py).
"""
import contextlib
import datetime as dt
import io
import json
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
import uuid
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel
from starlette.requests import ClientDisconnect

from make_long import build_video
from make_shorts import build_short
from shorts import edits as ed
from shorts import longform as lf
from shorts import pipeline as pl
from shorts import sharing, youtube
from shorts.config import ROOT, load_config
from shorts.ffmpeg import duration, find_tool, make_preview
from shorts.ffmpeg import run as ffrun
from shorts.judge import GeminiJudge
from shorts.watch import watch_stream

OUT, WORK = ROOT / "output", ROOT / "work"
UPLOADS = WORK / "uploads"
load_dotenv(ROOT / ".env")
SHARED = False                # share.bat: opened from outside, so nothing may touch other files on this PC
_ON_READY: list = []          # run once the web server answers (startup banner, open the browser)


@contextlib.asynccontextmanager
async def _lifespan(_app):
    for fn in _ON_READY:
        fn()
    yield


app = FastAPI(title="Shorts Studio", lifespan=_lifespan)


# ---------------------------------------------------------------- background jobs (one at a time: 8 GB laptop)

def clean(s: str) -> str:
    """Through the share link, don't show where things are on this PC."""
    for p in (str(ROOT), str(Path.home())) if SHARED else ():
        s = s.replace(p, "").replace(p.replace("\\", "\\\\"), "").replace(p.replace("\\", "/"), "")
    return s


class Job:
    def __init__(self, title: str, project: str | None, fn, item: str | None = None, what: str = ""):
        self.id = uuid.uuid4().hex[:8]
        self.title, self.project, self.fn = title, project, fn
        self.item, self.what = item, what       # which video it works on, and: plan / clip / convert / change
        self.status, self.log, self.error = "queued", [], ""
        self.created = dt.datetime.now().isoformat(timespec="seconds")
        self.started = self.finished = self.last_log = 0.0     # unix times, so the page can show "2 min ago"

    def view(self, since: int = 0) -> dict:
        return {"id": self.id, "title": self.title, "project": self.project, "status": self.status,
                "item": self.item, "what": self.what,
                "error": clean(self.error), "created": self.created, "log": [clean(x) for x in self.log[since:]], "log_len": len(self.log),
                "started": self.started, "finished": self.finished, "last_log": self.last_log, "now": time.time()}


JOBS: list[Job] = []
_queue_cv = threading.Condition()
_current: Job | None = None


class _Tee(io.TextIOBase):
    """Everything the pipeline prints goes to the console AND to the running job's log."""

    encoding = "utf-8"

    def __init__(self, real):
        self.real, self.buf = real, ""

    def isatty(self):
        return False

    def write(self, s):
        try:
            self.real.write(s)
        except Exception:
            pass
        job = _current
        if job is not None:
            self.buf += s
            while "\n" in self.buf:
                line, self.buf = self.buf.split("\n", 1)
                if line.strip() and line.strip() != "ERROR:":     # yt-dlp prints a bare "ERROR:" before retrying
                    job.log.append(line.rstrip())
                    job.last_log = time.time()
        return len(s)

    def flush(self):
        with contextlib.suppress(Exception):
            self.real.flush()

    def reconfigure(self, **kw):          # the pipeline calls sys.stdout.reconfigure(); harmless here
        pass


sys.stdout = _Tee(sys.__stdout__)
sys.stderr = _Tee(sys.__stderr__)


def _worker():
    global _current
    while True:
        with _queue_cv:
            while not any(j.status == "queued" for j in JOBS):
                _queue_cv.wait()
            job = next(j for j in JOBS if j.status == "queued")
            job.status, _current = "running", job
            job.started = job.last_log = time.time()
        print(f"\n========== JOB START [{job.id}]: {job.title} ==========", flush=True)
        try:
            job.fn(job)
            job.status = "done"
            job.log.append("Finished.")
        except BaseException as e:                      # sys.exit() in the pipeline = a readable failure
            job.status = "failed"
            job.error = str(e) if isinstance(e, SystemExit) else f"{type(e).__name__}: {e}"
            job.log.append("FAILED: " + job.error)
            if not isinstance(e, SystemExit):
                job.log += traceback.format_exc().splitlines()[-6:]
        finally:
            _current = None
            job.finished = time.time()
            print(f"========== JOB {job.status.upper()} [{job.id}]: {job.title} ==========\n", flush=True)


threading.Thread(target=_worker, daemon=True).start()


def busy(item: str) -> bool:
    return any(j.item == item and j.status in ("queued", "running") for j in JOBS)


def submit(title: str, project: str | None, fn, item: str | None = None, what: str = "") -> dict:
    job = Job(title, project, fn, item, what)
    with _queue_cv:
        if item and busy(item):
            raise HTTPException(409, "This video is being worked on. Wait until it is finished.")
        JOBS.append(job)
        _queue_cv.notify()
    return job.view()


# ---------------------------------------------------------------- projects (one folder per stream in output/)

def project_dir(name: str) -> Path:
    d = (OUT / name).resolve()
    if d.parent != OUT.resolve() or not d.is_dir():
        raise HTTPException(404, "stream not found")
    return d


def read_json(p: Path, default):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def write_json(p: Path, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


_items_lock = threading.RLock()


def load_items(d: Path) -> list[dict]:
    with _items_lock:
        f = d / "studio_items.json"
        if not f.exists() and (d / "studio_plans.json").exists():       # plans from the older version of this page
            write_json(f, _old_plans(d))
        return read_json(f, [])


def _old_plans(d: Path) -> list[dict]:
    moments, out = read_json(d / "moments.json", []), []
    for p in read_json(d / "studio_plans.json", []):
        if p["kind"] == "long":
            made = [("video", ed.from_long_plan(p["data"], moments, p["prompt"]))]
        else:
            picks = p["data"]["picks"] + p["data"].get("runner_ups", [])
            made = [(str(i), ed.from_short_pick(c, p["prompt"])) for i, c in enumerate(picks)]
        for key, item in made:
            rel = p.get("rendered", {}).get(key)
            if rel and (OUT / rel).exists():
                item["versions"].append(version(item, OUT / rel, [], "First version"))
            elif p["kind"] == "short" and int(key) >= len(p["data"]["picks"]):
                continue                                                # runner-ups that were never made
            out.append(item)
    return out


def update_items(d: Path, change):
    with _items_lock:
        items = load_items(d)
        change(items)
        write_json(d / "studio_items.json", items)


def get_item(d: Path, item_id: str) -> dict:
    item = next((i for i in load_items(d) if i["id"] == item_id), None)
    if item is None:
        raise HTTPException(404, "video not found")
    return item


def update_item(d: Path, item_id: str, change):
    def ch(items):
        item = next((i for i in items if i["id"] == item_id), None)
        if item is None:
            raise SystemExit("This video was deleted.")
        change(item)
    update_items(d, ch)


def version(item: dict, video: Path, chapters: list[str], change: str) -> dict:
    cover = video.parent / ("thumbnail.jpg" if item["kind"] == "long" else "cover.jpg")
    return {"n": len(item["versions"]) + 1, "video": video.relative_to(OUT).as_posix(),
            "cover": cover.relative_to(OUT).as_posix() if cover.exists() else None, "length": round(duration(video), 1),
            "chapters": chapters, "change": change, "draft": ed.draft(item), "teaser": item.get("teaser"),
            "created": time.strftime("%Y-%m-%dT%H:%M:%S")}


def find_source(d: Path) -> dict:
    """Where the stream video is: saved by the studio, or guessed for streams made with the old commands."""
    src = read_json(d / "source.json", None)
    if src:
        return src
    slug = d.name.split("_", 1)[1] if "_" in d.name else d.name
    hl = read_json(d / "highlights.json", {})
    if hl.get("source_video") and Path(hl["source_video"]).exists() and "_proxy" not in hl["source_video"]:
        return {"video": hl["source_video"], "url": None}
    for f in WORK.glob("*.mp4"):
        if not f.stem.endswith("_proxy") and f.stem[:40].replace(" ", "_") == slug:
            return {"video": str(f.resolve()), "url": None}
    return {"video": None, "url": None}


def offset_of(src: dict) -> float:
    """A part downloaded from 26:00 starts at 0 in its file: add this to get the time in the stream."""
    return float((src.get("part") or [0])[0] or 0)


_SOURCES: dict = {}
_sources_lock = threading.Lock()


def sources(src: dict) -> pl.Sources:
    """One Sources per stream, so a YouTube HD download that is still running is reused, not started twice."""
    part = tuple(src["part"]) if src.get("part") else None
    video = src.get("video") if src.get("video") and Path(src["video"]).exists() else None
    if not video and not src.get("url"):
        raise SystemExit("The stream video is not on this PC any more, and there is no YouTube link to download it again.")
    key = (video or "", src.get("url") or "", part)
    with _sources_lock:
        old = _SOURCES.get(key)
        if old is not None and old._hd is not None and old._hd.done() and old._hd.exception():
            old = None                                                  # the last download failed: try again
        if old is None:
            old = _SOURCES[key] = pl.Sources(Path(video) if video else None, src.get("url"), part)
        return old


def watchable(d: Path) -> Path:
    """Video for quick previews: the real recording if it is here, otherwise the small copy."""
    src = find_source(d)
    if src.get("video") and Path(src["video"]).exists():
        return Path(src["video"])
    name = src.get("name") or (d.name.split("_", 1)[1] if "_" in d.name else d.name)
    for cand in (WORK / f"{name}.mp4", WORK / f"{name}_proxy.mp4"):
        if cand.exists():
            return cand
    raise HTTPException(409, "The stream video is not on this PC (yet).")


def start_project(src_in: dict, job: Job) -> tuple[Path, pl.Sources]:
    """Get the video (download if needed) and make its folder."""
    title = None
    if src_in.get("url") and not src_in.get("title"):
        with contextlib.suppress(Exception):
            title = youtube.info(src_in["url"])["title"]
    src = sources(src_in)
    d = pl.stream_dir(src.name)
    d.mkdir(parents=True, exist_ok=True)
    job.project = d.name
    saved = read_json(d / "source.json", {})
    write_json(d / "source.json", {**saved, "video": str(src.hd_path) if src.hd_path else saved.get("video"),
                                   "url": src_in.get("url") or saved.get("url"), "name": src.name,
                                   "title": title or src_in.get("title") or saved.get("title"),
                                   "part": src_in.get("part") or saved.get("part")})
    return d, src


# ---------------------------------------------------------------- 1. plan a stream (nothing is rendered)

def plan_job(src_in: dict, kinds: str, prompt: str, n_shorts: int):
    def run(job: Job):
        cfg = load_config()
        print("==> Getting the stream", flush=True)
        d, src = start_project(src_in, job)
        print("==> AI is watching the stream (only once per stream)", flush=True)
        moments = watch_stream(src.hd_path, d, cfg, proxy=src.proxy)
        print(f"    {len(moments)} moments found", flush=True)
        if not moments:
            raise SystemExit("The AI found nothing worth clipping in this stream.")
        made, note, channel = [], "", cfg["channel"]["description"]
        if kinds in ("both", "short"):
            if prompt:
                print("==> Finding the moments that match your request", flush=True)
                sel = pl.select_moments(prompt, moments, cfg)[:n_shorts]
                windows = [(max(0, s.start_sec - 3), s.end_sec + 3, prompt) for s in sel]
                picks = pl.judge_windows(windows, src.ai_source(), d, cfg) if windows else []
            else:
                print(f"==> Choosing the best {n_shorts} Shorts", flush=True)
                picks = pl.shorts_from_moments(moments, src.ai_source(), d, cfg, n_shorts)["picks"]
            made += [ed.from_short_pick(c, prompt) for c in picks]
            if len(picks) < n_shorts:
                note = f"You asked for {n_shorts} Shorts. The AI found {len(picks)} good moment(s) for them in this stream."
            if made:                                    # saved now: they show up even if the long plan fails
                shorts = list(made)
                update_items(d, lambda items: items.extend(shorts))
        if kinds in ("both", "long"):
            print("==> Planning the long video", flush=True)
            judge = GeminiJudge(cfg["ai"], channel, 15, 60)
            longs = []
            for p in lf.make_plan(judge, moments, duration(src.ai_source()), channel, request=prompt):
                p["segments"] = lf.finalize_segments(p["segments"])
                longs.append(ed.from_long_plan(p, moments, prompt))
            update_items(d, lambda items: items.extend(longs))
            made += longs
        write_json(d / "source.json", {**read_json(d / "source.json", {}), "note": note})
        if not made:
            raise SystemExit("Nothing in this stream matched your request. Try other words, or leave the request empty.")
        print(f"==> {len(made)} video idea(s) ready", flush=True)
    return run


# ---------------------------------------------------------------- 2. one video from a time you know

def part_here(vid: str, a: float, b: float) -> dict | None:
    """A part of this YouTube stream that was downloaded before and contains a..b (stream seconds)."""
    for f in OUT.glob("*/source.json"):
        s = read_json(f, {})
        if not (s.get("url") and s.get("part") and s.get("video")) or not Path(s["video"]).exists():
            continue
        p0 = s["part"][0]
        if youtube.video_id(s["url"]) == vid and p0 <= max(0, a - 10) and b + 10 <= p0 + duration(Path(s["video"])):
            return s
    return None


def clip_job(src_in: dict, kind: str, at: float, end: float | None, prompt: str):
    def run(job: Job):
        cfg = load_config()
        src_now = dict(src_in)
        local = src_now.get("video") and Path(src_now["video"]).exists()
        if not local:                                   # YouTube: the full HD file if we have it, else only this part
            vid = youtube.video_id(src_now["url"])
            full, here = WORK / f"{vid}.mp4", part_here(vid, at, end if end is not None else at + 60)
            if full.exists():
                src_now.update(video=str(full.resolve()), part=None)
            elif here:
                src_now.update(here)
            else:
                before, after = (60, 180) if kind == "short" else (90, 960)
                a = max(0.0, at - before)
                src_now.update(video=None, part=[a, end + 90 if end is not None else at + after])
        print("==> Getting that part of the stream", flush=True)
        d, src = start_project(src_now, job)
        offset = offset_of(find_source(d))
        file = src.hd()
        print("==> AI is finding the exact scenes", flush=True)
        channel = cfg["channel"]["description"]
        judge = GeminiJudge(cfg["ai"], channel, 15, 60)
        item = ed.plan_clip(judge, file, duration(file), offset, kind, at - offset,
                            None if end is None else end - offset, prompt, channel)
        update_items(d, lambda items: items.append(item))
        job.item = item["id"]
        print("==> Ready: check the preview", flush=True)
    return run


# ---------------------------------------------------------------- 3. convert (render)

def convert(d: Path, item_id: str, cfg: dict):
    item = get_item(d, item_id)
    print("==> Getting the HD video", flush=True)
    src_info = find_source(d)
    hd = sources(src_info).hd()
    if not (src_info.get("video") and Path(src_info["video"]).exists()):
        write_json(d / "source.json", {**src_info, "video": str(hd)})
    item["cuts"] = ed.clean_cuts(item["cuts"], duration(hd))
    if not item["cuts"]:
        raise SystemExit("There are no scenes in this video.")
    n = len(item["versions"]) + 1
    folder = d / "studio" / item_id / f"v{n}"
    sig = json.dumps([ed.draft(item), item.get("teaser"), item.get("thumb_at"), cfg["outro"]], sort_keys=True)
    if folder.exists() and read_json(folder / "sig.json", None) != sig:
        shutil.rmtree(folder)                           # left over from a conversion that failed, with other scenes
    write_json(folder / "sig.json", sig)
    subs, chapters = cfg["subtitles"]["enabled"], []
    print("==> Making the finished video", flush=True)
    if item["kind"] == "short":
        with tempfile.TemporaryDirectory() as tmp:
            file, start, long = ed.prepare_source(hd, item, Path(tmp))
            pick = {"clip_start_sec": start, "clip_end_sec": start + long, "peak_sec": start + long / 2,
                    "verdict": {"title": item["title"], "hook_text": item["hook"], "description": item["description"],
                                "hashtags": item["hashtags"], "what_happens": item["about"], "score": item["score"] or 0,
                                "category": item["origin"], "has_copyrighted_music": item["music"]}}
            video = build_short(1, pick, file, folder, cfg, subs)
    else:
        cuts = item["cuts"]
        longest = max(cuts, key=lambda c: c["end"] - c["start"])

        def inside(a, b):
            return any(c["start"] <= a and b <= c["end"] + 1 for c in cuts)

        teaser = item.get("teaser")
        if not teaser or not inside(*teaser):           # its scene was removed
            teaser = [longest["start"], min(longest["end"], longest["start"] + 8)]
        thumb = item.get("thumb_at")
        if thumb is None or not inside(thumb, thumb):
            thumb = (longest["start"] + longest["end"]) / 2
        item["teaser"] = teaser
        plan = {"title": item["title"], "description": item["description"], "tags": item["tags"],
                "thumbnail_text": item["thumbnail_text"], "thumbnail_time_sec": thumb, "teaser_start_sec": teaser[0],
                "teaser_end_sec": teaser[1], "exact": item["exact"], "look": ed.BRIGHTNESS.get(item["brightness"], ""),
                "segments": [{"start": c["start"], "end": c["end"], "chapter": c["label"] or f"Part {i}",
                              "bridge": c.get("bridge", ""), "speed": c.get("speed", 1)} for i, c in enumerate(cuts, 1)]}
        chapters = build_video(1, plan, hd, folder, cfg, subs)
        video = folder / "long_video_1" / "video.mp4"
    note = (item.get("last_change") or {}).get("summary") or "Changed by you"
    done = version(item, video, chapters, "First version" if n == 1 else note)

    def ch(it):
        it["versions"].append(done)
        it["error"] = ""
        if it["kind"] == "long":
            it["teaser"] = item["teaser"]
    update_item(d, item_id, ch)
    (video.parent / "upload_info.txt").write_text(upload_text(get_item(d, item_id)), encoding="utf-8")
    print(f"==> Finished: {ed.hms(done['length'])} long", flush=True)


def on_error(d: Path, item_id: str, e: BaseException):
    msg = str(e) if isinstance(e, SystemExit) else f"{type(e).__name__}: {str(e)[:200]}"
    with contextlib.suppress(BaseException):
        update_item(d, item_id, lambda it: it.update(error=msg))


def convert_job(name: str, item_id: str):
    def run(job: Job):
        d = project_dir(name)
        try:
            convert(d, item_id, load_config())
        except BaseException as e:
            on_error(d, item_id, e)
            raise
    return run


def description_text(item: dict) -> str:
    """Everything that goes into YouTube's description box."""
    parts = [item["description"].strip()]
    if item["versions"] and item["versions"][-1]["chapters"]:
        parts.append("Chapters:\n" + "\n".join(item["versions"][-1]["chapters"]))
    if item["hashtags"]:
        parts.append(" ".join(item["hashtags"]))
    return "\n\n".join(p for p in parts if p)


def upload_text(item: dict) -> str:
    tags = ", ".join(item["tags"])
    return (f"TITLE:\n{item['title']}\n\nDESCRIPTION:\n{description_text(item)}\n"
            + (f"\nTAGS:\n{tags}\n" if tags else ""))


# ---------------------------------------------------------------- 4. change a video with a prompt

def change_job(name: str, item_id: str, prompt: str):
    def run(job: Job):
        cfg, d = load_config(), project_dir(name)
        try:
            item = get_item(d, item_id)
            print("==> Understanding your change", flush=True)
            file, channel = watchable(d), cfg["channel"]["description"]
            judge = GeminiJudge(cfg["ai"], channel, 15, 60)
            res = ed.plan_edit(judge, item, prompt, file, duration(file), offset_of(find_source(d)), channel)
            new = res["draft"]

            def ch(it):
                it["last_change"] = {"request": prompt, "summary": res["summary"], "cannot_do": res["cannot_do"]}
                it["error"] = ""
                if new and new != ed.draft(it):
                    it["history"] = (it["history"] + [ed.draft(it)])[-20:]
                    it.update(new)
            update_item(d, item_id, ch)
            if not res["summary"] and not res["cannot_do"]:
                update_item(d, item_id, lambda it: it["last_change"].update(cannot_do="The AI did not find anything to change. Try saying it in other words."))
            print(f"    {res['summary'] or 'nothing changed'}", flush=True)
            item = get_item(d, item_id)
            if item["kind"] == "short" and item["versions"] and ed.needs_convert(item):
                convert(d, item_id, cfg)                # a finished Short is remade straight away
        except HTTPException as e:
            on_error(d, item_id, SystemExit(e.detail))
            raise SystemExit(e.detail)
        except BaseException as e:
            on_error(d, item_id, e)
            raise
    return run


# ---------------------------------------------------------------- API

class SourceReq(BaseModel):
    video: str | None = None        # path on this PC (or an uploaded file's path)
    url: str | None = None
    project: str | None = None      # a stream that is already in the studio


class PlanReq(SourceReq):
    kinds: str = "both"             # short | long | both
    prompt: str = ""
    n_shorts: int = 5
    part_from: str = ""             # YouTube link only: just this part ("12:30" .. "1:02:05")
    part_to: str = ""


class ClipReq(SourceReq):
    kind: str = "short"             # short | long
    time: str
    end: str = ""
    prompt: str = ""


class ChangeReq(BaseModel):
    prompt: str


class PatchReq(BaseModel):
    title: str | None = None
    hook: str | None = None
    description: str | None = None
    thumbnail_text: str | None = None
    hashtags: list[str] | None = None
    tags: list[str] | None = None
    cuts: list[dict] | None = None


@app.get("/", response_class=HTMLResponse)
def index():
    return (ROOT / "web" / "index.html").read_text(encoding="utf-8")


@app.get("/api/me")
def me():
    return {"shared": SHARED}


KEEP_FREE = 5 * 1024 ** 3           # never fill the disk: downloads and finished videos need room too
PIECE = 32 * 1024 * 1024


@app.post("/api/upload/{upload_id}")
async def upload(upload_id: str, name: str, start: int, total: int, req: Request):
    """A video arrives in small pieces, one after another: big files work through the share link, and a piece that
    failed can be sent again."""
    ext = Path(name).suffix.lower()
    if not re.fullmatch(r"[0-9a-f]{16}", upload_id) or start < 0 or total < 1:
        raise HTTPException(400, "bad upload")
    if ext not in (".mp4", ".mkv", ".mov", ".webm", ".flv", ".ts", ".avi", ".m4v"):
        raise HTTPException(400, "Choose a video file (mp4, mkv, mov, webm...).")
    UPLOADS.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^\w -]+", "_", Path(name).stem).strip()[:60] or "video"
    dst = UPLOADS / f"{stem} {upload_id[:6]}{ext}"
    tmp = UPLOADS / f"{upload_id}.part"
    have = tmp.stat().st_size if tmp.exists() else 0
    if start == 0:
        if total > shutil.disk_usage(UPLOADS).free - KEEP_FREE:
            raise HTTPException(400, "This PC does not have enough free space for this video.")
        for old in UPLOADS.glob("*.part"):                  # uploads somebody gave up on
            if old != tmp and time.time() - old.stat().st_mtime > 86400:
                old.unlink(missing_ok=True)
        have = 0
    if start > have:
        raise HTTPException(409, "A piece of the upload is missing. Start the upload again.")
    body = b""
    try:
        async for chunk in req.stream():
            body += chunk
            if len(body) > PIECE or start + len(body) > total:
                raise HTTPException(413, "bad upload")
    except ClientDisconnect:                                # connection lost: the page sends this piece again
        raise HTTPException(503, "connection lost")
    with tmp.open("r+b" if start else "wb") as f:
        f.seek(start)
        f.write(body)
        f.truncate()
    if start + len(body) < total:
        return {"next": start + len(body)}
    tmp.replace(dst)
    return {"path": f"upload:{dst.name}"}


def get_time(text: str) -> float:
    try:
        return pl.parse_time(text)
    except ValueError as e:
        raise HTTPException(400, str(e))


def parse_part(start: str, end: str) -> list | None:
    """The From / To boxes -> [start, end] in seconds (end None = until the end), or None for the whole video."""
    a = get_time(start) if start.strip() else 0.0
    b = get_time(end) if end.strip() else None
    if b is not None and b - a < 15:
        raise HTTPException(400, "The part must be at least 15 seconds long, and 'To' must be after 'From'.")
    return None if a == 0 and b is None else [a, b]


def read_source(req: SourceReq) -> dict:
    if req.project:
        src = find_source(project_dir(req.project))
        if not src.get("url") and not (src.get("video") and Path(src["video"]).exists()):
            raise HTTPException(409, "The video of this stream is not on this PC any more. Start again with the link or file.")
        return src
    if req.video:
        given = req.video.strip().strip('"')
        if given.startswith("upload:"):
            path = (UPLOADS / given[7:]).resolve()
            if path.parent != UPLOADS.resolve():
                raise HTTPException(400, "That upload was not found. Upload the video again.")
        elif SHARED:
            raise HTTPException(403, "Upload the video instead. Files on this PC can't be opened through the link.")
        else:
            path = Path(given)
        if not path.is_file():
            raise HTTPException(400, f"File not found: {path.name}")
        try:
            duration(path)
        except Exception:
            raise HTTPException(400, "This file is not a video the app can read.")
        return {"video": str(path), "url": None, "title": path.stem}
    if req.url:
        url = req.url.strip()
        if not re.match(r"https?://([\w-]+\.)*(youtube\.com|youtu\.be)/", url):
            raise HTTPException(400, "That is not a YouTube link. Copy the full link, starting with https://")
        return {"video": None, "url": url}
    raise HTTPException(400, "Paste a YouTube link or choose a video first.")


@app.post("/api/plan")
def plan(req: PlanReq):
    if req.kinds not in ("both", "short", "long"):
        raise HTTPException(400, "Choose Shorts, long video or both.")
    src = read_source(req)
    if req.url and not req.project:
        src["part"] = parse_part(req.part_from, req.part_to)
    what = {"both": "Shorts and a long video", "short": "Shorts", "long": "a long video"}[req.kinds]
    return submit(f"Planning {what}", req.project,
                  plan_job(src, req.kinds, req.prompt.strip(), min(10, max(1, req.n_shorts))), what="plan")


@app.post("/api/clip")
def clip(req: ClipReq):
    if req.kind not in ("short", "long"):
        raise HTTPException(400, "Choose Short or long video.")
    if not req.time.strip():
        raise HTTPException(400, "Write the time in the stream, for example 26:50.")
    at = get_time(req.time)
    end = get_time(req.end) if req.end.strip() else None
    if end is not None and end - at < 3:
        raise HTTPException(400, "The end time must be after the start time.")
    if end is not None and req.kind == "short" and end - at > ed.SHORT_MAX - 5:
        raise HTTPException(400, "A Short can be at most 3 minutes. Choose Long video, or an earlier end time.")
    src = read_source(req)
    if src.get("url") and src.get("part"):              # only a part of this stream is here: is this time inside it?
        a, b = offset_of(src), src["part"][1]
        if at < a or (b is not None and (end or at + 30) > b):
            src = {"video": None, "url": src["url"], "title": src.get("title")}
    if src.get("video") and Path(src["video"]).exists():
        if at >= duration(Path(src["video"])) + offset_of(src):
            raise HTTPException(400, f"{req.time.strip()} is past the end of this video.")
    return submit(f"Finding the moment at {req.time.strip()}", None,
                  clip_job(src, req.kind, at, end, req.prompt.strip()), what="clip")


@app.post("/api/items/{name}/{item_id}/convert")
def convert_item(name: str, item_id: str):
    item = get_item(project_dir(name), item_id)
    return submit(f"Converting: {item['title']}", name, convert_job(name, item_id), item_id, "convert")


@app.post("/api/items/{name}/{item_id}/change")
def change_item(name: str, item_id: str, req: ChangeReq):
    item = get_item(project_dir(name), item_id)
    if not req.prompt.strip():
        raise HTTPException(400, "Write what you want to change.")
    return submit(f"Changing: {item['title']}", name, change_job(name, item_id, req.prompt.strip()), item_id, "change")


def not_busy(item_id: str):
    if busy(item_id):
        raise HTTPException(409, "This video is being worked on. Wait until it is finished.")


@app.patch("/api/items/{name}/{item_id}")
def patch_item(name: str, item_id: str, req: PatchReq):
    d = project_dir(name)
    get_item(d, item_id)
    not_busy(item_id)
    data = req.model_dump(exclude_none=True)
    if "cuts" in data:
        try:
            data["cuts"] = ed.clean_cuts(data["cuts"], duration(watchable(d)))
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, "Those scene times are not valid.")
        if not data["cuts"]:
            raise HTTPException(400, "Keep at least one scene.")

    def ch(it):
        if "cuts" in data:
            it["history"] = (it["history"] + [ed.draft(it)])[-20:]
            it["last_change"] = None
            it["exact"] = True
        it.update(data)
    update_item(d, item_id, ch)
    return view(get_item(d, item_id))


@app.post("/api/items/{name}/{item_id}/undo")
def undo_item(name: str, item_id: str, to: int | None = None):
    """Back to before the last change, or (to=n) to how version n was."""
    d = project_dir(name)
    item = get_item(d, item_id)
    not_busy(item_id)
    if to is None and not item["history"]:
        raise HTTPException(400, "There is nothing to undo.")
    if to is not None and not any(v["n"] == to for v in item["versions"]):
        raise HTTPException(404, "version not found")

    def ch(it):
        if to is None:
            it.update(it["history"].pop())
        else:
            old = next(v for v in it["versions"] if v["n"] == to)
            it["history"] = (it["history"] + [ed.draft(it)])[-20:]
            it.update(json.loads(json.dumps(old["draft"])))
            if old.get("teaser"):
                it["teaser"] = old["teaser"]
        it["last_change"] = None
    update_item(d, item_id, ch)
    return view(get_item(d, item_id))


@app.delete("/api/items/{name}/{item_id}")
def delete_item(name: str, item_id: str):
    """Takes it off the page. Finished video files stay in the folder."""
    not_busy(item_id)
    d = project_dir(name)
    update_items(d, lambda items: items.__setitem__(slice(None), [i for i in items if i["id"] != item_id]))
    return {"ok": True}


def view(item: dict) -> dict:
    out = {k: v for k, v in item.items() if k != "history"}
    out["versions"] = [{k: v for k, v in ver.items() if k != "draft"} for ver in item["versions"]]
    out["error"] = clean(item["error"])
    out.update(pieces=ed.joined(item["cuts"]), length=round(ed.length(item["cuts"]), 1), can_undo=bool(item["history"]),
               changed=bool(item["versions"]) and ed.needs_convert(item), upload_description=description_text(item),
               too_long=item["kind"] == "short" and ed.length(item["cuts"]) > ed.SHORT_MAX - 5)
    return out


def stream_view(d: Path) -> dict:
    src = find_source(d)
    name = src.get("name") or (d.name.split("_", 1)[1] if "_" in d.name else d.name)
    return {"name": d.name, "title": src.get("title") or name, "url": src.get("url"), "offset": offset_of(src),
            "part": src.get("part"), "note": src.get("note") or "", "date": d.name[:10]}


@app.get("/api/projects")
def projects():
    out = []
    for d in sorted((x for x in OUT.iterdir() if x.is_dir()), key=lambda x: x.stat().st_mtime, reverse=True):
        if not any((d / f).exists() for f in ("studio_items.json", "studio_plans.json", "moments.json")):
            continue
        items = load_items(d)
        out.append({**stream_view(d), "ideas": sum(1 for i in items if not i["versions"]),
                    "finished": [{"id": i["id"], "title": i["title"], "kind": i["kind"], "cover": i["versions"][-1]["cover"],
                                  "length": i["versions"][-1]["length"], "created": i["versions"][-1]["created"]}
                                 for i in items if i["versions"]]})
    return out


@app.get("/api/projects/{name}")
def project(name: str):
    d = project_dir(name)
    return {**stream_view(d), "items": [view(i) for i in load_items(d)]}


@app.get("/api/jobs")
def jobs():
    return [j.view(max(0, len(j.log) - 1)) for j in reversed(JOBS[-20:])]


@app.get("/api/jobs/{job_id}")
def job(job_id: str, since: int = 0):
    j = next((j for j in JOBS if j.id == job_id), None)
    if j is None:
        raise HTTPException(404, "job not found")
    return j.view(since)


_preview_lock = threading.Lock()


@app.get("/api/preview/{name}")
def preview(name: str, start: float, end: float):
    """A quick rough 480p copy of one piece of the stream (made on first play, then kept)."""
    d = project_dir(name)
    if not 0 <= start < end or end - start > 1200:
        raise HTTPException(400, "bad time range")
    src = watchable(d)
    tag = "_small" if src.stem.endswith("_proxy") else ""       # made again in better quality once the HD file is here
    dst = d / "studio" / "previews" / f"{start:.2f}_{end:.2f}{tag}.mp4"
    if not dst.exists():
        with _preview_lock:
            if not dst.exists():
                tmp = dst.with_name(dst.stem + ".part.mp4")
                make_preview(src, start, end - start, tmp)
                tmp.replace(dst)
    return FileResponse(dst, media_type="video/mp4")


@app.get("/api/frame/{name}")
def frame(name: str, t: float):
    """One small picture from the stream."""
    d = project_dir(name)
    dst = d / "studio" / "previews" / f"frame_{max(t, 0):.1f}.jpg"
    if not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f"{dst.stem}.{uuid.uuid4().hex[:6]}.jpg")
        ffrun([find_tool("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{max(t, 0):.2f}",
               "-i", str(watchable(d)), "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "4", str(tmp)])
        if not tmp.exists():
            raise HTTPException(404)
        tmp.replace(dst)
    return FileResponse(dst, media_type="image/jpeg")


@app.get("/files/{path:path}")
def files(path: str):
    """Finished videos and thumbnails (only from the output folder)."""
    p = (OUT / path).resolve()
    if OUT.resolve() not in p.parents or not p.is_file():
        raise HTTPException(404)
    return FileResponse(p)


@app.post("/api/open/{name}/{item_id}")
def open_folder(name: str, item_id: str):
    import os
    if SHARED:
        raise HTTPException(403, "This works only on the PC itself.")
    item = get_item(project_dir(name), item_id)
    if not item["versions"]:
        raise HTTPException(400, "This video is not converted yet.")
    os.startfile((OUT / item["versions"][-1]["video"]).parent)
    return {"ok": True}


def main():
    import argparse
    import copy
    import os
    import webbrowser

    import uvicorn
    from uvicorn.config import LOGGING_CONFIG

    ap = argparse.ArgumentParser(description="Shorts Studio web app")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-browser", action="store_true", help="don't open the browser automatically")
    ap.add_argument("--share", action="store_true", help="make a password-protected link for outside")
    ap.add_argument("--debug", action="store_true", help="also log every web request (GET /api/jobs ...)")
    args = ap.parse_args()

    global SHARED
    password, tunnel = "", None
    if args.share:
        SHARED = True
        sharing.find_cloudflared()
        password = sharing.get_password()
        sharing.protect(app, password)
        sharing.keep_awake()

        def link(address):
            print("\n" + "=" * 64)
            print("  YOUR LINK (send it to your friend):\n")
            print(f"      {address}\n")
            print(f"      Password:  {password}\n")
            print("  Works while this window is open and the laptop is on.")
            print("  The link changes every time you start share.bat. The password stays.")
            print("=" * 64 + "\n", flush=True)

        tunnel = sharing.Tunnel(args.port, link, lambda msg: print("  " + msg, flush=True))
        _ON_READY.append(tunnel.start)
    else:
        sharing.only_this_pc(app)

    url = f"http://localhost:{args.port}"
    problems = []
    if not os.environ.get("GEMINI_API_KEY"):
        problems.append("GEMINI_API_KEY is empty: put your key in the .env file (run setup.bat)")
    try:
        find_tool("ffmpeg")
    except FileNotFoundError as e:
        problems.append(str(e))
    print("Starting Shorts Studio...", flush=True)

    def ready():            # printed only once the server answers, so VS Code opens the browser at the right time
        print("=" * 64)
        print(f"  Shorts Studio running at {url}")
        print("  Logs from planning / creating jobs appear below. Press Ctrl+C to stop.")
        for msg in problems:
            print(f"  WARNING: {msg}")
        print("=" * 64, flush=True)

    _ON_READY.append(ready)
    # web-server logs go straight to the terminal (not into a job's log on the page)
    log_cfg = copy.deepcopy(LOGGING_CONFIG)
    for h in log_cfg["handlers"].values():
        h["stream"] = "ext://sys.__stderr__"
    if not args.no_browser:
        _ON_READY.append(lambda: threading.Timer(0.5, lambda: webbrowser.open(url)).start())
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info" if args.debug else "warning",
                    access_log=args.debug, log_config=log_cfg)
    finally:
        if tunnel:
            tunnel.stop()


if __name__ == "__main__":
    main()
