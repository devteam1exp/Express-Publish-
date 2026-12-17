"""
TikTok login + token handling.

How it works:
  1. /tiktok/login     -> sends you to TikTok to log in and approve
  2. /tiktok/callback  -> TikTok sends you back with a "code"
  3. We swap the code for an access token (lasts 24 h) and a
     refresh token (lasts 1 year) and save both in .env
  4. get_valid_token() renews the access token automatically
     when it is about to expire.
"""
import os
import time
import secrets
import requests

from env_store import save_env_values

AUTH_URL  = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"


def get_scopes():
    """
    TIKTOK_MODE=direct (default) -> also ask for video.publish (post straight to profile)
    TIKTOK_MODE=draft            -> only video.upload (send to TikTok inbox as draft)
    video.publish must also be added under Scopes in the TikTok developer portal.
    """
    if os.getenv("TIKTOK_MODE", "direct").strip().lower() == "draft":
        return "user.info.basic,video.upload"
    return "user.info.basic,video.upload,video.publish"

# Remember the "state" value between /login and /callback (security check).
# Kept in a small file so it survives a Flask restart/reload in between.
import paths
STATE_FILE = paths.data("tiktok_state.txt")


def _remember_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        f.write(f"{state}|{int(time.time())}")


def _check_state(state):
    """True if this state matches the last login started in the past 15 minutes."""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            saved, created = f.read().strip().split("|")
        os.remove(STATE_FILE)
    except Exception:
        return False
    return state == saved and time.time() - int(created) < 900


def get_redirect_uri():
    """Use TIKTOK_REDIRECT_URI if set, otherwise build it from the ngrok URL."""
    uri = os.getenv("TIKTOK_REDIRECT_URI", "").strip()
    if uri:
        return uri
    base = os.getenv("PUBLIC_MEDIA_URL", "").strip().rstrip("/")
    if base.endswith("/uploads"):
        base = base[: -len("/uploads")]
    return base + "/tiktok/callback"


def build_login_url():
    client_key = os.getenv("TIKTOK_CLIENT_KEY", "").strip()
    if not client_key:
        return None
    state = secrets.token_urlsafe(16)
    _remember_state(state)
    params = {
        "client_key":    client_key,
        "scope":         get_scopes(),
        "response_type": "code",
        "redirect_uri":  get_redirect_uri(),
        "state":         state,
    }
    return AUTH_URL + "?" + requests.compat.urlencode(params)


def _save_tokens(data):
    """Save the token response from TikTok into .env"""
    expires_at = int(time.time()) + int(data.get("expires_in", 86400))
    save_env_values({
        "TIKTOK_ACCESS_TOKEN":  data["access_token"],
        "TIKTOK_REFRESH_TOKEN": data.get("refresh_token", os.getenv("TIKTOK_REFRESH_TOKEN", "")),
        "TIKTOK_TOKEN_EXPIRES": str(expires_at),
        "TIKTOK_OPEN_ID":       data.get("open_id", ""),
        "TIKTOK_SCOPE":         data.get("scope", os.getenv("TIKTOK_SCOPE", "")),
    })


def exchange_code(code, state):
    """Called by /tiktok/callback. Returns (ok, message)."""
    print("[TikTok] Callback received — exchanging code for token...")
    if not code:
        return False, "TikTok did not send a code — click Connect TikTok again."
    if not _check_state(state):
        print("[TikTok] ❌ State check failed (login started too long ago or Flask restarted mid-login)")
        return False, "Login session expired — click Connect TikTok again and finish within 15 minutes."

    res = requests.post(
        TOKEN_URL,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key":    os.getenv("TIKTOK_CLIENT_KEY", "").strip(),
            "client_secret": os.getenv("TIKTOK_CLIENT_SECRET", "").strip(),
            "code":          code,
            "grant_type":    "authorization_code",
            "redirect_uri":  get_redirect_uri(),
        },
    )
    data = res.json()
    if "access_token" not in data:
        print(f"[TikTok] ❌ Token exchange failed: {data}")
        return False, f"TikTok did not return a token: {data}"

    _save_tokens(data)
    print("[TikTok] ✅ Connected — token saved")
    return True, "TikTok connected!"


def get_valid_token():
    """Return a working access token, refreshing it first if needed."""
    token      = os.getenv("TIKTOK_ACCESS_TOKEN", "").strip()
    refresh    = os.getenv("TIKTOK_REFRESH_TOKEN", "").strip()
    expires_at = int(os.getenv("TIKTOK_TOKEN_EXPIRES", "0") or 0)

    # Real TikTok access tokens start with "act." — ignore anything else
    # (for example the Client Secret pasted into the wrong field)
    if token and not token.startswith("act."):
        print("[TikTok] ⚠️  TIKTOK_ACCESS_TOKEN is not a real TikTok token — click 'Connect TikTok'")
        token = ""

    # Still valid for at least 5 more minutes -> use it
    if token and time.time() < expires_at - 300:
        return token

    # No refresh token (e.g. token was pasted by hand) -> just try what we have
    if not refresh:
        return token or None

    print("[TikTok] Access token expired — refreshing...")
    res = requests.post(
        TOKEN_URL,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key":    os.getenv("TIKTOK_CLIENT_KEY", "").strip(),
            "client_secret": os.getenv("TIKTOK_CLIENT_SECRET", "").strip(),
            "grant_type":    "refresh_token",
            "refresh_token": refresh,
        },
    )
    data = res.json()
    if "access_token" not in data:
        print(f"[TikTok] ❌ Refresh failed: {data}")
        return None

    _save_tokens(data)
    print("[TikTok] ✅ Token refreshed")
    return data["access_token"]


def can_direct_post():
    """True if the connected TikTok account allowed the video.publish permission."""
    return "video.publish" in os.getenv("TIKTOK_SCOPE", "")
