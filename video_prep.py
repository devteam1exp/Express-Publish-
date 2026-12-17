"""
Prepares a video before it is sent to the platforms.

Why:
  - Instagram rejects many videos (screen recordings, odd frame rates,
    wrong codecs) with "processing failed".
  - Big files upload slowly over office internet.

What it does:
  Converts the video ONCE into a standard, smaller MP4 that every
  platform accepts (H.264 video, AAC audio, 30 fps, max 1920 px,
  "fast start"). All platforms then upload this smaller file.

Needs ffmpeg. Easiest install on Windows:
    pip install imageio-ffmpeg
(or install ffmpeg itself and put it on PATH).
Set VIDEO_OPTIMIZE=off in .env to switch this off.
"""
import os
import re
import threading
import shutil
import subprocess
import time

# Files smaller than this that are already H.264 + AAC are used as they are
SMALL_ENOUGH_MB = 40


def _find_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def _probe(ffmpeg, path):
    """Read the codec info that ffmpeg prints about a file."""
    res = subprocess.run([ffmpeg, "-hide_banner", "-i", path],
                         capture_output=True, text=True, errors="ignore")
    return res.stderr


def video_seconds(path):
    """Length of a video in seconds (None if it can't be read)."""
    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        return None
    m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", _probe(ffmpeg, path))
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def _moov_first(path):
    """True if the MP4's index ('moov') comes before the video data ('mdat').
    Screen recorders often put it at the END, which Instagram's processing dislikes."""
    import struct
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            pos = 0
            while pos < size:
                f.seek(pos)
                head = f.read(16)
                if len(head) < 8:
                    return True
                box_size, box = struct.unpack(">I4s", head[:8])
                if box_size == 1:
                    box_size = struct.unpack(">Q", head[8:16])[0]
                if box == b"moov":
                    return True
                if box == b"mdat":
                    return False
                if box_size < 8:
                    return True
                pos += box_size
    except Exception:
        pass
    return True


def _check(info, path):
    """Read the facts we need from ffmpeg's description of the file."""
    fps_m = re.search(r"(\d+(?:\.\d+)?) fps", info)
    tbr_m = re.search(r"(\d+(?:\.\d+)?) tbr", info)
    size_m = re.search(r"Video: .*?(\d{2,5})x(\d{2,5})", info)
    audio = re.search(r"Audio: (\w+)", info)
    fps = float(fps_m.group(1)) if fps_m else 30.0
    tbr = float(tbr_m.group(1)) if tbr_m else fps
    return {
        "h264":       re.search(r"Video: h264", info) is not None,
        "audio_ok":   audio is None or audio.group(1) == "aac",
        "fps_ok":     23 <= fps <= 60,
        "steady_fps": abs(fps - tbr) < 1,          # "30 fps, 59.94 tbr" = variable frame rate
        "size_ok":    not size_m or max(int(size_m.group(1)), int(size_m.group(2))) <= 1920,
        "moov_first": _moov_first(path),
    }


def instagram_ready(filepath, filename, job=None):
    """
    Instagram fails ('ProcessingFailedError' / 2207077) on files like screen recordings:
    variable frame rate, index at the end of the file, odd sizes. If the file isn't safe,
    make a converted copy FOR INSTAGRAM ONLY (even when the Convert switch is off).
    Returns (path, filename).
    """
    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        return filepath, filename
    c = _check(_probe(ffmpeg, filepath), filepath)
    problems = [name for name, ok in (("not H.264/AAC", c["h264"] and c["audio_ok"]),
                                      ("frame rate", c["fps_ok"]),
                                      ("variable frame rate", c["steady_fps"]),
                                      ("index at the end of the file", c["moov_first"]),
                                      ("bigger than 1920 px", c["size_ok"])) if not ok]
    if not problems:
        return filepath, filename
    print(f"[Instagram] Original file isn't Instagram-safe ({', '.join(problems)}) — "
          f"converting a copy for Instagram only")
    return prepare_video(filepath, filename, job, force=True, progress_platform="ig")


def tiktok_ready(filepath, filename, job=None):
    """
    TikTok refuses videos below 23 fps or above 60 fps ("frame_rate_check_failed") and
    wants H.264/H.265. If the original isn't safe, make a converted copy FOR TIKTOK ONLY
    (even when the Convert switch is off). Returns (path, filename).
    """
    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        return filepath, filename
    info = _probe(ffmpeg, filepath)
    c = _check(info, filepath)
    fps_m = re.search(r"(\d+(?:\.\d+)?) fps", info)
    problems = []
    if not c["fps_ok"]:
        problems.append(f"frame rate {fps_m.group(1) if fps_m else '?'} fps — TikTok needs 23-60")
    if not re.search(r"Video: (h264|hevc)", info):
        problems.append("not H.264/H.265")
    if not problems:
        return filepath, filename
    print(f"[TikTok] Original file isn't TikTok-safe ({', '.join(problems)}) — converting a copy for TikTok only")
    return prepare_video(filepath, filename, job, force=True, progress_platform="tt")


# One conversion of the same file at a time: Instagram and TikTok may both need the
# safe copy at the same moment — the second one waits and then reuses the finished file.
_convert_locks, _locks_guard = {}, threading.Lock()


def prepare_video(filepath, filename, job=None, force=False, progress_platform=None):
    with _locks_guard:
        lock = _convert_locks.setdefault(os.path.abspath(filepath), threading.Lock())
    with lock:
        return _prepare_video(filepath, filename, job, force, progress_platform)


def _prepare_video(filepath, filename, job=None, force=False, progress_platform=None):
    """
    Returns (path, filename) of the file to upload.
    Falls back to the original file if anything goes wrong.
    job (JobControl, optional): lets the user stop the conversion and shows progress.
    """
    if not force and os.getenv("VIDEO_OPTIMIZE", "on").strip().lower() in ("off", "0", "false", "no"):
        return filepath, filename

    def show(text):
        """Progress text: on one platform's bar (Instagram-only copy) or the main stage."""
        if not job:
            return
        if progress_platform:
            job.set_progress(progress_platform, None, "preparing")     # the app just shows "preparing"
        # (the main stage text stays "Uploading" — conversion isn't shown in the app)

    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        print("[Video] ⚠️  ffmpeg not found — uploading the original file. "
              "Run:  pip install imageio-ffmpeg   to enable faster, Instagram-safe uploads")
        return filepath, filename

    size_mb = os.path.getsize(filepath) / (1024 * 1024)
    info    = _probe(ffmpeg, filepath)

    is_h264    = re.search(r"Video: h264", info) is not None
    audio      = re.search(r"Audio: (\w+)", info)
    audio_ok   = audio is None or audio.group(1) == "aac"
    fps_match  = re.search(r"(\d+(?:\.\d+)?) fps", info)
    fps        = float(fps_match.group(1)) if fps_match else 30.0
    fps_ok     = 23 <= fps <= 60

    c = _check(info, filepath)
    if (not force and size_mb <= SMALL_ENOUGH_MB and is_h264 and audio_ok and fps_ok
            and c["steady_fps"] and c["moov_first"] and c["size_ok"]):
        print(f"[Video] File is already small and compatible ({size_mb:.0f} MB) — no conversion needed")
        return filepath, filename

    base, _ = os.path.splitext(filename)
    out_name = f"{base}_ready.mp4"
    out_path = os.path.join(os.path.dirname(filepath), out_name)

    # Already converted earlier (e.g. same file uploaded again)
    if os.path.exists(out_path) and os.path.getmtime(out_path) >= os.path.getmtime(filepath):
        print(f"[Video] Using previously converted file: {out_name}")
        return out_path, out_name

    print(f"[Video] Converting {size_mb:.0f} MB video to a fast, Instagram-safe MP4...")
    show("Converting video…")

    # Total length of the video, to show conversion progress
    dur = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", info)
    total_sec = (int(dur.group(1)) * 3600 + int(dur.group(2)) * 60 + float(dur.group(3))) if dur else 0

    start = time.time()
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", filepath,
        # keep the long side at most 1920 px, sizes must be even numbers
        "-vf", "scale='if(gt(iw,ih),min(1920,iw),-2)':'if(gt(iw,ih),-2,min(1920,ih))',fps=30",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p", "-profile:v", "high",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
        "-movflags", "+faststart",
        "-progress", "pipe:1", "-nostats",
        out_path,
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, errors="ignore")

    # Read ffmpeg's progress lines; stop it if the user presses Stop
    stopped = False
    for line in proc.stdout:
        if job and job.cancelled:
            proc.kill()
            stopped = True
            break
        if line.startswith("out_time_ms=") and total_sec and job:
            try:
                done_sec = int(line.split("=")[1]) / 1_000_000
                pct = min(99, int(done_sec * 100 / total_sec))
                show(f"Converting video… {pct}%")
            except ValueError:
                pass
    proc.wait()
    err_text = proc.stderr.read() if proc.stderr else ""

    if stopped:
        try:
            os.remove(out_path)
        except OSError:
            pass
        print("[Video] ⏹ Conversion stopped by user")
        from job_control import Cancelled
        raise Cancelled()

    if proc.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
        print(f"[Video] ⚠️  Conversion failed — uploading the original. ffmpeg said: {err_text[-300:]}")
        return filepath, filename

    try:
        import estimates
        estimates.record_conversion(os.path.getsize(filepath), os.path.getsize(out_path), time.time() - start)
    except Exception:
        pass

    new_mb = os.path.getsize(out_path) / (1024 * 1024)
    print(f"[Video] ✅ Converted in {time.time() - start:.0f} s: {size_mb:.0f} MB -> {new_mb:.0f} MB")
    return out_path, out_name


def widen_for_youtube(filepath, filename, job=None):
    """
    Make a 16:9 copy of a vertical/square video (black bars left and right, height max 1080 px),
    so YouTube uploads it as a regular video instead of a Short.
    Returns (path, filename). Falls back to the original file if anything goes wrong.
    """
    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        print("[Video] ⚠️  ffmpeg not found — YouTube gets the original (it may become a Short)")
        return filepath, filename
    base, _ = os.path.splitext(filename)
    out_name = f"{base}_yt16x9.mp4"
    out_path = os.path.join(os.path.dirname(filepath), out_name)
    if os.path.exists(out_path) and os.path.getmtime(out_path) >= os.path.getmtime(filepath):
        print(f"[Video] Using the earlier 16:9 YouTube copy: {out_name}")
        return out_path, out_name
    if job:
        job.set_progress("yt", None, "preparing")
    info = _probe(ffmpeg, filepath)
    dur = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", info)
    total_sec = (int(dur.group(1)) * 3600 + int(dur.group(2)) * 60 + float(dur.group(3))) if dur else 0
    print("[Video] Making a 16:9 copy for YouTube (regular video, not a Short)...")
    start = time.time()
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", filepath,
        # height max 1080, then widen to 16:9 with black bars in the middle
        "-vf", "scale=-2:'min(1080,ih)',pad='max(iw,ceil(ih*16/9/2)*2)':ih:(ow-iw)/2:0:black,setsar=1",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
        "-movflags", "+faststart",
        "-progress", "pipe:1", "-nostats",
        out_path,
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="ignore")
    stopped = False
    for line in proc.stdout:
        if job and job.cancelled:
            proc.kill()
            stopped = True
            break
    proc.wait()
    err_text = proc.stderr.read() if proc.stderr else ""
    if stopped:
        try:
            os.remove(out_path)
        except OSError:
            pass
        from job_control import Cancelled
        raise Cancelled()
    if proc.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
        print(f"[Video] ⚠️  16:9 copy failed — YouTube gets the original (it may become a Short). ffmpeg said: {err_text[-300:]}")
        return filepath, filename
    print(f"[Video] ✅ 16:9 YouTube copy ready in {time.time() - start:.0f} s ({total_sec:.0f} s video)")
    return out_path, out_name
