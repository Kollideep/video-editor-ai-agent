"""Share mode: open Shorts Studio from any phone or PC, with a password, through a free Cloudflare link.

Started with share.bat. Without share mode, only this PC can open the app and no password is asked.
"""
import ctypes
import html
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .config import ROOT

COOKIE = "studio_login"
DAYS = 30
TRIES, WINDOW = 8, 15 * 60          # wrong passwords allowed per visitor in 15 minutes
TRIES_ALL = 60                      # ... and by everyone together (someone may use many addresses)
LOCAL_HOSTS = {"localhost", "127.0.0.1"}


def get_password() -> str:
    """STUDIO_PASSWORD from .env. The first time, a strong one is made and saved there."""
    pw = os.environ.get("STUDIO_PASSWORD", "").strip()
    if pw:
        if len(pw) < 10:
            raise SystemExit("STUDIO_PASSWORD in the .env file is too short. Use at least 10 characters.")
        return pw
    letters = "abcdefghjkmnpqrstuvwxyz23456789"          # no look-alikes (0/o, 1/l/i)
    pw = "-".join("".join(secrets.choice(letters) for _ in range(4)) for _ in range(4))
    env = ROOT / ".env"
    old = env.read_text(encoding="utf-8") if env.exists() else ""
    old = re.sub(r"(?m)^STUDIO_PASSWORD=.*\n?", "", old)
    env.write_text(old.rstrip("\n") + ("\n" if old.strip() else "") + f"STUDIO_PASSWORD={pw}\n", encoding="utf-8")
    os.environ["STUDIO_PASSWORD"] = pw
    return pw


PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>Shorts Studio</title><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#101216;color:#eceef2;font:16px/1.5 "Segoe UI",system-ui,sans-serif}
form{width:min(340px,88vw)}h1{font-size:24px;margin:0 0 18px}h1 b{color:#ffcc1a}label{display:block;font-size:14px;color:#a3aab8;margin-bottom:5px}
input{width:100%;box-sizing:border-box;font:inherit;color:inherit;background:#0d0f13;border:1px solid #3b4250;border-radius:9px;padding:11px 12px}
button{width:100%;margin-top:14px;font:inherit;font-weight:650;background:#ffcc1a;color:#1a1500;border:0;border-radius:9px;padding:11px;cursor:pointer}
:focus-visible{outline:2px solid #ffcc1a;outline-offset:2px}p{color:#ff7a7a;margin:12px 0 0}</style></head><body>
<form method="post" action="/login"><h1>Shorts <b>Studio</b></h1><label for="p">Password</label>
<input id="p" name="password" type="password" autocomplete="current-password" autofocus required><button>Open</button><!--error--></form></body></html>"""


def login_page(error: str = "", code: int = 200) -> HTMLResponse:
    return HTMLResponse(PAGE.replace("<!--error-->", f'<p role="alert">{html.escape(error)}</p>' if error else ""), code,
                        {"Cache-Control": "no-store"})


def protect(app, password: str):
    """Every page, video and API call needs the login cookie."""
    sessions: dict[str, float] = {}
    wrong: list[tuple[float, str]] = []
    lock = threading.Lock()

    def visitor(req: Request) -> str:
        return req.headers.get("cf-connecting-ip") or (req.client.host if req.client else "?")

    @app.middleware("http")
    async def check(req: Request, call_next):
        path = req.url.path
        if path == "/login" and req.method == "POST":
            who, now = visitor(req), time.time()
            with lock:
                wrong[:] = [w for w in wrong if now - w[0] < WINDOW]
                blocked = sum(1 for w in wrong if w[1] == who) >= TRIES or len(wrong) >= TRIES_ALL
            if blocked:
                return login_page("Too many wrong passwords. Wait 15 minutes and try again.", 429)
            if int(req.headers.get("content-length") or 0) > 2000:
                return login_page("Wrong password.", 401)
            form = await req.form()
            if not secrets.compare_digest(str(form.get("password", "")).strip().encode(), password.encode()):
                with lock:
                    wrong.append((now, who))
                return login_page("Wrong password.", 401)
            token = secrets.token_urlsafe(32)
            with lock:
                sessions[token] = now + DAYS * 86400
            res = RedirectResponse("/", 303)
            res.set_cookie(COOKIE, token, max_age=DAYS * 86400, httponly=True, samesite="lax",
                           secure=req.headers.get("x-forwarded-proto") == "https")
            return res
        if sessions.get(req.cookies.get(COOKIE, ""), 0) < time.time():
            if path.startswith(("/api/", "/files/")):
                return JSONResponse({"detail": "Please log in again."}, 401)
            return login_page()
        res = await call_next(req)
        res.headers["Cache-Control"] = "private, no-store" if path.startswith("/api/") else "private"
        res.headers["X-Robots-Tag"] = "noindex"
        res.headers["X-Frame-Options"] = "DENY"
        return res


def only_this_pc(app):
    """Normal mode: refuse requests that reach the app under any other name than localhost."""
    @app.middleware("http")
    async def check(req: Request, call_next):
        if (req.url.hostname or "") not in LOCAL_HOSTS:
            return JSONResponse({"detail": "Only this PC can open the app. Use share.bat to share it."}, 403)
        return await call_next(req)


def keep_awake():
    """No automatic sleep while sharing (closing the lid can still put the laptop to sleep)."""
    if sys.platform == "win32":
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)     # CONTINUOUS | SYSTEM_REQUIRED


class Tunnel:
    """Runs cloudflared and reports the link. Starts it again if it stops (the link is then a new one)."""

    def __init__(self, port: int, on_link, on_problem):
        self.port, self.on_link, self.on_problem = port, on_link, on_problem
        self.proc: subprocess.Popen | None = None
        self.closed = False

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while not self.closed:
            found, last = False, ""
            self.proc = subprocess.Popen(
                [find_cloudflared(), "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.port}"],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
            for line in self.proc.stderr:
                last = line.strip() or last
                m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
                if m and not found and "api.trycloudflare.com" not in m.group(0):
                    found = True
                    self.on_link(m.group(0))
            self.proc.wait()
            if not self.closed:
                self.on_problem("The link stopped. Trying again in 15 seconds..." if found
                                else f"Could not make a link ({last[-160:]}). Trying again in 15 seconds...")
                time.sleep(15)

    def stop(self):
        self.closed = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


def find_cloudflared() -> str:
    import shutil
    for p in (shutil.which("cloudflared"), r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
              r"C:\Program Files\cloudflared\cloudflared.exe"):
        if p and Path(p).exists():
            return p
    raise SystemExit("cloudflared is not installed. Install it with:  winget install Cloudflare.cloudflared")
