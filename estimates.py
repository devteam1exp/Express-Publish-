"""
Estimates how long a publish will take, and learns from real uploads.

After every upload it saves how fast each platform really was
(upload_stats.json), so estimates get more accurate over time.
"""
import json
import os
import threading

import paths
STATS_FILE = paths.data("upload_stats.json")
MB = 1024 * 1024
_lock = threading.Lock()

# Starting guesses (seconds per MB and fixed seconds per platform)
DEFAULTS = {
    "convert_sec_per_mb": 0.3,     # converting the video on this PC
    "convert_ratio":      0.4,     # converted size / original size
    "rate":     {"yt": 3.0, "fb": 3.0, "tt": 3.0, "ig": 1.5, "x": 3.0},
    "overhead": {"yt": 10,  "fb": 10,  "tt": 20,  "ig": 60,  "x": 30},
}
CONVERT_ABOVE_MB = 40   # same rule as video_prep.py


def _load():
    stats = json.loads(json.dumps(DEFAULTS))     # deep copy
    try:
        with open(STATS_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        stats["convert_sec_per_mb"] = saved.get("convert_sec_per_mb", stats["convert_sec_per_mb"])
        stats["convert_ratio"]      = saved.get("convert_ratio", stats["convert_ratio"])
        stats["rate"].update(saved.get("rate", {}))
    except Exception:
        pass
    return stats


def _save(stats):
    try:
        with open(STATS_FILE, "w", encoding="utf-8") as f:
            json.dump(stats, f, indent=2)
    except Exception:
        pass


def estimate(size_bytes, media_type, platforms, convert=True):
    """Returns {"total_seconds", "convert_seconds", "per_platform": {p: seconds}}"""
    stats   = _load()
    size_mb = max(size_bytes / MB, 0.1)

    convert_s, upload_mb = 0, size_mb
    if media_type == "video" and convert and size_mb > CONVERT_ABOVE_MB \
            and os.getenv("VIDEO_OPTIMIZE", "on").strip().lower() not in ("off", "0", "false", "no"):
        convert_s = size_mb * stats["convert_sec_per_mb"]
        upload_mb = size_mb * stats["convert_ratio"]

    per = {}
    for p in platforms:
        overhead = stats["overhead"].get(p, 15)
        if media_type == "image":
            overhead = min(overhead, 15)
        per[p] = round(overhead + upload_mb * stats["rate"].get(p, 3.0))

    total = round(convert_s + (max(per.values()) if per else 0))
    return {"total_seconds": total, "convert_seconds": round(convert_s), "per_platform": per}


def record_conversion(orig_bytes, new_bytes, seconds):
    with _lock:
        stats = _load()
        orig_mb = max(orig_bytes / MB, 0.1)
        stats["convert_sec_per_mb"] = round(0.6 * stats["convert_sec_per_mb"] + 0.4 * (seconds / orig_mb), 3)
        stats["convert_ratio"]      = round(0.6 * stats["convert_ratio"] + 0.4 * (new_bytes / orig_bytes), 3)
        _save(stats)


def record_platform(platform, uploaded_bytes, seconds):
    with _lock:
        stats = _load()
        mb = uploaded_bytes / MB
        if mb < 5:
            return                                    # too small to learn from (fixed delays dominate)
        overhead = stats["overhead"].get(platform, 15)
        observed = min(30.0, max(0.2, (seconds - overhead) / mb))
        old      = stats["rate"].get(platform, 3.0)
        stats["rate"][platform] = round(0.6 * old + 0.4 * observed, 3)
        _save(stats)
