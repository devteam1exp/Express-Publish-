import io
import os
import json
import time
import uuid
from datetime import datetime, timezone
import requests
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.errors import HttpError

from job_control import JobControl, Cancelled


MB = 1024 * 1024


class _RawUpload:
    """Sends a file as the raw request body in small pieces, so we can show progress and stop."""
    def __init__(self, filepath, on_read=None):
        self._f       = open(filepath, "rb")
        self.len      = os.path.getsize(filepath)
        self._sent    = 0
        self._on_read = on_read

    def __len__(self):
        return self.len

    def read(self, n=-1):
        piece = self._f.read(n if n and n > 0 else self.len)
        self._sent += len(piece)
        if self._on_read and piece:
            self._on_read(self._sent, self.len)      # may raise Cancelled -> stops the upload
        return piece

    def close(self):
        self._f.close()


class _MultipartUpload:
    """
    Sends a file as a normal form upload, but in small pieces, so we can
    show progress and stop in the middle (used for Facebook videos).
    """
    def __init__(self, fields, file_field, filepath, filename, on_read=None, small_files=None):
        boundary = uuid.uuid4().hex
        self.content_type = f"multipart/form-data; boundary={boundary}"
        head = b""
        for key, value in fields.items():
            head += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n").encode()
            head += str(value).encode("utf-8") + b"\r\n"
        # small extra files (e.g. a thumbnail image), sent before the big video
        for key, path in (small_files or {}).items():
            with open(path, "rb") as fh:
                data = fh.read()
            head += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"; "
                     f"filename=\"{os.path.basename(path)}\"\r\nContent-Type: image/jpeg\r\n\r\n").encode()
            head += data + b"\r\n"
        head += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
                 f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        self._parts   = [io.BytesIO(head), open(filepath, "rb"), io.BytesIO(tail)]
        self.len      = len(head) + os.path.getsize(filepath) + len(tail)
        self._sent    = 0
        self._on_read = on_read

    def __len__(self):
        return self.len

    def read(self, n=-1):
        if n is None or n < 0:
            n = self.len
        out = b""
        while self._parts and len(out) < n:
            piece = self._parts[0].read(n - len(out))
            if not piece:
                self._parts.pop(0).close()
                continue
            out += piece
        self._sent += len(out)
        if self._on_read:
            self._on_read(self._sent, self.len)      # may raise Cancelled -> stops the upload
        return out

    def close(self):
        for part in self._parts:
            part.close()
        self._parts = []

# ─────────────────────────────────────────
#  YOUTUBE
# ─────────────────────────────────────────
# ─────────────────────────────────────────
#  REAL VIDEO LENGTH LIMITS of each platform (checked BEFORE uploading, so a too-long
#  video fails in a second with a clear message instead of after a long upload)
# ─────────────────────────────────────────
YT_UNVERIFIED_MAX = 15 * 60          # YouTube: 15 min until the channel is phone-verified
YT_VERIFIED_MAX   = 12 * 60 * 60     #          12 hours once verified
FB_MAX_SECONDS    = 240 * 60         # Facebook Page video: 240 min (4 hours)
FB_MAX_BYTES      = 10 * 1024 * MB   #          10 GB
X_DEFAULT_MAX     = 20 * 60          # X: 20 min for normal accounts
X_PREMIUM_MAX     = 125 * 60         #    125 min for Premium / verified accounts
# TikTok: different per account — TikTok tells us the number (max_video_post_duration_sec)


def _length(secs):
    """123.4 -> '2 min 3 s'  (or '1 h 5 min')"""
    secs = int(secs)
    if secs >= 3600:
        return f"{secs // 3600} h {secs % 3600 // 60} min"
    return f"{secs // 60} min {secs % 60} s"


def _video_seconds(path):
    """Video length in seconds, or None if it can't be read (then the platform decides)."""
    try:
        import video_prep
        return video_prep.video_seconds(path)
    except Exception:
        return None


# ─────────────────────────────────────────
#  EXACT GO-LIVE TIME (scheduled posts)
#  The upload starts early; each platform is made ready, then goes live at exactly
#  the scheduled time:
#    YouTube   -> uploaded as private with publishAt (YouTube flips it public on time)
#    Facebook  -> uploaded with scheduled_publish_time (needs 10+ min notice)
#    Instagram -> container fully processed, then "publish" pressed at the exact time
#    X         -> video uploaded + processed, then the post is created at the exact time
#    TikTok    -> no scheduling in its API: started just early enough (time estimate)
# ─────────────────────────────────────────
PLATFORM_NAMES = {"yt": "YouTube", "fb": "Facebook", "ig": "Instagram", "tt": "TikTok", "x": "X"}


def _clock(ts):
    """Unix time -> '9:00 PM'"""
    return datetime.fromtimestamp(ts).strftime("%I:%M %p").lstrip("0")


def _hold_until(job, platform, ts, label="ready"):
    """Wait (Stop still works) until time ts, showing the go-live time on the progress bar."""
    if not ts or ts - time.time() <= 0:
        return
    print(f"[{PLATFORM_NAMES.get(platform, platform)}] ✅ {label.capitalize()} — holding until {_clock(ts)}")
    while True:
        left = ts - time.time()
        if left <= 0:
            return
        mins, secs = divmod(int(left), 60)
        job.set_progress(platform, 100 if label == "ready" else 0,
                         f"{label} · {_clock(ts)} (in {mins}:{secs:02d})")
        job.wait(min(left, 15))


def _start_in_time(job, platform, publish_at, filepath, media_type):
    """
    The platform can't hold the post for us (too close to the go-live time for its own
    scheduling): wait, then START just early enough that it goes live at about the right
    time — instead of posting minutes too early.
    """
    if not publish_at or publish_at - time.time() <= 30:
        return
    try:
        import estimates
        need = estimates.estimate(os.path.getsize(filepath), media_type, [platform],
                                  convert=False)["per_platform"].get(platform, 60) + 15
    except Exception:
        need = 60
    _hold_until(job, platform, publish_at - need, "waiting to start")


def upload_youtube(filepath, filename, caption, job=None, thumb=None, publish_at=None, title=None):
    job = job or JobControl()
    try:
        creds = Credentials(
            token=None,
            refresh_token=os.getenv("YOUTUBE_REFRESH_TOKEN"),
            client_id=os.getenv("YOUTUBE_CLIENT_ID"),
            client_secret=os.getenv("YOUTUBE_CLIENT_SECRET"),
            token_uri="https://oauth2.googleapis.com/token"
        )

        # Refresh the token
        creds.refresh(Request())

        youtube = build("youtube", "v3", credentials=creds)

        # Show which channel we are uploading to
        print(f"[YouTube] Connected — uploading {filename}")

        # Length check: over 15 min needs a phone-verified channel (else YouTube removes it
        # after upload: "removed because it was too long"); 12 hours is the absolute maximum
        secs = _video_seconds(filepath)
        if secs is not None and secs > YT_VERIFIED_MAX:
            return {"success": False, "error": f"YouTube allows 12 hours at most — this video is {_length(secs)}"}
        if secs is not None and secs > YT_UNVERIFIED_MAX:
            try:
                ch = youtube.channels().list(part="status", mine=True).execute()
                long_ok = (ch.get("items") or [{}])[0].get("status", {}).get("longUploadsStatus")
            except Exception as e:
                long_ok = None
                print(f"[YouTube] (couldn't check channel verification: {e})")
            print(f"[YouTube] Video is {_length(secs)} — channel long-upload status: {long_ok}")
            if long_ok and long_ok != "allowed":
                return {"success": False, "error":
                        f"This video is {_length(secs)}, but this YouTube channel can only take 15 min "
                        f"until it is verified — verify it at youtube.com/verify (signed in to that "
                        f"channel), then publish again"}

        # Title and description come from their own boxes in step 3.
        # (Older saved posts: first line = title, rest = description.)
        # Empty title -> the file name becomes the title; YouTube refuses an empty title.
        caption = (caption or "").strip()
        if title is not None:                     # new posts: the Title box is required
            description = caption
            title       = title.strip()
            if not title:
                return {"success": False, "error": "YouTube needs a title — write it in the Title box"}
        else:
            lines       = caption.split("\n") if caption else []
            title       = lines[0].strip() if lines else ""
            description = "\n".join(lines[1:]) if len(lines) > 1 else caption
        title       = title or os.path.splitext(filename)[0].replace("_", " ")
        title       = title.replace("<", "").replace(">", "")[:100]      # YouTube forbids < >
        description = description.replace("<", "").replace(">", "")
        if len(description.encode("utf-8")) > 5000:            # YouTube counts bytes (Urdu letter = 2 bytes)
            description = description.encode("utf-8")[:4997].decode("utf-8", "ignore") + "…"
            print("[YouTube] Description was over 5,000 bytes — shortened")

        print(f"[YouTube] Uploading: {filename}")

        # Scheduled post: upload now as private, YouTube makes it public at exactly publishAt
        yt_status, yt_scheduled = {"privacyStatus": "public"}, False
        if publish_at and publish_at - time.time() > 120:
            yt_status = {"privacyStatus": "private",
                         "publishAt": datetime.fromtimestamp(publish_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")}
            yt_scheduled = True
            print(f"[YouTube] Scheduled post — YouTube will make it public at exactly {_clock(publish_at)}")
        elif publish_at:
            # Under 2 min left: too close for YouTube's scheduling -> start so it lands on time
            _start_in_time(job, "yt", publish_at, filepath, "video")

        request = youtube.videos().insert(
            part="snippet,status",
            body={
                "snippet": {
                    "title":       title,
                    "description": description,
                    "tags":        ["Express News", "Pakistan", "Breaking News"],
                    "categoryId":  "25"
                },
                "status": yt_status
            },
            # Send in 8 MB pieces so we can show progress and stop in between
            media_body=MediaFileUpload(
                filepath, chunksize=8 * MB, resumable=True
            )
        )

        response, retries = None, 0
        job.set_progress("yt", 0, "0%")
        yt_size, yt_started, yt_shown = os.path.getsize(filepath), time.time(), 0
        print(f"[YouTube] Sending {yt_size / MB:.0f} MB in 8 MB pieces...")
        while response is None:
            job.check()
            try:
                status, response = request.next_chunk()
                retries = 0
                if status:
                    pct = int(status.progress() * 100)
                    job.set_progress("yt", pct, f"{pct}%")
                    if pct >= yt_shown + 20:               # progress + speed in this window
                        yt_shown = pct - pct % 20
                        took = max(1, time.time() - yt_started)
                        sent = status.resumable_progress / MB
                        print(f"[YouTube] {pct}% sent ({sent:.0f} of {yt_size / MB:.0f} MB, {sent / took:.2f} MB/s)")
            except HttpError as e:
                if e.resp.status not in (500, 502, 503, 504) or retries >= 5:
                    raise
                retries += 1
                print(f"[YouTube] Server error {e.resp.status} — retry {retries}/5")
                job.wait(3 * retries)
            except (ConnectionError, OSError) as e:
                if retries >= 5:
                    raise
                retries += 1
                print(f"[YouTube] Connection problem ({e}) — retry {retries}/5")
                job.wait(3 * retries)

        job.set_progress("yt", 100, "100%")
        took = max(1, time.time() - yt_started)
        print(f"[YouTube] File sent in {took:.0f} s ({yt_size / MB / took:.2f} MB/s)")
        video_id = response["id"]
        if yt_scheduled:
            print(f"[YouTube] ✅ Uploaded as PRIVATE — YouTube makes it public at exactly "
                  f"{_clock(publish_at)}: https://youtube.com/watch?v={video_id}")
        else:
            print(f"[YouTube] ✅ Uploaded! https://youtube.com/watch?v={video_id}")
        result = {
            "success": True,
            "video_id": video_id,
            "url": f"https://youtube.com/watch?v={video_id}"
        }
        if yt_scheduled:
            result["note"] = f"Uploaded early — YouTube makes it public at exactly {_clock(publish_at)}"

        # Custom thumbnail (1280x720 JPG under 2 MB). Needs a phone-verified channel.
        if thumb:
            try:
                job.set_progress("yt", 100, "thumbnail")
                youtube.thumbnails().set(
                    videoId=video_id,
                    media_body=MediaFileUpload(thumb, mimetype="image/jpeg"),
                ).execute()
                print("[YouTube] ✅ Thumbnail set")
            except Exception as e:
                print(f"[YouTube] ⚠️  Video is up, but the thumbnail failed: {e}")
                result["note"] = ("Video uploaded, but YouTube refused the thumbnail "
                                  "(the channel may need phone verification at youtube.com/verify)")
        return result

    except Exception as e:
        text = str(e)
        print(f"[YouTube] ❌ Error: {text}")
        # Turn YouTube's limit errors into plain messages
        if "uploadLimitExceeded" in text:
            text = ("YouTube daily upload limit reached for this channel. YouTube allows only a "
                    "limited number of uploads per 24 hours — try again tomorrow.")
        elif "quotaExceeded" in text:
            text = ("YouTube API daily quota used up (each upload uses a big share of it). "
                    "It resets every day at about 1 PM Pakistan time.")
        return {"success": False, "error": text}


# ─────────────────────────────────────────
#  YOUTUBE PHOTOS
# ─────────────────────────────────────────
# A photo goes to YouTube as a Community image post (posts.insert). YouTube's API only allows
# this for projects in its pilot (wider access planned for 2027) — until then YouTube refuses it.
YT_API        = "https://youtube.googleapis.com/youtube/v3"
YT_UPLOAD_API = "https://youtube.googleapis.com/upload/youtube/v3"


def _yt_token():
    creds = Credentials(token=None, refresh_token=os.getenv("YOUTUBE_REFRESH_TOKEN"),
                        client_id=os.getenv("YOUTUBE_CLIENT_ID"), client_secret=os.getenv("YOUTUBE_CLIENT_SECRET"),
                        token_uri="https://oauth2.googleapis.com/token")
    creds.refresh(Request())
    return creds.token


def _yt_ready_image(filepath, filename):
    """Community post images: JPEG/PNG/GIF/WebP, max 16 MB, shape between 2:5 and 5:2."""
    from PIL import Image, ImageOps
    img = ImageOps.exif_transpose(Image.open(filepath)).convert("RGB")
    w, h = img.size
    if w / h > 2.5 or h / w > 2.5:                       # too wide / too tall -> add black bars
        cw, ch = (w, int(w / 2.5) + 1) if w / h > 2.5 else (int(h / 2.5) + 1, h)
        canvas = Image.new("RGB", (cw, ch), (0, 0, 0))
        canvas.paste(img, ((cw - w) // 2, (ch - h) // 2))
        img = canvas
    if max(img.size) > 4096:
        img.thumbnail((4096, 4096), Image.LANCZOS)
    out = os.path.join(os.path.dirname(filepath), os.path.splitext(filename)[0] + "_yt.jpg")
    quality = 92
    img.save(out, "JPEG", quality=quality)
    while os.path.getsize(out) > 15 * MB and quality > 50:
        quality -= 10
        img.save(out, "JPEG", quality=quality)
    return out


def upload_youtube_community(filepath, filename, caption, job):
    """Image post on the channel's Community/Posts tab. Returns a result dict."""
    token   = _yt_token()
    auth    = {"Authorization": f"Bearer {token}"}
    channel = os.getenv("YOUTUBE_CHANNEL_ID", "").strip()
    if not channel:
        r = requests.get(f"{YT_API}/channels", params={"part": "id", "mine": "true"}, headers=auth, timeout=30)
        items = r.json().get("items") or []
        if not items:
            return {"success": False, "error": f"couldn't find the YouTube channel: {r.text[:200]}"}
        channel = items[0]["id"]

    image = _yt_ready_image(filepath, filename)
    job.set_progress("yt", 30, "posting")
    with open(image, "rb") as f:
        up = requests.post(f"{YT_UPLOAD_API}/posts/image", params={"channelId": channel, "uploadType": "media"},
                           headers={**auth, "Content-Type": "image/jpeg"}, data=f, timeout=120)
    if up.status_code >= 300 or "imageUploadToken" not in (up.json() if up.content else {}):
        return {"success": False, "error": f"YouTube refused the image (HTTP {up.status_code}): {up.text[:300]}"}
    upload_token = up.json()["imageUploadToken"]

    body = {"snippet": {"channelId": channel},
            "attachments": {"imageAttachments": [{"uploadToken": upload_token}]}}
    text = (caption or "").strip()
    if text:
        body["snippet"]["textDisplay"] = text[:10000]
    res = requests.post(f"{YT_API}/posts", params={"part": "snippet,attachments,id,status"},
                        headers={**auth, "Content-Type": "application/json"}, json=body, timeout=60)
    if res.status_code >= 300:
        return {"success": False, "error": f"YouTube refused the post (HTTP {res.status_code}): {res.text[:300]}"}
    post_id = res.json().get("id", "")
    print(f"[YouTube] ✅ Community image post published: https://www.youtube.com/post/{post_id}")
    return {"success": True, "post_id": post_id, "url": f"https://www.youtube.com/post/{post_id}",
            "note": "Posted as a Community image post", "community": True}


def upload_youtube_photo(filepath, filename, caption, job=None, publish_at=None):
    """Photo -> YouTube Community image post (posted at the go-live time for scheduled posts)."""
    job = job or JobControl()
    _hold_until(job, "yt", publish_at, "waiting")      # Community posts can't be scheduled -> post on time
    print("[YouTube] Photo — creating a Community image post...")
    try:
        result = upload_youtube_community(filepath, filename, caption, job)
    except Cancelled:
        raise
    except Exception as e:
        result = {"success": False, "error": str(e)}
    if not result.get("success"):
        reason = result.get("error", "")
        print(f"[YouTube] ❌ Community post refused: {reason[:300]}")
        # 403 = not allowed · 404 "Method not found" = Google hides pilot-only features from other apps
        if any(k in reason for k in ("HTTP 403", "HTTP 404", "PERMISSION_DENIED", "Method not found")) \
                or "forbidden" in reason.lower():
            result["error"] = ("YouTube doesn't allow Community image posts from this app yet — Google only "
                               "allows them for apps in its pilot (wider access planned for 2027). "
                               "Video uploads to YouTube work normally.")
    return result


# ─────────────────────────────────────────
#  FACEBOOK
# ─────────────────────────────────────────
# Facebook refuses ONE big request with "HTTP 413 (too large)" — bigger files go in pieces.
FB_SINGLE_MAX = 90 * MB


def _fb_chunked(page_id, token, filepath, caption, job, thumb=None, publish_at=None, title=None):
    """Facebook's piece-by-piece upload: start -> transfer (pieces) -> finish."""
    url  = f"https://graph-video.facebook.com/v18.0/{page_id}/videos"
    size = os.path.getsize(filepath)
    print(f"[Facebook] Sending in pieces ({size // MB} MB)...")
    start = requests.post(url, data={"access_token": token, "upload_phase": "start",
                                     "file_size": size}, timeout=60).json()
    if "upload_session_id" not in start:
        return {"success": False, "error": f"Facebook could not start the upload: {start}"}
    session, video_id = start["upload_session_id"], start.get("video_id")
    s, e = int(start["start_offset"]), int(start["end_offset"])

    with open(filepath, "rb") as f:
        while s < e:
            job.check()
            f.seek(s)
            piece, reply, err = f.read(e - s), None, ""
            for attempt in range(1, 6):                     # retry a piece if the connection drops
                try:
                    reply = requests.post(url, timeout=300,
                                          data={"access_token": token, "upload_phase": "transfer",
                                                "upload_session_id": session, "start_offset": s},
                                          files={"video_file_chunk": ("chunk", piece, "application/octet-stream")}).json()
                    if "start_offset" in reply:
                        break
                    err = str(reply)
                    if isinstance(reply.get("error"), dict) and not reply["error"].get("is_transient"):
                        return {"success": False, "error": f"Facebook refused a piece: {err}"}
                except (requests.exceptions.RequestException, ValueError) as ex:
                    err = str(ex)
                reply = None
                print(f"[Facebook] Piece at {s // MB} MB failed (try {attempt}/5): {err[:120]} — retrying...")
                job.wait(3 * attempt)
            if not reply:
                return {"success": False, "error": f"Facebook upload failed at {s // MB} MB: {err}"}
            s, e = int(reply["start_offset"]), int(reply["end_offset"])
            pct = min(99, s * 100 // size)
            job.set_progress("fb", pct, f"{pct}%")
            print(f"[Facebook] {pct}% sent ({s // MB} of {size // MB} MB)")

    job.set_progress("fb", 99, "publishing")
    data  = {"access_token": token, "upload_phase": "finish",
             "upload_session_id": session, "description": caption}
    if title:
        data["title"] = title
    fb_sched = _fb_schedule(publish_at)
    if fb_sched:
        data.update(fb_sched)
    elif publish_at:
        _hold_until(job, "fb", publish_at)      # too close for Facebook's 10-min rule -> finish on time
    files = None
    try:
        if thumb:
            files = {"thumb": ("thumb.jpg", open(thumb, "rb"), "image/jpeg")}
        done = requests.post(url, data=data, files=files, timeout=120).json()
    finally:
        if files:
            files["thumb"][1].close()
    if done.get("success"):
        print(f"[Facebook] ✅ Video {'scheduled' if fb_sched else 'posted'}! Video ID: {video_id}")
        return _fb_result(video_id, fb_sched, publish_at)
    return {"success": False, "error": f"Facebook could not finish the upload: {done}"}


def _fb_schedule(publish_at):
    """Facebook's own scheduling — only allowed 10+ minutes ahead (we keep 1 min spare)."""
    if publish_at and publish_at - time.time() >= 11 * 60:
        return {"published": "false", "scheduled_publish_time": str(int(publish_at))}
    return None


def _fb_result(post_id, fb_sched, publish_at):
    result = {"success": True, "post_id": post_id}
    if fb_sched:
        result["note"] = f"Uploaded early — Facebook publishes it at exactly {_clock(publish_at)}"
    return result


def upload_facebook(filepath, filename, caption, media_type, job=None, thumb=None, publish_at=None, title=None):
    job = job or JobControl()
    token   = os.getenv("META_ACCESS_TOKEN")
    page_id = os.getenv("META_FB_PAGE_ID")

    if not token or not page_id:
        print("[Facebook] ⚠️  Token not set on the API Tokens page — skipping")
        return {"success": False, "error": "Facebook: set the Meta access token and Page ID on the API Tokens page"}

    try:
        if media_type == "image":
            _hold_until(job, "fb", publish_at, "waiting")   # a photo uploads in seconds -> post on time
            print(f"[Facebook] Uploading image: {filename}")
            with open(filepath, "rb") as image_file:
                res = requests.post(
                    f"https://graph.facebook.com/v18.0/{page_id}/photos",
                    data={
                        "access_token": token,
                        "caption":      caption,
                        "published":    "true"
                    },
                    files={"source": image_file},
                    timeout=300,
                )
            result = res.json()
            if "id" in result:
                print(f"[Facebook] ✅ Posted! Post ID: {result['id']}")
                return {"success": True, "post_id": result["id"]}
            print(f"[Facebook] ❌ Error: {result}")
            return {"success": False, "error": str(result)}

        # Length/size check: Facebook Page videos can be 240 min (4 hours) and 10 GB
        secs = _video_seconds(filepath)
        if secs is not None and secs > FB_MAX_SECONDS:
            return {"success": False, "error": f"Facebook allows videos up to 4 hours — this one is {_length(secs)}"}
        if os.path.getsize(filepath) > FB_MAX_BYTES:
            return {"success": False, "error": "Facebook allows video files up to 10 GB"}

        # Big video -> pieces (one big request gets "HTTP 413 too large")
        if os.path.getsize(filepath) > FB_SINGLE_MAX:
            return _fb_chunked(page_id, token, filepath, caption, job, thumb, publish_at, title)

        # Scheduled post with 10+ min to spare -> Facebook publishes it at the exact time itself
        fb_sched = _fb_schedule(publish_at)
        if fb_sched:
            print(f"[Facebook] Scheduled post — Facebook will publish it at exactly {_clock(publish_at)}")
        elif publish_at:
            # Under 11 min left: Facebook's own scheduling needs 10+ min notice, so instead
            # of posting too early, wait and start so it goes live at about the right time
            print(f"[Facebook] Less than 10 min before {_clock(publish_at)} — Facebook can't schedule that "
                  f"close, so the upload will start just in time")
            _start_in_time(job, "fb", publish_at, filepath, "video")

        # Video -> send the whole file in one request (retry if the connection drops)
        size_mb = os.path.getsize(filepath) / MB
        print(f"[Facebook] Uploading video: {filename} ({size_mb:.0f} MB)")
        fb_started, fb_shown = time.time(), [0]

        def on_read(sent, total):
            job.check()                               # stop button pressed -> abort
            pct = min(99, sent * 100 // total)
            job.set_progress("fb", pct, f"{pct}%")
            if pct >= fb_shown[0] + 20:               # show progress in this window every 20 %
                fb_shown[0] = pct - pct % 20
                took = max(1, time.time() - fb_started)
                print(f"[Facebook] {pct}% sent ({sent / MB:.0f} of {total / MB:.0f} MB, "
                      f"{sent / MB / took:.2f} MB/s)")

        last_error = ""
        for attempt in range(1, 4):
            job.check()
            try:
                body = _MultipartUpload(
                    {"access_token": token, "description": caption, **({"title": title} if title else {}), **(fb_sched or {})},
                    "source", filepath, filename, on_read=on_read,
                    small_files={"thumb": thumb} if thumb else None,   # custom thumbnail
                )
                try:
                    res = requests.post(
                        f"https://graph-video.facebook.com/v18.0/{page_id}/videos",
                        data=body,
                        headers={"Content-Type": body.content_type},
                        timeout=1800,
                    )
                finally:
                    body.close()
                try:
                    result = res.json()
                except ValueError:
                    result = {"error": f"HTTP {res.status_code}: {res.text[:200]}"}
                if "id" in result:
                    print(f"[Facebook] ✅ Video {'scheduled' if fb_sched else 'posted'}! Video ID: {result['id']}")
                    return _fb_result(result["id"], fb_sched, publish_at)
                last_error = str(result)
                if res.status_code == 413:                # too large for one request -> pieces
                    print("[Facebook] File too large for one request — switching to pieces")
                    return _fb_chunked(page_id, token, filepath, caption, job, thumb, publish_at, title)
                # A real Facebook error (permissions etc.) -> don't retry
                if isinstance(result.get("error"), dict) and not result["error"].get("is_transient"):
                    break
            except requests.exceptions.ConnectionError as e:
                last_error = str(e)
            print(f"[Facebook] Upload failed (try {attempt}/3): {last_error[:120]}")
            if attempt < 3:
                job.wait(5)
        print(f"[Facebook] ❌ {last_error}")
        return {"success": False, "error": last_error}

    except requests.exceptions.Timeout:
        print("[Facebook] ❌ Timed out talking to Facebook")
        return {"success": False, "error": "Facebook upload timed out — check your internet connection"}
    except Exception as e:
        print(f"[Facebook] ❌ Exception: {e}")
        return {"success": False, "error": str(e)}

# ─────────────────────────────────────────
#  INSTAGRAM  (Option A — ngrok public URL)
# ─────────────────────────────────────────
IG_MAX_CAPTION = 2200          # Instagram rejects longer captions
# Instagram Reel limits: 3 s minimum, up to 300 MB.
# Length: the Instagram phone app allows 20 min; Meta's API docs still say 15 min.
# Set to 20 min as requested — change "Instagram max minutes" on the API Tokens page if Meta refuses.
IG_MIN_SECONDS     = 3
IG_MAX_SECONDS     = int(float(os.getenv("IG_MAX_MINUTES", "20")) * 60)
IG_API_DOC_SECONDS = 15 * 60      # what Meta's API documentation officially lists
IG_MAX_BYTES   = 300 * MB


def _ig_ready_image(filepath, filename):
    """
    Instagram's API accepts ONLY JPEG photos, 8 MB max, with a shape between
    4:5 (portrait) and 1.91:1 (wide). PNG/WEBP images or tall 9:16 graphics fail.
    This makes a fitted JPEG copy (blurred sides instead of cropping) when needed.
    Returns (path, filename, is_temp_copy).
    """
    from PIL import Image
    import thumbnails
    with Image.open(filepath) as probe:
        fmt, (w, h) = probe.format, probe.size
    ratio = w / h
    if fmt == "JPEG" and 0.8 <= ratio <= 1.91 and w <= 1440 and os.path.getsize(filepath) <= 8 * MB:
        return filepath, filename, False                 # already fine
    img = thumbnails._open(filepath)                     # handles phone rotation, makes RGB
    if ratio < 0.8:                                      # too tall (e.g. 9:16) -> 4:5 frame
        img, how = thumbnails._fit_blur(img, 1080, 1350), "fitted into 4:5"
    elif ratio > 1.91:                                   # too wide -> 1.91:1 frame
        img, how = thumbnails._fit_blur(img, 1440, 754), "fitted into 1.91:1"
    else:
        if img.width > 1440:
            img = img.resize((1440, round(img.height * 1440 / img.width)), Image.LANCZOS)
        how = "converted to JPEG"
    out_name = os.path.splitext(filename)[0] + "_ig.jpg"
    out_path = os.path.join(os.path.dirname(filepath), out_name)
    thumbnails._save_jpeg(img, out_path, 8 * MB)
    print(f"[Instagram] Image {how} ({w}x{h} {fmt} -> {img.width}x{img.height} JPEG)")
    return out_path, out_name, True


def _ig_get(url, **params):
    """GET from Instagram, tolerating a short network hiccup (returns {} on failure)."""
    try:
        return requests.get(url, params=params, timeout=60).json()
    except (requests.exceptions.RequestException, ValueError) as e:
        print(f"[Instagram] (status check hiccup: {e})")
        return {}


_NGROK_CHECK = {}          # url -> (time checked, ok) — so we test at most once a minute


def _ngrok_ok(test_url):
    """Open one of our own files through the ngrok address, the same way Instagram will.
    True = ngrok is running and points at this app. False = Instagram won't be able to download."""
    hit = _NGROK_CHECK.get(test_url)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    ok, why = False, ""
    try:
        r = requests.get(test_url, stream=True, timeout=15,
                         headers={"ngrok-skip-browser-warning": "1", "User-Agent": "ExpressPublisher-check"})
        kind = r.headers.get("Content-Type", "")
        ok = r.status_code == 200 and (kind.startswith("image/") or kind.startswith("video/")
                                       or kind == "application/octet-stream")
        why = f"HTTP {r.status_code}, {kind or 'no type'}" + (f", {r.headers.get('ngrok-error-code')}"
                                                             if r.headers.get("ngrok-error-code") else "")
        r.close()
    except requests.exceptions.RequestException as e:
        why = str(e)[:120]
    if not ok:
        print(f"[ngrok] ⚠️  check FAILED for {test_url} ({why})")
        print("[ngrok]     Is ngrok running with this address and port 5000?  "
              "ngrok http --url=YOUR-ADDRESS.ngrok-free.dev 5000")
    _NGROK_CHECK[test_url] = (time.time(), ok)
    return ok


def upload_instagram(filepath, filename, caption, media_type, job=None, cover_path=None, publish_at=None):
    job = job or JobControl()

    token      = os.getenv("META_ACCESS_TOKEN")
    ig_id      = os.getenv("META_IG_ACCOUNT_ID")
    public_url = os.getenv("PUBLIC_MEDIA_URL", "").rstrip("/")

    if not token or not ig_id:
        print("[Instagram] ⚠️  Meta access token or Instagram account ID not set on the API Tokens page")
        return {"success": False, "error": "Instagram: set the Meta access token and Instagram account ID on the API Tokens page"}

    # Instagram always DOWNLOADS the photo/video itself through ngrok (no direct upload any more)
    if not public_url:
        print("[Instagram] ⚠️  PUBLIC_MEDIA_URL not set — run: ngrok http --url=YOUR-ADDRESS.ngrok-free.dev 5000")
        return {"success": False, "error": "Instagram needs ngrok — set the ngrok address in API Tokens "
                                           "(PUBLIC_MEDIA_URL) and start ngrok on port 5000"}

    if caption and len(caption) > IG_MAX_CAPTION:
        print(f"[Instagram] Caption is {len(caption)} characters — shortened to {IG_MAX_CAPTION}")
        caption = caption[:IG_MAX_CAPTION - 1].rstrip() + "…"

    # Photos must be JPEG with an allowed shape — make a fitted copy if needed
    temp_image = None
    if media_type == "image":
        try:
            new_path, new_name, is_temp = _ig_ready_image(filepath, filename)
            if is_temp:
                filepath, filename, temp_image = new_path, new_name, new_path
        except Exception as e:
            print(f"[Instagram] ⚠️  Could not prepare the image ({e}) — sending it as it is")

    # Flask serves files at /uploads/<filename> — add it if the user forgot
    if public_url and not public_url.endswith("/uploads"):
        public_url = public_url + "/uploads"
    media_url = f"{public_url}/{filename}" if public_url else ""

    # Check ngrok BEFORE asking Instagram to download anything through it
    ngrok_ok = True
    if public_url and (media_type == "image" or cover_path or media_type == "video"):
        probe = media_url if media_type == "image" else (
            f"{public_url}/{cover_path}" if cover_path else f"{public_url}/{requests.utils.quote(filename)}")
        ngrok_ok = _ngrok_ok(probe)
        if not ngrok_ok:
            return {"success": False, "error": "Instagram needs ngrok, but the ngrok address isn't reachable. "
                    "Start ngrok on port 5000:  ngrok http --url=YOUR-ADDRESS.ngrok-free.dev 5000"}

    ig_video = {"name": filename}            # file Instagram gets (an Instagram-safe copy if needed)
    ig_long  = [False]                       # True when the video is over Meta's documented 15 min

    def create_and_wait(use_cover, method="url"):
        """Make one media container and wait for Instagram to process it.
        Instagram downloads the file itself through ngrok.
        Returns (creation_id, None, _) when ready, or (None, reason, retryable) when it failed."""
        if media_type == "image":
            print(f"[Instagram] Creating image container...")
            data = {"image_url": media_url, "caption": caption, "access_token": token}
        else:
            # Instagram DOWNLOADS the video itself through ngrok
            video_link = f"{public_url}/{requests.utils.quote(ig_video['name'])}"
            print(f"[Instagram] Creating Reel container (Instagram downloads via ngrok){' with cover' if use_cover else ''}...")
            print(f"[Instagram] Video: {video_link}")
            data = {"media_type": "REELS", "video_url": video_link, "caption": caption, "access_token": token}
            if use_cover:
                data["cover_url"] = f"{public_url}/{cover_path}"
                print(f"[Instagram] Cover: {data['cover_url']}")
        # Meta sometimes answers "unexpected error, retry later" (is_transient) -> wait, retry
        created = {}
        for c_try in range(1, 4):
            try:
                created = requests.post(f"https://graph.facebook.com/v18.0/{ig_id}/media",
                                        data=data, timeout=120).json()
            except (requests.exceptions.RequestException, ValueError) as e:
                created = {"error": {"message": f"could not reach Instagram: {e}", "is_transient": True}}
            if "id" in created:
                break
            err = created.get("error") if isinstance(created.get("error"), dict) else {}
            temporary = err.get("is_transient") or err.get("code") in (1, 2, 4, 17, 341)
            print(f"[Instagram] ❌ Container creation failed: {created}")
            if use_cover and err.get("error_subcode") == 2207052 and "/thumbs/" in str(err):
                return None, "the custom cover could not be downloaded through ngrok", "cover"
            if not temporary:
                return None, f"container creation failed: {created}", False
            if c_try < 3:
                print(f"[Instagram] Meta says it's temporary — trying again in {15 * c_try} s ({c_try}/3)...")
                job.set_progress("ig", None, f"Meta busy — retry {c_try}/3")
                job.wait(15 * c_try)
        if "id" not in created:
            # still temporary after 3 tries -> let the next attempt have a go
            return None, f"container creation failed: {created}", True
        creation_id = created["id"]
        print(f"[Instagram] Container created: {creation_id}")

        # How long to wait for Instagram — sized for a full-length Reel (15 min, 300 MB):
        #   photo: 1 min
        #   video (Instagram downloads it through ngrok): 10 min + 10 s per MB (slow office
        #   upload ≈ 0.1 MB/s), at most 60 min  ->  e.g. 29 MB ≈ 15 min, 300 MB = 60 min
        if media_type == "image":
            max_wait = 60
        else:
            max_wait = min(60 * 60, 10 * 60 + int(os.path.getsize(filepath) / MB * 10))
        job.set_progress("ig", None, "processing")
        started, attempt = time.time(), 0
        while time.time() - started < max_wait:
            attempt += 1
            # check every 3 s for the first 2 minutes, then every 10 s (wakes at once on Stop)
            job.wait(3 if time.time() - started < 120 else 10)
            status_json = _ig_get(f"https://graph.facebook.com/v18.0/{creation_id}",
                                  fields="status_code,status", access_token=token)
            status = status_json.get("status_code", "")
            waited = int(time.time() - started)
            print(f"[Instagram] Status: {status} (check {attempt}, {waited // 60}:{waited % 60:02d} "
                  f"of max {max_wait // 60} min)")
            if status == "IN_PROGRESS":
                job.set_progress("ig", None, f"processing {waited // 60}:{waited % 60:02d}")
            if status == "FINISHED":
                return creation_id, None, True
            if status == "ERROR":
                reason = status_json.get("status") or str(status_json)
                print(f"[Instagram] ❌ Processing failed — Instagram says: {reason}")
                return None, reason, True
        return None, f"Instagram was still processing after {max_wait // 60} min", True

    try:
        # Instagram can't process some files (screen recordings: variable frame rate,
        # index at the end...). Make an Instagram-safe copy if needed — Instagram only.
        if media_type == "video":
            import video_prep
            secs = video_prep.video_seconds(filepath)
            ig_long[0] = bool(secs and secs > IG_API_DOC_SECONDS)
            if secs is not None and secs > IG_MAX_SECONDS:
                m, s = divmod(int(secs), 60)
                print(f"[Instagram] ❌ Video is {m} min {s} s — the limit is {IG_MAX_SECONDS // 60} min")
                return {"success": False, "error": f"Instagram Reels can be at most {IG_MAX_SECONDS // 60} minutes — "
                                                   f"this video is {m} min {s} s. Trim it, or untick Instagram."}
            if secs is not None and secs < IG_MIN_SECONDS:
                return {"success": False, "error": "Instagram Reels must be at least 3 seconds long"}
            filepath, ig_video["name"] = video_prep.instagram_ready(filepath, filename, job)
            if os.path.getsize(filepath) > IG_MAX_BYTES:
                size_mb = os.path.getsize(filepath) // MB
                print(f"[Instagram] ❌ File is {size_mb} MB — Instagram allows 300 MB")
                return {"success": False, "error": f"Instagram accepts videos up to 300 MB — this file is "
                                                   f"{size_mb} MB. Please use a shorter or smaller video."}

        # ── STEPS 1+2: create the container and wait until it's processed ──
        # Instagram's processing sometimes fails for no clear reason (e.g. error 2207076/2207077),
        # and Meta advises simply making a NEW container. So: try again automatically,
        # and if a custom cover was used, the last try goes without it.
        has_cover = media_type == "video" and bool(cover_path)
        if media_type == "video":
            # Instagram downloads through ngrok; a 2nd try with a new container (without the cover)
            tries = [("url", has_cover), ("url", False)]
        else:
            tries = [("image", False), ("image", False)]
        creation_id, reason, cover_dropped = None, "", False
        n = 0
        while n < len(tries):
            method, use_cover = tries[n]
            n += 1
            job.check()
            if n > 1:
                print(f"[Instagram] Trying again with a new container ({n}/{len(tries)})"
                      f"{' — without the custom cover this time' if (has_cover and not use_cover) else ''}...")
                job.set_progress("ig", None, f"retry {n}/{len(tries)}")
                job.wait(5)
            creation_id, reason, retryable = create_and_wait(use_cover, method)
            if retryable == "cover":
                # Instagram couldn't fetch the cover -> same way again, without any cover from now on
                print("[Instagram] ⚠️  Instagram couldn't download the custom cover — retrying without it")
                tries = tries[:n] + [(method, False)] + [(m, False) for m, _ in tries[n:]]
                continue
            if creation_id:
                cover_dropped = has_cover and not use_cover
                break
            if not retryable:
                break
        if not creation_id:
            hint = (" — note: this video is over 15 min, and Meta's API officially allows 15 min "
                    "(20 min is only in the Instagram phone app)") if ig_long[0] else ""
            return {"success": False, "error": f"Instagram processing failed: {reason}{hint}"}

        # ── STEP 3: Publish the container ───────────────────
        # Scheduled post: everything is ready — press "publish" at exactly the go-live time
        # (Instagram keeps a ready container for 24 hours)
        _hold_until(job, "ig", publish_at)
        job.check()
        job.set_progress("ig", None, "publishing")
        print(f"[Instagram] Publishing post...")
        pub_data = {}
        for attempt in range(1, 4):
            try:
                pub_data = requests.post(
                    f"https://graph.facebook.com/v18.0/{ig_id}/media_publish",
                    data={"creation_id": creation_id, "access_token": token},
                    timeout=120,
                ).json()
            except (requests.exceptions.RequestException, ValueError) as e:
                pub_data = {"error": {"message": f"could not reach Instagram: {e}", "is_transient": True}}
            if "id" in pub_data:
                break
            err = pub_data.get("error", {}) if isinstance(pub_data.get("error"), dict) else {}
            # 9007 / 2207027 = "media not ready yet" -> wait and try again
            not_ready = err.get("code") == 9007 or err.get("error_subcode") == 2207027 or err.get("is_transient")
            if not not_ready or attempt == 3:
                break
            print(f"[Instagram] Not ready to publish yet — trying again ({attempt}/3)...")
            job.wait(10)
        if "id" in pub_data:
            print(f"[Instagram] ✅ Published! Post ID: {pub_data['id']}")
            result = {"success": True, "post_id": pub_data["id"]}
            link = _ig_get(f"https://graph.facebook.com/v18.0/{pub_data['id']}",
                           fields="permalink", access_token=token).get("permalink")
            if link:
                result["url"] = link
            if cover_dropped:
                result["note"] = "Posted, but Instagram rejected the custom cover, so it uses its own"
            return result
        else:
            print(f"[Instagram] ❌ Publish failed: {pub_data}")
            return {"success": False, "error": str(pub_data)}

    except Exception as e:
        print(f"[Instagram] ❌ Exception: {e}")
        return {"success": False, "error": str(e)}
    finally:
        if temp_image:
            try:
                os.remove(temp_image)
            except OSError:
                pass


# ─────────────────────────────────────────
#  TIKTOK
# ─────────────────────────────────────────
def upload_tiktok(filepath, filename, caption, job=None, cover_ms=None, publish_at=None):
    """
    Two modes (chosen automatically from the permissions you approved):
      DIRECT POST (video.publish) -> posted straight to your profile with the caption.
                                     Until TikTok audits the app it is PRIVATE (only you see it).
      DRAFT       (video.upload)  -> sent to the TikTok app inbox; you tap Post on the phone.
    """
    import tiktok_auth

    job = job or JobControl()
    token = tiktok_auth.get_valid_token()
    if not token:
        print("[TikTok] ⚠️  Not connected — click 'Connect TikTok' on the API Tokens page")
        return {"success": False, "error": "TikTok not connected — click 'Connect TikTok' on the API Tokens page"}

    tt_user = ""          # TikTok account name (for the History link) — filled in direct mode
    # TikTok refuses some files (e.g. 6 fps timer videos: "frame_rate_check_failed").
    # Make a TikTok-safe copy if needed — TikTok only, even with Convert off.
    try:
        import video_prep
        filepath, filename = video_prep.tiktok_ready(filepath, filename, job)
    except Cancelled:
        raise
    except Exception as e:
        print(f"[TikTok] ⚠️  Couldn't check/convert the file ({e}) — sending the original")

    # Scheduled post: TikTok's API can't schedule, so start just early enough that
    # the upload + TikTok's processing ends at about the go-live time
    if publish_at and publish_at - time.time() > 60:
        try:
            import estimates
            tt_need = estimates.estimate(os.path.getsize(filepath), "video", ["tt"],
                                         convert=False)["per_platform"].get("tt", 60) + 30
        except Exception:
            tt_need = 120
        _hold_until(job, "tt", publish_at - tt_need, "waiting to start")
        token = tiktok_auth.get_valid_token() or token     # the wait may have been long

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type":  "application/json; charset=UTF-8",
    }
    direct = tiktok_auth.can_direct_post()
    print(f"[TikTok] Mode: {'DIRECT POST' if direct else 'DRAFT (inbox)'}")

    # ── File size + chunk plan (TikTok rule: chunks of 5-64 MB) ──
    # 10 MB pieces (so progress and Stop work); small files go in one piece
    video_size = os.path.getsize(filepath)
    if video_size <= 10 * MB:
        chunk_size, total_chunks = video_size, 1
    else:
        chunk_size   = 10 * MB
        total_chunks = video_size // chunk_size      # last chunk takes the remainder

    source_info = {
        "source":            "FILE_UPLOAD",
        "video_size":        video_size,
        "chunk_size":        chunk_size,
        "total_chunk_count": total_chunks,
    }

    ext = os.path.splitext(filename)[1].lower()
    content_type = {".mov": "video/quicktime", ".webm": "video/webm"}.get(ext, "video/mp4")

    try:
        # ── STEP 1: Tell TikTok a video is coming ──
        if direct:
            # TikTok requires checking the creator's allowed privacy options first
            info_res  = requests.post(
                "https://open.tiktokapis.com/v2/post/publish/creator_info/query/",
                headers=headers,
            )
            info      = info_res.json().get("data", {})
            tt_user   = info.get("creator_username") or ""
            options   = info.get("privacy_level_options", [])
            print(f"[TikTok] Allowed privacy options: {options}")

            # TikTok gives each account its own length limit (e.g. 3, 5 or 10 min) — and its
            # rules say apps MUST check it before posting
            tt_max = info.get("max_video_post_duration_sec")
            secs   = _video_seconds(filepath)
            if tt_max and secs is not None:
                print(f"[TikTok] Video {_length(secs)} — this account allows up to {_length(tt_max)}")
                if secs > tt_max:
                    return {"success": False, "error": f"This TikTok account can post videos up to "
                                                       f"{_length(tt_max)} — this video is {_length(secs)}. "
                                                       f"Trim it, or untick TikTok."}

            # SELF_ONLY until the app is audited; set TIKTOK_PRIVACY=PUBLIC_TO_EVERYONE after approval
            privacy = os.getenv("TIKTOK_PRIVACY", "SELF_ONLY").strip()
            if options and privacy not in options:
                privacy = "SELF_ONLY" if "SELF_ONLY" in options else options[0]
            print(f"[TikTok] Posting with privacy: {privacy}")

            init_url  = "https://open.tiktokapis.com/v2/post/publish/video/init/"
            init_body = {
                "post_info": {
                    "title":           caption[:2200],
                    "privacy_level":   privacy,
                    "disable_comment": False,
                    "disable_duet":    False,
                    "disable_stitch":  False,
                },
                "source_info": source_info,
            }
            if cover_ms is not None:
                # TikTok can't take an image — it uses this moment of the video as the cover
                init_body["post_info"]["video_cover_timestamp_ms"] = int(cover_ms)
                print(f"[TikTok] Cover frame at {cover_ms / 1000:.1f} s")
        else:
            init_url  = "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/"
            init_body = {"source_info": source_info}

        print(f"[TikTok] Initializing upload: {filename} ({video_size} bytes, {total_chunks} chunk(s))")
        init_json  = requests.post(init_url, headers=headers, json=init_body).json()
        data       = init_json.get("data", {})
        upload_url = data.get("upload_url")
        publish_id = data.get("publish_id")

        if not upload_url:
            print(f"[TikTok] ❌ Could not initialize: {init_json}")
            err = init_json.get("error", {})
            msg = err.get("message", str(init_json))
            if err.get("code") == "unaudited_client_can_only_post_to_private_accounts":
                msg = "Set your TikTok account to PRIVATE (TikTok app -> Settings -> Privacy) until the app is audited"
            return {"success": False, "error": f"TikTok init failed: {msg}"}

        # ── STEP 2: Send the file (in chunks if large) ──
        job.set_progress("tt", 0, "0%")
        with open(filepath, "rb") as f:
            for i in range(total_chunks):
                job.check()
                first_byte = i * chunk_size
                is_last    = (i == total_chunks - 1)
                last_byte  = video_size - 1 if is_last else first_byte + chunk_size - 1
                piece      = f.read(last_byte - first_byte + 1)
                # Try each chunk up to 5 times — the connection can drop on big files
                sent, last_error = False, ""
                for attempt in range(1, 6):
                    try:
                        put_res = requests.put(
                            upload_url,
                            data=piece,
                            headers={
                                "Content-Type":   content_type,
                                "Content-Length": str(len(piece)),
                                "Content-Range":  f"bytes {first_byte}-{last_byte}/{video_size}",
                            },
                            timeout=300,
                        )
                        print(f"[TikTok] Chunk {i + 1}/{total_chunks}: HTTP {put_res.status_code}")
                        if put_res.status_code in (200, 201, 206):
                            sent = True
                            break
                        last_error = f"HTTP {put_res.status_code} {put_res.text[:200]}"
                        if put_res.status_code < 500:
                            break      # a real error, retrying won't help
                    except requests.exceptions.RequestException as e:
                        last_error = str(e)
                    print(f"[TikTok] Chunk {i + 1} failed (try {attempt}/5): {last_error[:120]} — retrying...")
                    job.wait(3 * attempt)
                if not sent:
                    return {"success": False, "error": f"TikTok upload failed on chunk {i + 1}: {last_error}"}
                pct = (i + 1) * 100 // total_chunks
                job.set_progress("tt", pct, f"{pct}%")

        # ── STEP 3: Ask TikTok if it accepted the video ──
        print("[TikTok] File sent. Checking processing status...")
        job.set_progress("tt", 100, "processing")
        # Long videos take TikTok longer to process: wait 5 min + 1 min per minute of video
        # (max 30 min). Check every 3 s for the first 2 min, then every 10 s.
        secs     = _video_seconds(filepath) or 0
        max_wait = int(min(30 * 60, 5 * 60 + secs))
        status, fail_reason, started, attempt = "UNKNOWN", "", time.time(), -1
        while time.time() - started < max_wait:
            attempt += 1
            job.wait(3 if time.time() - started < 120 else 10)
            st_data = requests.post(
                "https://open.tiktokapis.com/v2/post/publish/status/fetch/",
                headers=headers,
                json={"publish_id": publish_id},
            ).json().get("data", {})
            status      = st_data.get("status", "UNKNOWN")
            fail_reason = st_data.get("fail_reason", "")
            waited = int(time.time() - started)
            print(f"[TikTok] Status: {status} (check {attempt + 1}, {waited // 60}:{waited % 60:02d} of max {max_wait // 60} min)")
            if status in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE", "FAILED"):
                break

        if status == "FAILED":
            print(f"[TikTok] ❌ TikTok rejected the video: {fail_reason}")
            return {"success": False, "error": f"TikTok rejected the video: {fail_reason}"}

        if status == "PUBLISH_COMPLETE":
            print("[TikTok] ✅ Posted to your TikTok profile")
            result = {"success": True, "publish_id": publish_id,
                      "note": "Posted to your TikTok profile (private until the app is audited)"}
            # Link: the video itself when TikTok gives its ID, otherwise the profile
            ids = st_data.get("publicaly_available_post_id") or []
            if tt_user and ids:
                result["url"] = f"https://www.tiktok.com/@{tt_user}/video/{ids[0]}"
            elif tt_user:
                result["url"] = f"https://www.tiktok.com/@{tt_user}"
            return result

        if status == "SEND_TO_USER_INBOX":
            print("[TikTok] ✅ In your TikTok inbox — open the TikTok app, tap the notification and Post")
            return {"success": True, "publish_id": publish_id,
                    "note": "Draft is in your TikTok inbox — open the TikTok app and tap Post"}

        print(f"[TikTok] ⏳ Still processing ({status}) — check TikTok in a few minutes")
        return {"success": True, "publish_id": publish_id,
                "note": f"Uploaded, TikTok still processing ({status})"}

    except Exception as e:
        print(f"[TikTok] ❌ Exception: {e}")
        return {"success": False, "error": str(e)}


# ─────────────────────────────────────────
#  TIKTOK PHOTO POSTS
# ─────────────────────────────────────────
# TikTok downloads photos itself (PULL_FROM_URL) — only from a web address you have proved you
# own. One-time setup: TikTok developer portal -> your app -> URL properties -> URL prefix
#   https://YOUR-NGROK-ADDRESS.ngrok-free.dev/uploads/
# Download TikTok's signature .txt file, put it in the "uploads" folder, then click Verify.
TT_PHOTO_INIT = "https://open.tiktokapis.com/v2/post/publish/content/init/"


def _tt_ready_image(filepath, filename):
    """TikTok photos: JPEG or WebP, at most 1080p, under 20 MB -> always make a fitted JPEG copy."""
    from PIL import Image, ImageOps
    img = ImageOps.exif_transpose(Image.open(filepath))
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, (0, 0, 0))
        bg.paste(img, mask=img.split()[-1])
        img = bg
    else:
        img = img.convert("RGB")
    w, h = img.size
    scale = min(1.0, 1080 / min(w, h), 1920 / max(w, h))      # short side <= 1080, long side <= 1920
    if scale < 1.0:
        img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
    base = os.path.splitext(filename)[0]
    out_name = f"{base}_tt.jpg"
    out_path = os.path.join(os.path.dirname(filepath), out_name)
    quality = 92
    img.save(out_path, "JPEG", quality=quality)
    while os.path.getsize(out_path) > 19 * MB and quality > 50:
        quality -= 10
        img.save(out_path, "JPEG", quality=quality)
    print(f"[TikTok] Photo prepared: {w}x{h} -> {img.size[0]}x{img.size[1]} JPEG")
    return out_path, out_name


def upload_tiktok_photo(filepath, filename, caption, job=None, publish_at=None, title=None):
    """Post ONE photo to TikTok (Photo Mode). Same modes as videos:
    DIRECT POST (private until the app is audited) or DRAFT (TikTok inbox)."""
    import tiktok_auth
    job = job or JobControl()

    token = tiktok_auth.get_valid_token()
    if not token:
        return {"success": False, "error": "TikTok not connected — click 'Connect TikTok' on the API Tokens page"}

    public_url = os.getenv("PUBLIC_MEDIA_URL", "").rstrip("/")
    if not public_url:
        return {"success": False, "error": "TikTok photos need ngrok — set the ngrok address in API Tokens "
                                           "(PUBLIC_MEDIA_URL) and start ngrok on port 5000"}
    if not public_url.endswith("/uploads"):
        public_url += "/uploads"

    try:
        filepath, filename = _tt_ready_image(filepath, filename)
    except Exception as e:
        return {"success": False, "error": f"TikTok: could not read this photo ({e})"}
    photo_url = f"{public_url}/{requests.utils.quote(filename)}"
    if not _ngrok_ok(photo_url):
        return {"success": False, "error": "TikTok downloads the photo through ngrok, but the ngrok address isn't "
                "reachable. Start ngrok on port 5000:  ngrok http --url=YOUR-ADDRESS.ngrok-free.dev 5000"}

    # A photo posts in seconds -> scheduled post: wait and post at the go-live time
    _hold_until(job, "tt", publish_at, "waiting")
    token   = tiktok_auth.get_valid_token() or token
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"}
    direct  = tiktok_auth.can_direct_post()
    print(f"[TikTok] Photo — mode: {'DIRECT POST' if direct else 'DRAFT (inbox)'}")

    # TikTok photo: one caption -> sent as the description (max 4000)
    caption = (caption or "").strip()
    post_info = {"description": caption[:4000]}
    if title and title.strip():
        post_info["title"] = title.strip()[:90]
    tt_user = ""
    try:
        if direct:
            info = requests.post("https://open.tiktokapis.com/v2/post/publish/creator_info/query/",
                                 headers=headers, timeout=30).json().get("data", {})
            tt_user = info.get("creator_username") or ""
            options = info.get("privacy_level_options", [])
            privacy = os.getenv("TIKTOK_PRIVACY", "SELF_ONLY").strip()
            if options and privacy not in options:
                privacy = "SELF_ONLY" if "SELF_ONLY" in options else options[0]
            print(f"[TikTok] Posting photo with privacy: {privacy}")
            post_info.update({"privacy_level": privacy, "disable_comment": False,
                              "auto_add_music": True,           # TikTok adds a fitting sound
                              "brand_content_toggle": False, "brand_organic_toggle": False})

        job.set_progress("tt", 50, "posting")
        body = {
            "post_info":   post_info,
            "source_info": {"source": "PULL_FROM_URL", "photo_cover_index": 0, "photo_images": [photo_url]},
            "post_mode":   "DIRECT_POST" if direct else "MEDIA_UPLOAD",
            "media_type":  "PHOTO",
        }
        print(f"[TikTok] Photo: {photo_url}")
        res  = requests.post(TT_PHOTO_INIT, headers=headers, json=body, timeout=60).json()
        err  = res.get("error") or {}
        code = err.get("code", "ok")
        if code != "ok":
            print(f"[TikTok] ❌ Photo post refused: {res}")
            if code == "url_ownership_unverified":
                return {"success": False, "error":
                        "TikTok photo: the ngrok address isn't verified with TikTok yet. In the TikTok developer "
                        f"portal -> your app -> URL properties, add the URL prefix  {public_url}/  , download the "
                        "signature .txt file, put it in the 'uploads' folder, then click Verify."}
            if code == "scope_not_authorized":
                return {"success": False, "error": "TikTok photo: permission missing — click 'Connect TikTok' "
                                                   "on the API Tokens page again"}
            return {"success": False, "error": f"TikTok refused the photo: {code} — {err.get('message', '')}"}
        publish_id = res.get("data", {}).get("publish_id")
        print(f"[TikTok] Photo sent — publish ID {publish_id}")

        # TikTok downloads the photo and publishes it — check until done (max 3 min)
        status, st_data, started = "", {}, time.time()
        while time.time() - started < 180:
            job.wait(4)
            st_data = requests.post("https://open.tiktokapis.com/v2/post/publish/status/fetch/",
                                    headers=headers, json={"publish_id": publish_id}, timeout=30).json().get("data", {})
            status = st_data.get("status", "UNKNOWN")
            print(f"[TikTok] Photo status: {status}")
            job.set_progress("tt", 80, status.lower().replace("_", " "))
            if status in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE", "FAILED"):
                break

        if status == "FAILED":
            reason = st_data.get("fail_reason", "")
            print(f"[TikTok] ❌ TikTok rejected the photo: {reason}")
            return {"success": False, "error": f"TikTok rejected the photo: {reason}"}
        if status == "PUBLISH_COMPLETE":
            print("[TikTok] ✅ Photo posted to your TikTok profile")
            result = {"success": True, "publish_id": publish_id,
                      "note": "Photo posted to your TikTok profile (private until the app is audited)"}
            ids = st_data.get("publicaly_available_post_id") or []
            if tt_user and ids:
                result["url"] = f"https://www.tiktok.com/@{tt_user}/photo/{ids[0]}"
            elif tt_user:
                result["url"] = f"https://www.tiktok.com/@{tt_user}"
            return result
        if status == "SEND_TO_USER_INBOX":
            print("[TikTok] ✅ Photo is in your TikTok inbox — open the TikTok app and tap Post")
            return {"success": True, "publish_id": publish_id,
                    "note": "Photo draft is in your TikTok inbox — open the TikTok app and tap Post"}
        return {"success": True, "publish_id": publish_id,
                "note": f"Photo sent, TikTok still processing ({status})"}
    except Cancelled:
        raise
    except Exception as e:
        print(f"[TikTok] ❌ Photo exception: {e}")
        return {"success": False, "error": str(e)}


# ─────────────────────────────────────────
#  X (TWITTER)
# ─────────────────────────────────────────
X_API = "https://api.x.com/2"


def _x_weighted_len(text):
    """X counts most characters (Latin, Urdu, Arabic...) as 1, and emoji / CJK as 2."""
    n = 0
    for ch in text:
        c = ord(ch)
        light = c <= 4351 or 8192 <= c <= 8205 or 8208 <= c <= 8223 or 8242 <= c <= 8247
        n += 1 if light else 2
    return n


def _x_fit_text(text, limit):
    """Shorten the caption to fit X's limit (280 for normal accounts), ending with '…'."""
    text = text.strip()
    if _x_weighted_len(text) <= limit:
        return text
    out = ""
    for ch in text:
        if _x_weighted_len(out + ch) > limit - 1:
            break
        out += ch
    cut = out.rsplit(" ", 1)[0] if " " in out[-40:] else out     # don't cut a word in half
    return cut.rstrip(" ,.;:-") + "…"


def _x_blocked(res):
    """True when X's security wall (Cloudflare "Just a moment...") answered instead of the API.
    The request never reached X's API, so nothing was posted — safe to try again."""
    text = (res.text or "")[:300].lower()
    return "<html" in text or "<!doctype" in text or "just a moment" in text


def _x_duplicate(res):
    """X refuses a post whose text matches one you posted recently."""
    return res.status_code == 403 and "duplicate" in (res.text or "").lower()


def _x_error(res):
    """Plain-language X API errors."""
    if _x_duplicate(res):
        return "X refused it: the same text was already posted recently — change the caption a little"
    if _x_blocked(res):
        return ("X's security check (Cloudflare) blocked the request — this is on X's side and "
                "usually clears in a few minutes. Try publishing to X again.")
    try:
        body = res.json()
    except ValueError:
        body = {"detail": res.text[:200]}
    text = json.dumps(body)
    if res.status_code == 402 or "credit" in text.lower():
        return "X API credits used up — add credits in the X Developer Console (console.x.com)"
    if res.status_code == 401:
        return "X login expired or not allowed — click 'Connect X' on the API Tokens page again"
    if res.status_code == 429:
        return "X rate limit hit — wait a few minutes and try again"
    return f"X error (HTTP {res.status_code}): {body.get('detail') or body.get('title') or text[:200]}"


def _x_small_image(filepath):
    """X images must be 5 MB or less — shrink big images to a JPEG that fits."""
    if os.path.getsize(filepath) <= 5 * MB:
        return filepath, False
    from PIL import Image
    out = os.path.splitext(filepath)[0] + "_x.jpg"
    img = Image.open(filepath).convert("RGB")
    img.thumbnail((4096, 4096))
    quality = 90
    while True:
        img.save(out, "JPEG", quality=quality)
        if os.path.getsize(out) <= 5 * MB or quality <= 50:
            return out, True
        quality -= 10


def _x_call(method, url, job=None, **kw):
    """
    One X API request. If X's security wall ("Just a moment..."), a rate limit or a server
    hiccup answers, wait a few seconds and try again (max 3 tries).
    Every refusal is printed with X's exact reply, so the terminal always shows why.
    """
    step = url.replace(X_API, "").split("?")[0]
    res = None
    for attempt in range(1, 4):
        try:
            res = requests.request(method, url, **kw)
        except requests.exceptions.RequestException as e:
            if attempt == 3:
                raise
            print(f"[X] Connection problem on {step} ({e}) — trying again ({attempt}/3)")
            (job.wait if job else time.sleep)(5 * attempt)
            continue
        if res.status_code < 300:
            return res
        print(f"[X] ❌ {step} refused (HTTP {res.status_code}, transaction "
              f"{res.headers.get('x-transaction-id', '-')}): {(res.text or '')[:300]}")
        temporary = _x_blocked(res) or res.status_code in (429, 500, 502, 503, 504)
        if not temporary or attempt == 3:
            return res
        print(f"[X] Temporary block on X's side — trying again in {5 * attempt} s ({attempt}/3)...")
        if job:
            job.set_progress("x", None, f"retry {attempt}/3")
        (job.wait if job else time.sleep)(5 * attempt)
    return res


def _x_set_thumbnail(video_id, thumb_path, auth):
    """
    Upload the thumbnail image, then attach it to the video as its preview image
    (POST /2/media/metadata). Returns "" on success, or a short note if X refused it —
    the post still goes out, with X's own thumbnail.
    """
    try:
        with open(thumb_path, "rb") as f:
            image_bytes = f.read()
        res = _x_call("POST", f"{X_API}/media/upload", headers=auth, timeout=120,
                      files={"media": ("thumbnail.jpg", image_bytes, "image/jpeg")},
                      data={"media_category": "tweet_image"})
        if res.status_code >= 300:
            raise RuntimeError(_x_error(res))
        image_id = res.json().get("data", {}).get("id")
        res = _x_call("POST", f"{X_API}/media/metadata", headers=auth, timeout=60, json={
            "id": str(video_id),
            "metadata": {"preview_image": {"media_key": {"media": str(image_id), "media_category": "TweetImage"}}},
        })
        if res.status_code >= 300:
            raise RuntimeError(_x_error(res))
        print("[X] ✅ Thumbnail set")
        return ""
    except Exception as e:
        if "credits" in str(e):
            raise                                    # no credits -> posting would fail too
        print(f"[X] ⚠️  X refused the custom thumbnail ({e}) — posting with X's own thumbnail")
        return "X refused the custom thumbnail, so it uses its own"


def upload_x(filepath, filename, caption, media_type, job=None, thumb=None, publish_at=None):
    """
    1) upload the media  (images: one request · videos: initialize -> append pieces -> finalize)
    2) wait for X to process the video
    3) create the post with the caption and the media
    """
    import x_auth
    job = job or JobControl()

    token = x_auth.get_valid_token()
    if not token:
        print("[X] ⚠️  Not connected — click 'Connect X' on the API Tokens page")
        return {"success": False, "error": "X not connected — click 'Connect X' on the API Tokens page"}
    auth = {"Authorization": f"Bearer {token}", "User-Agent": "ExpressPublisher/1.0"}

    try:
        # ── STEP 1: upload the media ──
        if media_type == "image":
            path, temp = _x_small_image(filepath)
            print(f"[X] Uploading image: {filename}")
            job.set_progress("x", None, "uploading")
            category = "tweet_gif" if path.lower().endswith(".gif") else "tweet_image"
            with open(path, "rb") as f:
                image_bytes = f.read()
            res = _x_call("POST", f"{X_API}/media/upload", job, headers=auth, timeout=120,
                          files={"media": (os.path.basename(path), image_bytes)},
                          data={"media_category": category})
            if temp:
                os.remove(path)
            if res.status_code >= 300:
                return {"success": False, "error": _x_error(res)}
            media_id = res.json().get("data", {}).get("id")
        else:
            # Length check: 20 min for normal accounts, 125 min for Premium/verified
            secs = _video_seconds(filepath)
            if secs is not None and secs > X_PREMIUM_MAX:
                return {"success": False, "error": f"X allows videos up to 125 min — this one is {_length(secs)}"}
            if secs is not None and secs > X_DEFAULT_MAX:
                plan = None
                try:
                    me = requests.get(f"{X_API}/users/me", headers=auth, timeout=30,
                                      params={"user.fields": "subscription_type,verified_type"})
                    plan = (me.json().get("data") or {}).get("subscription_type")
                except Exception:
                    pass
                print(f"[X] Video is {_length(secs)} — account plan: {plan or 'unknown'}")
                if plan in ("None", "Basic"):
                    return {"success": False, "error": f"X allows 20 min for this account (longer needs X Premium) "
                                                       f"— this video is {_length(secs)}"}
            size = os.path.getsize(filepath)
            print(f"[X] Uploading video: {filename} ({size // MB} MB)")
            res = _x_call("POST", f"{X_API}/media/upload/initialize", job, headers=auth, timeout=60, json={
                "media_type":     "video/quicktime" if filepath.lower().endswith(".mov") else "video/mp4",
                "total_bytes":    size,
                "media_category": "tweet_video",
            })
            if res.status_code >= 300:
                return {"success": False, "error": _x_error(res)}
            media_id = res.json().get("data", {}).get("id")

            # send the file in 4 MB pieces (progress + Stop work between pieces)
            piece_size = 4 * MB
            sent, index = 0, 0
            job.set_progress("x", 0, "0%")
            with open(filepath, "rb") as f:
                while True:
                    job.check()
                    piece = f.read(piece_size)
                    if not piece:
                        break
                    for attempt in range(1, 6):          # retry a piece if the connection drops
                        try:
                            r = requests.post(f"{X_API}/media/upload/{media_id}/append", headers=auth,
                                              timeout=300, data={"segment_index": index},
                                              files={"media": ("chunk", piece, "application/octet-stream")})
                            if r.status_code < 300:
                                break
                            err = _x_error(r)
                            if r.status_code < 500 and r.status_code != 429:
                                return {"success": False, "error": err}
                        except requests.exceptions.RequestException as e:
                            err = str(e)
                        print(f"[X] Piece {index + 1} failed (try {attempt}/5): {err[:120]} — retrying...")
                        job.wait(3 * attempt)
                    else:
                        return {"success": False, "error": f"X upload failed on piece {index + 1}: {err}"}
                    sent  += len(piece)
                    index += 1
                    pct = min(99, sent * 100 // size)
                    job.set_progress("x", pct, f"{pct}%")

            res = _x_call("POST", f"{X_API}/media/upload/{media_id}/finalize", job, headers=auth, timeout=60)
            if res.status_code >= 300:
                return {"success": False, "error": _x_error(res)}
            info = res.json().get("data", {}).get("processing_info")

            # ── STEP 2: wait for X to process the video ──
            job.set_progress("x", None, "processing")
            # Long videos take X longer: wait 10 min + 1 min per minute of video (max 2 hours)
            x_wait  = int(min(2 * 60 * 60, 10 * 60 + (_video_seconds(filepath) or 0)))
            started = time.time()
            while True:
                if time.time() - started > x_wait:
                    return {"success": False, "error": f"X was still processing the video after {x_wait // 60} min"}
                if not info or info.get("state") == "succeeded":
                    break
                if info.get("state") == "failed":
                    reason = (info.get("error") or {}).get("message") or "processing failed"
                    return {"success": False, "error": f"X couldn't process the video: {reason}"}
                job.wait(max(2, int(info.get("check_after_secs", 5))))
                try:
                    r = requests.get(f"{X_API}/media/upload", headers=auth, timeout=60,
                                     params={"command": "STATUS", "media_id": media_id})
                    if r.status_code < 300:
                        info = r.json().get("data", {}).get("processing_info")
                except (requests.exceptions.RequestException, ValueError) as e:
                    print(f"[X] (status check hiccup: {e})")
                print(f"[X] Processing: {info.get('state') if info else 'done'} ({info.get('progress_percent', '') if info else ''}%)")

        if not media_id:
            return {"success": False, "error": "X did not return a media id"}

        # ── Custom video thumbnail (X calls it the "preview image") ──
        thumb_note = ""
        if thumb and media_type == "video" and os.path.exists(thumb):
            try:
                thumb_note = _x_set_thumbnail(media_id, thumb, auth)
            except RuntimeError as e:
                return {"success": False, "error": str(e)}

        # ── STEP 3: create the post ──
        # Scheduled post: the video is uploaded and processed — post at exactly the go-live time
        _hold_until(job, "x", publish_at)
        job.check()
        job.set_progress("x", None, "posting")
        limit = int(os.getenv("X_MAX_CHARS", "280") or 280)        # Premium accounts can set more
        text  = _x_fit_text(caption or "", limit)
        body  = {"media": {"media_ids": [str(media_id)]}}
        if text:
            body["text"] = text                                 # empty caption -> video/photo only
        # The uploaded video is reused on every try — nothing is uploaded twice.
        shortened = text != (caption or "").strip()
        dup_fixed = False
        for attempt in range(1, 5):
            res = requests.post(f"{X_API}/tweets", headers=auth, timeout=60, json=body)
            if res.status_code < 300:
                break
            print(f"[X] ❌ Post refused (HTTP {res.status_code}, transaction "
                  f"{res.headers.get('x-transaction-id', '-')}): {(res.text or '')[:300]}")
            # Same text as a recent post -> add the time so X accepts it
            if _x_duplicate(res) and not dup_fixed and text:
                stamp = datetime.now().strftime("%I:%M %p").lstrip("0")
                text  = _x_fit_text(text, limit - len(stamp) - 3) + " · " + stamp
                body["text"], dup_fixed = text, True
                print(f"[X] Same text was posted recently — adding the time ({stamp}) and trying again")
                continue
            # X's security wall ("Just a moment..."), rate limit or X server trouble -> short wait, retry
            temporary = _x_blocked(res) or res.status_code in (429, 500, 502, 503, 504)
            if not temporary or attempt >= 3:
                break
            wait = 5 * attempt
            print(f"[X] Temporary block on X's side — trying again in {wait} s ({attempt}/3)...")
            job.set_progress("x", None, f"retry {attempt}/3")
            job.wait(wait)
        if res.status_code >= 300:
            return {"success": False, "error": _x_error(res)}
        post_id = res.json().get("data", {}).get("id")
        print(f"[X] ✅ Posted! https://x.com/i/status/{post_id}")
        result = {"success": True, "post_id": post_id, "url": f"https://x.com/i/status/{post_id}"}
        notes = [thumb_note] if thumb_note else []
        if dup_fixed:
            notes.append("X had the same text already, so the time was added to the caption")
        if shortened:
            notes.append(f"caption shortened to fit X's {limit}-character limit")
        if "http://" in text or "https://" in text:
            notes.append("the post has a link, which X charges more for ($0.20 instead of $0.015)")
        if notes:
            result["note"] = "Posted — " + "; ".join(notes)
        return result

    except Cancelled:
        raise
    except Exception as e:
        print(f"[X] ❌ Exception: {e}")
        return {"success": False, "error": str(e)}


# ─────────────────────────────────────────
#  MAIN DISPATCHER
# ─────────────────────────────────────────
def _meta_ready(filepath, filename, media_type, job, platform):
    """Facebook + Instagram: a smaller, standard MP4 (max 1080p, 30 fps, index at the start).
    Made only once — whichever of the two asks first converts, the other reuses the file.
    Small files that are already fine are sent as they are. Photos are untouched."""
    if media_type != "video":
        return filepath, filename
    import video_prep
    try:
        return video_prep.prepare_video(filepath, filename, job, progress_platform=platform)
    except Cancelled:
        raise
    except Exception as e:
        print(f"[Video] ⚠️  Couldn't make the Meta copy ({e}) — sending the original")
        return filepath, filename


def _upload_one(platform, filepath, filename, media_type, caption, job, extras=None):
    """Upload to a single platform and return its result."""
    extras = extras or {}
    thumbs = extras.get("thumbs", {}) if media_type == "video" else {}
    # A caption is either plain text, or {"title": ..., "text": ...} for platforms with a title box
    title = None
    if isinstance(caption, dict):
        title   = (caption.get("title") or "").strip()
        caption = (caption.get("text") or "").strip()
    publish_at = extras.get("publish_at")        # scheduled post: exact go-live time (unix)
    try:
        job.check()
        if platform == "yt":
            # Our own daily cap (YOUTUBE_DAILY_LIMIT) — stop before YouTube refuses
            import youtube_limit
            ticket = youtube_limit.reserve()
            if ticket is None:
                u = youtube_limit.usage()
                hours = max(1, round(u["next_free_in"] / 3600))
                print(f"[YouTube] ⛔ Daily limit of {u['limit']} uploads reached — skipped")
                return {"success": False, "error": f"Daily YouTube limit reached ({u['used']}/{u['limit']} in the last 24 h). "
                                                   f"Next upload possible in about {hours} h."}
            if media_type == "image":
                youtube_limit.release(ticket)          # a Community post isn't a video upload
                result = upload_youtube_photo(filepath, filename, caption, job, publish_at=publish_at)
                result.pop("community", None)
                return result
            else:
                yt_path, yt_name = filepath, filename
                fmt = extras.get("yt_format")
                if fmt == "video":
                    # Regular video: YouTube turns square/vertical videos up to 3 min into Shorts,
                    # so upload a 16:9 copy (black bars at the sides) to keep it a normal video
                    import video_prep
                    yt_path, yt_name = video_prep.widen_for_youtube(filepath, filename, job)
                elif fmt == "short" and "#shorts" not in (caption + " " + (title or "")).lower():
                    caption = (caption + "\n\n#Shorts").strip()        # helps YouTube put it in the Shorts feed
                result = upload_youtube(yt_path, yt_name, caption, job, thumb=thumbs.get("yt"), publish_at=publish_at, title=title)
            result.pop("community", None)
            if result.get("success"):
                u = youtube_limit.usage()
                print(f"[YouTube] Daily count: {u['used']}/{u['limit']}")
            else:
                youtube_limit.release(ticket)          # failed uploads don't count
            return result

        if platform == "fb":
            fb_path, fb_name = _meta_ready(filepath, filename, media_type, job, "fb")
            result = upload_facebook(fb_path, fb_name, caption, media_type, job, thumb=thumbs.get("fb"), publish_at=publish_at,
                                     title=title if media_type == "video" else None)
            if isinstance(result, dict):
                result["sent_bytes"] = os.path.getsize(fb_path)
            return result

        if platform == "ig":
            filepath, filename = _meta_ready(filepath, filename, media_type, job, "ig")
            result = upload_instagram(filepath, filename, caption, media_type, job,
                                      cover_path=extras.get("ig_cover") if media_type == "video" else None,
                                      publish_at=publish_at)
            if isinstance(result, dict):
                result["sent_bytes"] = os.path.getsize(filepath)
            return result

        if platform == "tt":
            if media_type == "image":
                return upload_tiktok_photo(filepath, filename, caption, job, publish_at=publish_at, title=title)
            return upload_tiktok(filepath, filename, caption, job, cover_ms=extras.get("tt_cover_ms"), publish_at=publish_at)

        if platform == "x":
            return upload_x(filepath, filename, caption, media_type, job, thumb=thumbs.get("x"), publish_at=publish_at)

        return {"success": False, "error": f"Unknown platform: {platform}"}
    except Cancelled:
        print(f"[Uploader] ⏹ {platform} stopped by user")
        return {"success": False, "cancelled": True, "error": "Stopped by user"}


def _add_post_link(platform, result, media_type):
    """Give every successful post a link, so History can open it."""
    if not isinstance(result, dict) or not result.get("success") or result.get("url"):
        return result
    pid = result.get("post_id")
    if platform == "fb" and pid:
        result["url"] = (f"https://www.facebook.com/watch/?v={pid}" if media_type == "video"
                         else f"https://www.facebook.com/{pid}")
    return result


def upload_to_platforms(filepath, filename, media_type, platforms, captions, on_result=None, job=None, extras=None):
    """
    Upload the file to all selected platforms AT THE SAME TIME
    (one thread per platform), instead of one after another.
    on_result(platform, result) is called as soon as EACH platform finishes.
    job (JobControl): lets the user stop the upload and shows progress.
    Returns dict of results per platform.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import estimates

    job   = job or JobControl()
    start = time.time()

    # Thumbnail choices: passed directly, or saved with a scheduled post
    captions = dict(captions or {})
    if extras is None:
        extras = captions.pop("_extras", None) or {}
    else:
        captions.pop("_extras", None)

    # No Convert switch any more: Facebook and Instagram always get a smaller, Meta-safe
    # copy (made once, shared by both — see _meta_ready). YouTube, TikTok and X get the
    # original file (TikTok still gets a safe copy only when its frame rate needs it).

    job.set_stage("Uploading")
    upload_bytes = os.path.getsize(filepath)
    upload_start = time.time()
    print(f"\n[Uploader] Starting upload to: {platforms} (in parallel)")

    results = {}
    with ThreadPoolExecutor(max_workers=max(1, len(platforms))) as pool:
        jobs = {
            pool.submit(_upload_one, p, filepath, filename, media_type, captions.get(p, ""), job, extras): p
            for p in platforms
        }
        for done in as_completed(jobs):          # handle whichever finishes first
            p = jobs[done]
            try:
                results[p] = done.result()
            except BaseException as e:
                results[p] = {"success": False, "error": str(e)}
            results[p] = _add_post_link(p, results[p], media_type)
            took = time.time() - upload_start
            ok = results[p].get("success")
            print(f"[Uploader] {p} finished after {time.time() - start:.0f} s — "
                  f"{'OK' if ok else 'FAILED: ' + str(results[p].get('error', ''))[:300]}")
            # Learn real speeds so the next time estimate is more accurate
            sent = results[p].pop("sent_bytes", upload_bytes) if isinstance(results[p], dict) else upload_bytes
            if results[p].get("success") and media_type == "video":
                estimates.record_platform(p, sent, took)
            if on_result:
                on_result(p, results[p])

    print(f"[Uploader] Done in {time.time() - start:.0f} s. Results: {json.dumps(results, indent=2)}\n")
    return results
