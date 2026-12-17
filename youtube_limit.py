"""
Our own daily cap for YouTube uploads, so the app stops BEFORE YouTube refuses.

- Counts YouTube uploads in the last 24 hours (a rolling window, like YouTube's own limit).
- The cap is "YouTube daily limit" on the API Tokens page (default 120).
- A slot is reserved before uploading and given back if the upload fails,
  so two uploads running at the same time can't both squeeze past the cap.
"""
import json
import os
import threading
import time

import paths
COUNT_FILE = paths.data("youtube_usage.json")
WINDOW     = 24 * 3600
_lock      = threading.Lock()


def get_limit():
    try:
        return max(0, int(os.getenv("YOUTUBE_DAILY_LIMIT", "120")))
    except ValueError:
        return 120


def _load():
    try:
        with open(COUNT_FILE, "r", encoding="utf-8") as f:
            stamps = json.load(f)
    except Exception:
        stamps = []
    now = time.time()
    return [t for t in stamps if now - t < WINDOW]          # keep only the last 24 hours


def _save(stamps):
    try:
        with open(COUNT_FILE, "w", encoding="utf-8") as f:
            json.dump(stamps, f)
    except Exception:
        pass


def usage():
    """{"used", "limit", "left", "next_free_in"} — next_free_in = seconds until a slot frees up."""
    with _lock:
        stamps = _load()
    limit = get_limit()
    used  = len(stamps)
    nxt   = int(WINDOW - (time.time() - min(stamps))) if stamps and used >= limit else 0
    return {"used": used, "limit": limit, "left": max(0, limit - used), "next_free_in": nxt}


def reserve():
    """Take one slot. Returns a ticket (timestamp) or None if the cap is reached."""
    with _lock:
        stamps = _load()
        if len(stamps) >= get_limit():
            return None
        ticket = time.time()
        stamps.append(ticket)
        _save(stamps)
        return ticket


def release(ticket):
    """Give a slot back (the upload failed, so it shouldn't count)."""
    if ticket is None:
        return
    with _lock:
        stamps = _load()
        if ticket in stamps:
            stamps.remove(ticket)
            _save(stamps)
