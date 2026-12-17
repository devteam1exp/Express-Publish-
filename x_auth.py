"""
X (Twitter) login + token handling — OAuth 2.0 with PKCE.

How it works:
  1. /x/login     -> sends you to X to log in and approve
  2. /x/callback  -> X sends you back with a "code"
  3. We swap the code for an access token (lasts 2 hours) and a refresh
     token, and save both in .env
  4. get_valid_token() renews the access token automatically.
     X gives a NEW refresh token every time, so we always save the new one.
"""
import base64
import hashlib
import json
import os
import secrets
import threading
import time
import requests

from env_store import save_env_values

AUTH_URL  = "https://x.com/i/oauth2/authorize"
TOKEN_URL = "https://api.x.com/2/oauth2/token"
SCOPES    = "tweet.read tweet.write users.read media.write offline.access"

# state + PKCE verifier kept in a small file so a Flask restart mid-login doesn't break it
import paths
STATE_FILE = paths.data("x_state.json")


def get_redirect_uri():
    """Use X_REDIRECT_URI if set, otherwise build it from the ngrok URL."""
    uri = os.getenv("X_REDIRECT_URI", "").strip()
    if uri:
        return uri
    base = os.getenv("PUBLIC_MEDIA_URL", "").strip().rstrip("/")
    if base.endswith("/uploads"):
        base = base[: -len("/uploads")]
    return base + "/x/callback"


def _client():
    return os.getenv("X_CLIENT_ID", "").strip(), os.getenv("X_CLIENT_SECRET", "").strip()


def _token_request(data):
    """POST to X's token endpoint. Confidential apps (with a secret) use Basic auth."""
    client_id, client_secret = _client()
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if client_secret:
        basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        headers["Authorization"] = f"Basic {basic}"
    else:
        data["client_id"] = client_id
    res = requests.post(TOKEN_URL, data=data, headers=headers, timeout=30)
    try:
        return res.json()
    except ValueError:
        return {"error": f"HTTP {res.status_code}: {res.text[:200]}"}


def build_login_url():
    client_id, _ = _client()
    if not client_id:
        return None
    state    = secrets.token_urlsafe(16)
    verifier = secrets.token_urlsafe(64)[:100]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"state": state, "verifier": verifier, "time": int(time.time())}, f)
    params = {
        "response_type":         "code",
        "client_id":             client_id,
        "redirect_uri":          get_redirect_uri(),
        "scope":                 SCOPES,
        "state":                 state,
        "code_challenge":        challenge,
        "code_challenge_method": "S256",
    }
    return AUTH_URL + "?" + requests.compat.urlencode(params)


def _save_tokens(data):
    expires_at = int(time.time()) + int(data.get("expires_in", 7200))
    save_env_values({
        "X_ACCESS_TOKEN":  data["access_token"],
        "X_REFRESH_TOKEN": data.get("refresh_token", os.getenv("X_REFRESH_TOKEN", "")),
        "X_TOKEN_EXPIRES": str(expires_at),
    })


def exchange_code(code, state):
    """Called by /x/callback. Returns (ok, message)."""
    print("[X] Callback received — exchanging code for token...")
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        os.remove(STATE_FILE)
    except Exception:
        return False, "Login session expired — click Connect X again."
    if not code or state != saved.get("state") or time.time() - saved.get("time", 0) > 900:
        return False, "Login session expired — click Connect X again and finish within 15 minutes."

    data = _token_request({
        "grant_type":    "authorization_code",
        "code":          code,
        "redirect_uri":  get_redirect_uri(),
        "code_verifier": saved["verifier"],
    })
    if "access_token" not in data:
        print(f"[X] ❌ Token exchange failed: {data}")
        return False, f"X did not return a token: {data}"
    _save_tokens(data)
    print("[X] ✅ Connected — token saved")
    return True, "X connected!"


# X gives a NEW refresh token on every refresh and the old one stops working, so two
# uploads refreshing at the same moment (e.g. a scheduled post + a manual one) would
# break the login. The lock makes them take turns.
_refresh_lock = threading.Lock()


def get_valid_token():
    """Return a working access token, refreshing it first if needed."""
    with _refresh_lock:
        return _get_valid_token()


def _get_valid_token():
    token      = os.getenv("X_ACCESS_TOKEN", "").strip()
    refresh    = os.getenv("X_REFRESH_TOKEN", "").strip()
    expires_at = int(os.getenv("X_TOKEN_EXPIRES", "0") or 0)

    if token and time.time() < expires_at - 300:
        return token
    if not refresh:
        return token or None

    print("[X] Access token expired — refreshing...")
    data = _token_request({"grant_type": "refresh_token", "refresh_token": refresh})
    if "access_token" not in data:
        print(f"[X] ❌ Refresh failed: {data}")
        return None
    _save_tokens(data)
    print("[X] ✅ Token refreshed")
    return data["access_token"]
