"""
"Connect YouTube" button: Google sign-in from inside the app (no get_token.py needed).

How it works:
  1. The API Tokens page opens /youtube/login.
  2. The app starts a tiny one-time listener on http://localhost:5050/ (the same address
     get_token.py used, so the Google Cloud settings don't change) and sends the browser to Google.
  3. After you allow access, Google sends the browser back to localhost:5050 with a code.
  4. The app swaps the code for a refresh token, saves it, and sends you back to the app.

Must be done on the PC where the app runs (localhost = this PC).
"""
import os
import secrets
import threading
import time
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, urlencode

import requests
import settings_store

REDIRECT_URI = "http://localhost:5050/"
SCOPE        = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube"
WAIT_SECONDS = 300                     # the listener gives up after 5 minutes

_state  = None
_server = None
_lock   = threading.Lock()


def _page(title, text, ok):
    color = "#1a7f37" if ok else "#d33"
    back  = "http://localhost:5000/#tokens"
    return (f"<!doctype html><meta charset='utf-8'><title>{title}</title>"
            f"<meta http-equiv='refresh' content='{3 if ok else 15};url={back}'>"
            f"<div style='font-family:Arial,sans-serif;max-width:560px;margin:80px auto;text-align:center'>"
            f"<h2 style='color:{color}'>{title}</h2><p>{text}</p>"
            f"<p><a href='{back}'>Back to Express Publisher</a></p></div>").encode("utf-8")


def _exchange(code):
    res = requests.post("https://oauth2.googleapis.com/token", data={
        "code":          code,
        "client_id":     os.getenv("YOUTUBE_CLIENT_ID", "").strip(),
        "client_secret": os.getenv("YOUTUBE_CLIENT_SECRET", "").strip(),
        "redirect_uri":  REDIRECT_URI,
        "grant_type":    "authorization_code",
    }, timeout=30)
    data = res.json()
    if "refresh_token" not in data:
        return False, data.get("error_description") or data.get("error") or "Google sent no refresh token"
    settings_store.save({"YOUTUBE_REFRESH_TOKEN": data["refresh_token"]})
    print("[YouTube] ✅ Connected — new token saved")
    return True, ""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        q = parse_qs(urlparse(self.path).query)
        if "code" not in q and "error" not in q:          # e.g. the browser asking for favicon.ico
            self.send_response(404); self.end_headers(); return
        finished = True
        if q.get("state", [""])[0] != _state:
            # an old or foreign link: answer it, but keep waiting for the real sign-in
            body, ok, finished = _page("YouTube connection failed", "This sign-in link is old — press Connect YouTube again.", False), False, False
        elif "error" in q:
            body, ok = _page("YouTube sign-in cancelled", q["error"][0], False), False
        else:
            try:
                ok, msg = _exchange(q["code"][0])
            except Exception as e:
                ok, msg = False, str(e)
            body = _page("✅ YouTube connected!", "The token is saved. Taking you back to the app…", True) if ok \
                else _page("YouTube connection failed", msg, False)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)
        if finished:
            self.server.done = True

    def log_message(self, *args):
        pass


def _serve(server):
    global _server
    end = time.time() + WAIT_SECONDS
    try:
        while not server.done and time.time() < end:
            server.handle_request()                       # waits at most server.timeout seconds
    finally:
        with _lock:
            server.done = True
            if _server is server:
                _server = None
        server.server_close()


def start_login():
    """Returns (url, "") to send the browser to, or (None, reason)."""
    global _state, _server
    cid    = os.getenv("YOUTUBE_CLIENT_ID", "").strip()
    secret = os.getenv("YOUTUBE_CLIENT_SECRET", "").strip()
    if not cid or not secret:
        return None, "Enter the YouTube Client ID and Client Secret on the API Tokens page, press Save, then try again."
    with _lock:
        _state = secrets.token_urlsafe(16)
        if _server is None or _server.done:               # no listener (or one that is shutting down)
            srv = None
            for _ in range(15):                           # an old one may need a moment to free the port
                try:
                    srv = HTTPServer(("localhost", 5050), _Handler)
                    break
                except OSError:
                    time.sleep(0.2)
            if srv is None:
                return None, ("Port 5050 is busy (is get_token.py still open?). Close it and try again.")
            srv.timeout = 1
            srv.done = False
            _server = srv
            threading.Thread(target=_serve, args=(srv,), daemon=True).start()
    url = "https://accounts.google.com/o/oauth2/auth?" + urlencode({
        "client_id": cid, "redirect_uri": REDIRECT_URI, "scope": SCOPE, "response_type": "code",
        "access_type": "offline", "prompt": "consent", "state": _state,
    })
    return url, ""
