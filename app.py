import os
import json
import time
from datetime import datetime
import uuid
import threading
from flask import Flask, request, jsonify, render_template, send_from_directory, redirect
import paths
import settings_store
if not settings_store.READY:          # (main.py already loads them; this covers "flask run" / tests)
    settings_store.init()
from werkzeug.utils import secure_filename

import database
import ai_caption
import uploader
import scheduler as sched
import tiktok_auth
import x_auth
import youtube_auth
import estimates
import thumbnails
import re
from job_control import JobControl

app = Flask(__name__,
            template_folder=paths.app_file("templates"),     # the page (inside the .exe bundle)
            static_folder=paths.data("static"))              # logos you add yourself (next to the app)
# (CORS removed: the page and the server are on the same address, so other websites
#  don't need — and shouldn't get — access to this app)

UPLOAD_FOLDER = paths.data("uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config["UPLOAD_FOLDER"]        = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"]   = 2 * 1024 * 1024 * 1024  # 2 GB
app.config["TEMPLATES_AUTO_RELOAD"] = True       # page updates show after Ctrl+F5, no restart needed


IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".mpg", ".mpeg", ".3gp", ".wmv", ".flv"}
ALLOWED_UPLOAD_EXTS = IMAGE_EXTS | VIDEO_EXTS


def allowed_file(name):
    """Only real photo/video files — an .html or .js file served from this address could run scripts."""
    return os.path.splitext(name or "")[1].lower() in ALLOWED_UPLOAD_EXTS

def safe_upload_name(original):
    """
    A file name that is safe AND never replaces another upload.
    - Urdu/other non-English names become empty with secure_filename -> give a plain name
    - same name as an existing file (e.g. a scheduled post) -> add a short code
    """
    ext  = os.path.splitext(original or "")[1].lower()
    name = secure_filename(original or "")
    if not name or not os.path.splitext(name)[1]:
        name = f"upload_{datetime.now().strftime('%Y%m%d_%H%M%S')}{ext or '.mp4'}"
    base, ext = os.path.splitext(name)
    while os.path.exists(os.path.join(UPLOAD_FOLDER, name)):
        name = f"{base}_{uuid.uuid4().hex[:4]}{ext}"
    return name


def detect_media_type(filename, sent_type):
    """Trust the file extension over the Video/Image button."""
    ext = os.path.splitext(filename)[1].lower()
    return "image" if ext in IMAGE_EXTS else (sent_type or "video")

# Running/finished background uploads: job_id -> status
UPLOAD_JOBS = {}

database.init_db()
# With debug mode Flask runs two processes; start the scheduler only in the one that serves
# the app (WERKZEUG_RUN_MAIN), otherwise scheduled posts would be published twice.
if os.environ.get("PUBLISHER_DEBUG_RELOADER") != "1" or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
    sched.start()

@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    return resp


# ── FRONTEND ────────────────────────────────────────────
@app.route("/")
def index():
    return render_template("index.html")

# ── PUBLIC MEDIA (for Instagram via ngrok) ───────────────
@app.route("/uploads/<path:filename>")
def serve_upload(filename):
    """Serve uploaded files publicly so Instagram can download them via ngrok."""
    return send_from_directory(UPLOAD_FOLDER, filename)

# ── PRIVACY POLICY & TERMS (required by TikTok app settings) ──
POLICY_STYLE = "font-family:Arial,sans-serif;max-width:760px;margin:40px auto;padding:0 16px;line-height:1.6;color:#222"

@app.route("/privacy")
def privacy():
    return f"""<html><head><title>Privacy Policy - Express Publisher</title></head>
<body style="{POLICY_STYLE}">
<h1>Privacy Policy</h1>
<p>Express Publisher is an internal tool used by Express News Channel staff to publish
the channel's own videos and images to its official social media accounts.</p>
<h3>What we access</h3>
<p>When an account is connected, the tool receives an access token and basic profile
information (such as account ID and display name) from the platform. It uses these only
to upload content the user chooses and to show which account is connected.</p>
<h3>Storage</h3>
<p>Tokens are stored only on the channel's own server. Uploaded files are kept temporarily
so they can be sent to the selected platforms. We do not sell or share any data with third parties.</p>
<h3>Removing access</h3>
<p>You can disconnect the tool at any time from your platform account settings.</p>
<h3>Contact</h3>
<p>For questions, contact the Express News Channel digital team.</p>
</body></html>"""

@app.route("/terms")
def terms():
    return f"""<html><head><title>Terms of Service - Express Publisher</title></head>
<body style="{POLICY_STYLE}">
<h1>Terms of Service</h1>
<p>Express Publisher is an internal publishing tool for authorized Express News Channel staff.</p>
<ul>
<li>Only authorized staff may use the tool.</li>
<li>Users must only publish content that Express News Channel owns or has the right to publish.</li>
<li>All content must follow the rules of each platform (YouTube, Facebook, Instagram, TikTok).</li>
<li>The tool is provided as-is for internal use, and access can be removed at any time.</li>
</ul>
<p>For questions, contact the Express News Channel digital team.</p>
</body></html>"""

# ── TIKTOK LOGIN ────────────────────────────────────────
def _simple_page(title, message, color):
    return f"""<html><body style="font-family:Arial,sans-serif;text-align:center;padding:60px;">
<h2 style="color:{color};">{title}</h2><p>{message}</p>
<p><a href="/">Back to Express Publisher</a></p></body></html>"""

@app.route("/x/login")
def x_login():
    if not os.getenv("X_CLIENT_ID", "").strip():
        return _simple_page("X not configured",
                            "Enter the X Client ID (and Client Secret) on the API Tokens page, press Save, then try again.", "#d33")
    return redirect(x_auth.build_login_url())

@app.route("/x/callback")
def x_callback():
    if request.args.get("error"):
        print(f"[X] ❌ Login error from X: {dict(request.args)}")
        return _simple_page("X login cancelled", request.args.get("error_description", request.args.get("error")), "#d33")
    ok, msg = x_auth.exchange_code(request.args.get("code", ""), request.args.get("state", ""))
    if ok:
        return _simple_page("✅ X connected!", "The token is saved. You can close this tab.", "#1a7f37")
    return _simple_page("X connection failed", msg, "#d33")

@app.route("/youtube/login")
def youtube_login():
    url, why = youtube_auth.start_login()
    if not url:
        return _simple_page("YouTube not ready", why, "#d33")
    return redirect(url)

@app.route("/tiktok/login")
def tiktok_login():
    if not os.getenv("TIKTOK_CLIENT_SECRET", "").strip():
        return _simple_page("TikTok not configured",
                            "Enter the TikTok Client Secret on the API Tokens page, press Save, then try again.", "#d33")
    url = tiktok_auth.build_login_url()
    if not url:
        return _simple_page("TikTok not configured",
                            "Enter the TikTok Client Key on the API Tokens page, press Save, then try again.", "#d33")
    return redirect(url)

@app.route("/tiktok/callback")
def tiktok_callback():
    if request.args.get("error"):
        print(f"[TikTok] ❌ Login error from TikTok: {dict(request.args)}")
        return _simple_page("TikTok login cancelled",
                            request.args.get("error_description", request.args.get("error")), "#d33")
    ok, msg = tiktok_auth.exchange_code(request.args.get("code", ""), request.args.get("state", ""))
    if ok:
        return _simple_page("✅ TikTok connected!", "The token is saved. You can close this tab.", "#1a7f37")
    return _simple_page("TikTok connection failed", msg, "#d33")

# ── AI CAPTIONS ─────────────────────────────────────────
@app.route("/api/captions", methods=["POST"])
def captions():
    data       = request.json or {}
    topic      = data.get("topic", "")
    extra      = data.get("extra", "")
    media_type = data.get("media_type", "video")
    platforms  = data.get("platforms", [])
    if not topic:
        return jsonify({"error": "Topic is required"}), 400
    result = ai_caption.generate_captions(topic, extra, media_type, platforms)
    return jsonify({"captions": result})

# ── THUMBNAIL / COVER ───────────────────────────────────
THUMB_FOLDER = os.path.join(UPLOAD_FOLDER, "thumbs")

@app.route("/api/thumbnail", methods=["POST"])
def make_thumbnail():
    """
    Receives an image (uploaded picture or a video frame) and makes the right
    size for the chosen platforms. Send thumb_id to update an existing set
    (e.g. replace only Instagram with a video frame).
    """
    if "image" not in request.files:
        return jsonify({"error": "No image attached"}), 400
    vertical  = request.form.get("vertical") == "1"
    platforms = [p for p in request.form.get("platforms", "yt,fb,ig").split(",") if p in ("yt", "fb", "ig", "x")]
    tiktok    = request.form.get("tiktok") == "1"          # image is a video FRAME for TikTok's cover
    if not platforms and not tiktok:
        return jsonify({"error": "Select a platform first"}), 400

    thumb_id = request.form.get("thumb_id", "")
    if not re.fullmatch(r"[0-9a-f]{12}", thumb_id or ""):
        thumb_id = uuid.uuid4().hex[:12]
    out_dir = os.path.join(THUMB_FOLDER, thumb_id)
    os.makedirs(out_dir, exist_ok=True)

    ext = os.path.splitext(request.files["image"].filename or "")[1].lower() or ".jpg"
    if ext not in IMAGE_EXTS:
        ext = ".jpg"                      # never keep a non-image extension in the public folder
    src = os.path.join(out_dir, f"source_{uuid.uuid4().hex[:6]}{ext}")
    request.files["image"].save(src)
    try:
        result = thumbnails.make_variants(src, out_dir, vertical, platforms, tiktok_preview=tiktok)
    except Exception as e:
        return jsonify({"error": f"Could not read that image: {e}"}), 400

    stamp = int(time.time() * 1000)
    urls  = {p: f"/uploads/thumbs/{thumb_id}/{os.path.basename(path)}?v={stamp}"
             for p, path in result["files"].items()}
    return jsonify({"thumb_id": thumb_id, "urls": urls, "info": result["info"],
                    "vertical": vertical, "warnings": result["warnings"]})


@app.route("/api/thumbnail/remove", methods=["POST"])
def remove_thumbnail():
    """Remove ONE platform's thumbnail, so that platform uses its own default again."""
    data     = request.json or {}
    thumb_id = data.get("thumb_id", "")
    platform = data.get("platform", "")
    if not re.fullmatch(r"[0-9a-f]{12}", thumb_id or "") or platform not in thumbnails.FILES:
        return jsonify({"error": "Bad request"}), 400
    path = os.path.join(THUMB_FOLDER, thumb_id, thumbnails.FILES[platform])
    if os.path.exists(path):
        os.remove(path)
    return jsonify({"success": True})


def read_extras(form):
    """Thumbnail + TikTok cover choices sent with a publish/schedule request."""
    extras = {}
    # Convert switch on the page (default on)
    extras["convert"] = form.get("convert", "1") != "0"
    thumb_id = form.get("thumb_id", "")
    if re.fullmatch(r"[0-9a-f]{12}", thumb_id or ""):
        folder = os.path.join(THUMB_FOLDER, thumb_id)
        files  = {"yt": "youtube.jpg", "fb": "facebook.jpg", "ig": "instagram.jpg", "x": "x.jpg"}
        thumbs = {p: os.path.join(folder, f) for p, f in files.items() if os.path.exists(os.path.join(folder, f))}
        if thumbs:
            extras["thumbs"] = thumbs
        if "ig" in thumbs:
            extras["ig_cover"] = f"thumbs/{thumb_id}/instagram.jpg"      # path under /uploads for Instagram
    # YouTube: "short" or "video" (only sent for vertical/square videos up to 3 min)
    if form.get("yt_format") in ("short", "video"):
        extras["yt_format"] = form.get("yt_format")
    try:
        sec = float(form.get("tt_cover_sec", ""))
        if sec >= 0:
            extras["tt_cover_ms"] = int(sec * 1000)
    except ValueError:
        pass
    return extras

# ── PUBLISH NOW ─────────────────────────────────────────
@app.route("/api/upload", methods=["POST"])
def upload():
    if "file" not in request.files:
        return jsonify({"error": "No file attached"}), 400
    file      = request.files["file"]
    if not allowed_file(file.filename):
        return jsonify({"error": "Only photo and video files can be published"}), 400
    filename  = safe_upload_name(file.filename)
    filepath  = os.path.join(app.config["UPLOAD_FOLDER"], filename)
    file.save(filepath)
    media_type = detect_media_type(filename, request.form.get("media_type", "video"))
    platforms  = json.loads(request.form.get("platforms", "[]"))
    captions   = json.loads(request.form.get("captions",  "{}"))
    extras     = read_extras(request.form)
    # Publish in the background so the page can show each platform as it finishes
    job_id  = uuid.uuid4().hex[:12]
    control = JobControl()
    est     = estimates.estimate(os.path.getsize(filepath), media_type, platforms,
                                 convert=extras.get("convert", True))
    UPLOAD_JOBS[job_id] = {"platforms": platforms, "results": {}, "done": False,
                           "estimate_seconds": est["total_seconds"], "control": control}

    def run_job():
        def on_result(platform, result):
            UPLOAD_JOBS[job_id]["results"][platform] = result
        try:
            results = uploader.upload_to_platforms(
                filepath, filename, media_type, platforms, captions,
                on_result=on_result, job=control, extras=extras,
            )
        except Exception as e:
            results = {p: {"success": False, "error": str(e)} for p in platforms}
        all_ok  = all(r.get("success") for r in results.values())
        stopped = any(r.get("cancelled") for r in results.values())
        status  = "Done" if all_ok else ("Stopped" if stopped else "Failed")
        database.add_history(filename, media_type, platforms, captions, status, results)
        UPLOAD_JOBS[job_id].update(results=results, done=True, success=all_ok,
                                   stopped=stopped, status=status)

    threading.Thread(target=run_job, daemon=True).start()
    return jsonify({"job_id": job_id, "estimate_seconds": est["total_seconds"]})

@app.route("/api/upload/status/<job_id>", methods=["GET"])
def upload_status(job_id):
    job = UPLOAD_JOBS.get(job_id)
    if not job:
        return jsonify({"error": "Unknown upload job (did Flask restart?)"}), 404
    control = job["control"]
    info = {k: v for k, v in job.items() if k != "control"}
    info["results"]         = dict(job["results"])      # copies: other threads keep updating these
    info["progress"]        = dict(control.progress)
    info["stage"]           = control.stage
    info["elapsed_seconds"] = round(time.time() - control.started)
    info["stopping"]        = control.cancelled and not job["done"]
    return jsonify(info)

@app.route("/api/upload/cancel/<job_id>", methods=["POST"])
def cancel_upload(job_id):
    """Stop button: asks every running platform upload to stop as soon as it can."""
    job = UPLOAD_JOBS.get(job_id)
    if not job:
        return jsonify({"error": "Unknown upload job"}), 404
    job["control"].cancel()
    print(f"[Uploader] ⏹ Stop requested for upload {job_id}")
    return jsonify({"success": True})

@app.route("/api/youtube/usage", methods=["GET"])
def youtube_usage():
    """How many YouTube uploads in the last 24 hours, out of our daily cap."""
    import youtube_limit
    return jsonify(youtube_limit.usage())

@app.route("/api/estimate", methods=["POST"])
def estimate_time():
    """Rough time estimate shown before publishing."""
    data = request.json or {}
    return jsonify(estimates.estimate(
        int(data.get("size_bytes", 0)),
        data.get("media_type", "video"),
        data.get("platforms", []),
        convert=False,                 # no Convert switch any more (only FB/IG get a smaller copy)
    ))

# ── SCHEDULE ────────────────────────────────────────────
@app.route("/api/schedule", methods=["POST"])
def schedule_post():
    if "file" not in request.files:
        return jsonify({"error": "No file attached"}), 400
    file      = request.files["file"]
    if not allowed_file(file.filename):
        return jsonify({"error": "Only photo and video files can be scheduled"}), 400
    # Check the time BEFORE saving the file, so a refused schedule leaves nothing behind
    scheduled_at = request.form.get("scheduled_at", "")
    if not scheduled_at:
        return jsonify({"error": "scheduled_at is required"}), 400
    try:
        when = datetime.strptime(scheduled_at, "%Y-%m-%d %H:%M")
    except ValueError:
        return jsonify({"error": "Date/time format must be YYYY-MM-DD HH:MM"}), 400
    if when <= datetime.now():
        return jsonify({"error": "That time has already passed — pick a time in the future"}), 400
    filename  = safe_upload_name(file.filename)
    filepath  = os.path.join(app.config["UPLOAD_FOLDER"], filename)
    file.save(filepath)
    media_type   = detect_media_type(filename, request.form.get("media_type", "video"))
    platforms    = json.loads(request.form.get("platforms",    "[]"))
    captions     = json.loads(request.form.get("captions",     "{}"))
    # Keep the thumbnail choice with the scheduled post (stored alongside the captions)
    extras = read_extras(request.form)
    if extras:
        captions["_extras"] = extras
    job_id = database.add_schedule(
        filename, filepath, media_type, platforms, captions, scheduled_at
    )
    start_at, lead = sched.schedule_job(job_id, scheduled_at)
    minutes_left   = (when - datetime.now()).total_seconds() / 60
    return jsonify({"success": True, "job_id": job_id, "scheduled_at": scheduled_at,
                    "starts_at": start_at.strftime("%I:%M %p").lstrip("0"),
                    "lead_minutes": round(lead / 60),
                    # less time left than the upload needs -> it may go live a little late
                    "late_risk": minutes_left < lead / 60})

# ── HISTORY ─────────────────────────────────────────────
@app.route("/api/history", methods=["GET"])
def history():
    return jsonify({"history": database.get_history()})

# ── GET SCHEDULE ────────────────────────────────────────
@app.route("/api/schedule", methods=["GET"])
def get_schedule():
    include_recent = request.args.get("all") == "1"
    rows = database.get_schedule(include_recent)
    for r in rows:
        # one damaged row must never hide the whole list
        try:
            r["platforms"] = json.loads(r.get("platforms") or "[]")
        except Exception:
            r["platforms"] = []
        try:
            r["result"] = json.loads(r["result"]) if r.get("result") else None
        except Exception:
            r["result"] = None
        r.pop("captions", None)                     # not needed on the page
        if r.get("status") == "running":
            try:
                r["live"] = sched.live_info(r["id"])  # live progress while it publishes
            except Exception as e:
                print(f"[Schedule] live info failed for #{r.get('id')}: {e}")
    return jsonify({"schedule": rows})

# ── CANCEL SCHEDULE ─────────────────────────────────────
@app.route("/api/schedule/<int:job_id>", methods=["DELETE"])
def cancel_schedule(job_id):
    outcome = sched.cancel_job(job_id)            # "removed" or "stopping"
    return jsonify({"success": True, "outcome": outcome})

# ── API TOKENS & SETTINGS (saved encrypted in settings.dat, not .env) ──────
MASK = "••••••••"

# Everything the app can be set up with, grouped per platform.
# secret=True -> never sent back to the page (only "set" + last 4 characters).
SETTINGS = [
    {"id": "general", "title": "General", "fields": [
        {"key": "PUBLIC_MEDIA_URL", "label": "Public link to the uploads folder",
         "help": "Your ngrok address or domain + /uploads. Instagram and TikTok photos download files through it.",
         "placeholder": "https://your-address.ngrok-free.dev/uploads"},
    ]},
    {"id": "yt", "title": "YouTube", "connect": "/youtube/login", "token": "YOUTUBE_REFRESH_TOKEN",
     "note": "Google Cloud Console → Credentials → your OAuth client. Press Save, then Connect YouTube (on the PC where the app runs).",
     "fields": [
        {"key": "YOUTUBE_CLIENT_ID", "label": "Client ID", "placeholder": "1234-abc.apps.googleusercontent.com"},
        {"key": "YOUTUBE_CLIENT_SECRET", "label": "Client secret", "secret": True, "placeholder": "GOCSPX-..."},
        {"key": "YOUTUBE_REFRESH_TOKEN", "label": "Refresh token", "secret": True,
         "help": "Filled in by Connect YouTube — or paste one.", "placeholder": "1//0..."},
        {"key": "YOUTUBE_CHANNEL_ID", "label": "Channel ID", "optional": True, "placeholder": "UC..."},
        {"key": "YOUTUBE_DAILY_LIMIT", "label": "Daily upload limit", "optional": True, "placeholder": "120"},
    ]},
    {"id": "meta", "title": "Facebook & Instagram", "token": "META_ACCESS_TOKEN",
     "note": "From Meta for Developers → Graph API Explorer (a long-lived Page token).",
     "fields": [
        {"key": "META_ACCESS_TOKEN", "label": "Page access token", "secret": True, "placeholder": "EAAB..."},
        {"key": "META_FB_PAGE_ID", "label": "Facebook Page ID", "placeholder": "1029384756"},
        {"key": "META_IG_ACCOUNT_ID", "label": "Instagram account ID", "placeholder": "17841400..."},
        {"key": "IG_MAX_MINUTES", "label": "Instagram max video minutes", "optional": True, "placeholder": "20",
         "help": "Applies after the app restarts."},
    ]},
    {"id": "tt", "title": "TikTok", "connect": "/tiktok/login", "token": "TIKTOK_ACCESS_TOKEN",
     "note": "TikTok for Developers → your app. Press Save, then Connect TikTok.",
     "fields": [
        {"key": "TIKTOK_CLIENT_KEY", "label": "Client key", "placeholder": "aw..."},
        {"key": "TIKTOK_CLIENT_SECRET", "label": "Client secret", "secret": True},
        {"key": "TIKTOK_REDIRECT_URI", "label": "Redirect URI", "optional": True,
         "help": "Leave empty to use your public link + /tiktok/callback.", "placeholder": "https://.../tiktok/callback"},
        {"key": "TIKTOK_ACCESS_TOKEN", "label": "Access token", "secret": True, "help": "Filled in by Connect TikTok."},
        {"key": "TIKTOK_REFRESH_TOKEN", "label": "Refresh token", "secret": True, "help": "Filled in by Connect TikTok."},
        {"key": "TIKTOK_PRIVACY", "label": "Who can see posts", "optional": True,
         "options": ["SELF_ONLY", "PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR"],
         "help": "Keep SELF_ONLY until TikTok has approved (audited) your app."},
        {"key": "TIKTOK_MODE", "label": "Posting mode", "optional": True, "options": ["direct", "draft"],
         "help": "draft = goes to the TikTok inbox to finish in the app."},
    ]},
    {"id": "x", "title": "X (Twitter)", "connect": "/x/login", "token": "X_REFRESH_TOKEN",
     "note": "X Developer Portal → your app → Keys and tokens (OAuth 2.0). Press Save, then Connect X.",
     "fields": [
        {"key": "X_CLIENT_ID", "label": "Client ID"},
        {"key": "X_CLIENT_SECRET", "label": "Client secret", "secret": True},
        {"key": "X_REDIRECT_URI", "label": "Redirect URI", "optional": True,
         "help": "Leave empty to use your public link + /x/callback.", "placeholder": "https://.../x/callback"},
        {"key": "X_ACCESS_TOKEN", "label": "Access token", "secret": True, "help": "Filled in by Connect X."},
        {"key": "X_REFRESH_TOKEN", "label": "Refresh token", "secret": True, "help": "Filled in by Connect X."},
        {"key": "X_MAX_CHARS", "label": "Max post length", "optional": True, "placeholder": "280",
         "help": "280 for normal accounts; Premium accounts can post longer."},
    ]},
]
SETTING_KEYS = {f["key"]: f for g in SETTINGS for f in g["fields"]}
SECRET_KEYS  = {k for k, f in SETTING_KEYS.items() if f.get("secret")}


def _shown(key):
    """What the page may see of a value: secrets only as ••••••••1234."""
    val = os.getenv(key, "").strip()
    if key in SECRET_KEYS and val:
        return MASK + val[-4:]
    return val


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "GET":
        groups = []
        for g in SETTINGS:
            fields = [dict(f, value=_shown(f["key"]), set=bool(os.getenv(f["key"], "").strip())) for f in g["fields"]]
            item = {k: v for k, v in g.items() if k != "fields"}
            item["fields"] = fields
            if g.get("token"):
                item["connected"] = bool(os.getenv(g["token"], "").strip())
            groups.append(item)
        return jsonify({"groups": groups, "file": os.path.basename(settings_store.FILE)})

    # POST {"KEY": "new value"}  — a value of null clears it; masked values are left alone
    data = request.json or {}
    changes = {}
    for key, val in data.items():
        if key not in SETTING_KEYS:
            continue
        if val is None:
            changes[key] = None
            continue
        val = str(val).strip()
        if not val or MASK in val:
            continue
        changes[key] = val
    try:
        if changes:
            settings_store.save(changes)
        return jsonify({"success": True, "saved": len(changes)})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/tokens", methods=["GET"])
def api_tokens():
    """Short status for the sidebar (Connected / Not set) — secrets only masked."""
    keys = ["YOUTUBE_REFRESH_TOKEN", "META_ACCESS_TOKEN",
            "TIKTOK_ACCESS_TOKEN", "META_IG_ACCOUNT_ID", "PUBLIC_MEDIA_URL"]
    result = {k: _shown(k) for k in keys}
    result["X_CONNECTED"] = "yes" if os.getenv("X_REFRESH_TOKEN", "").strip() else ""
    return jsonify(result)