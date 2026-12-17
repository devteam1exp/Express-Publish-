"""
Runs scheduled posts at their time.

- Scheduled posts are saved in the database, so they survive a Flask restart:
  on start, every waiting post is put back on the timer.
- A post whose time passed while the app was OFF is published right after start
  (if it is less than MISSED_LIMIT_HOURS late), otherwise it is marked "missed".
- A post is marked "running" before it starts, so it can never be posted twice.
"""
from apscheduler.schedulers.background import BackgroundScheduler
from datetime import datetime, timedelta
import json
import os
import time
import database
import estimates
import uploader
from job_control import JobControl

scheduler = BackgroundScheduler()
MISSED_LIMIT_HOURS = 12

# A scheduled post GOES LIVE at its time — so the upload starts EARLIER:
# 1.5 x the time estimate + 5 min spare, and never less than 20 min
# (Facebook needs 10+ min notice for its own scheduling).
MIN_LEAD_SECONDS = 20 * 60
MAX_LEAD_SECONDS = 6 * 3600


def prepare_seconds(job):
    """How many seconds before the go-live time this post should start uploading."""
    try:
        # Only Facebook/Instagram get a smaller copy; the others send the original file,
        # so estimate with the original size (safer: starts early enough for every platform)
        est      = estimates.estimate(os.path.getsize(job["filepath"]), job["media_type"],
                                      json.loads(job["platforms"]), False)
        need     = est["total_seconds"] * 1.5 + 5 * 60
    except Exception:
        need = 0
    return int(min(MAX_LEAD_SECONDS, max(MIN_LEAD_SECONDS, need)))

# Scheduled posts that are publishing right now: job_id -> {"control", "results"}
# (lets the Schedule page show live progress and stop them)
RUNNING = {}


def run_scheduled_job(job_id):
    job = database.get_job(job_id)
    if not job or job["status"] != "pending":
        return                                     # cancelled, or already done
    database.update_schedule_status(job_id, "running")
    go_live = datetime.strptime(job["scheduled_at"], "%Y-%m-%d %H:%M")
    print(f"\n[Schedule] ⏰ Preparing scheduled post #{job_id}: {job['filename']} "
          f"— goes live at exactly {go_live.strftime('%I:%M %p').lstrip('0')}")

    platforms = json.loads(job["platforms"])
    captions  = json.loads(job["captions"])
    extras    = captions.pop("_extras", None) or {}
    extras["publish_at"] = go_live.timestamp()     # every platform goes live at this moment
    control   = JobControl()
    live      = {"control": control, "results": {}}
    RUNNING[job_id] = live
    try:
        results = uploader.upload_to_platforms(
            job["filepath"], job["filename"],
            job["media_type"], platforms, captions,
            on_result=lambda p, r: live["results"].__setitem__(p, r),
            job=control,
            extras=extras,
        )
    except Exception as e:
        results = {p: {"success": False, "error": str(e)} for p in platforms}
    finally:
        RUNNING.pop(job_id, None)

    ok      = [p for p, r in results.items() if r.get("success")]
    stopped = any(r.get("cancelled") for r in results.values())
    status  = "done" if len(ok) == len(platforms) else ("stopped" if stopped else ("partial" if ok else "failed"))
    database.update_schedule_status(job_id, status, results)
    captions.pop("_extras", None)
    database.add_history(job["filename"], job["media_type"], platforms, captions,
                         "Done" if status == "done" else "Failed", results)
    print(f"[Schedule] Post #{job_id} finished: {status}")


def schedule_job(job_id, run_at_str):
    """run_at_str = GO-LIVE time. The upload is put on the timer earlier (prepare_seconds).
    Returns (start time, lead seconds)."""
    go_live = datetime.strptime(run_at_str, "%Y-%m-%d %H:%M")
    job     = database.get_job(job_id)
    lead    = prepare_seconds(job) if job else MIN_LEAD_SECONDS
    run_at  = go_live - timedelta(seconds=lead)
    if run_at <= datetime.now():                  # not enough time left -> start right away
        run_at = datetime.now() + timedelta(seconds=5)
    scheduler.add_job(
        run_scheduled_job,
        trigger="date",
        run_date=run_at,
        args=[job_id],
        id=str(job_id),
        replace_existing=True,
        misfire_grace_time=MISSED_LIMIT_HOURS * 3600,
    )
    print(f"[Schedule] Post #{job_id} goes live {go_live.strftime('%Y-%m-%d %I:%M %p')} — "
          f"upload starts {run_at.strftime('%I:%M %p')} ({lead // 60} min early)")
    return run_at, lead


def live_info(job_id):
    """Progress of a scheduled post that is publishing right now (or None)."""
    live = RUNNING.get(job_id)
    if not live:
        return None
    c = live["control"]
    return {"progress": dict(c.progress), "results": dict(live["results"]), "stage": c.stage,
            "elapsed_seconds": round(time.time() - c.started), "stopping": c.cancelled}


def cancel_job(job_id):
    """Waiting post -> remove it. Publishing post -> stop it (it stays in the list as 'stopped')."""
    live = RUNNING.get(job_id)
    if live:
        live["control"].cancel()
        return "stopping"
    try:
        scheduler.remove_job(str(job_id))
    except Exception:
        pass
    database.delete_schedule(job_id)
    return "removed"


def restore_jobs():
    """Put saved posts back on the timer after the app (re)starts."""
    # A post that was in the middle of publishing when the app stopped
    for job in database.get_jobs_with_status("running"):
        database.update_schedule_status(job["id"], "failed",
                                        {"_": {"success": False, "error": "App was stopped while publishing"}})

    now = datetime.now()
    for job in database.get_pending_jobs():
        try:
            run_at = datetime.strptime(job["scheduled_at"], "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        if run_at > now:
            schedule_job(job["id"], job["scheduled_at"])
            print(f"[Schedule] Restored post #{job['id']} for {job['scheduled_at']}")
        elif now - run_at <= timedelta(hours=MISSED_LIMIT_HOURS):
            soon = (now + timedelta(seconds=15)).strftime("%Y-%m-%d %H:%M:%S")
            scheduler.add_job(run_scheduled_job, trigger="date",
                              run_date=datetime.strptime(soon, "%Y-%m-%d %H:%M:%S"),
                              args=[job["id"]], id=str(job["id"]), replace_existing=True)
            print(f"[Schedule] Post #{job['id']} was due at {job['scheduled_at']} while the app was off — publishing now")
        else:
            database.update_schedule_status(job["id"], "missed",
                                            {"_": {"success": False, "error": f"App was off at the scheduled time ({job['scheduled_at']})"}})
            print(f"[Schedule] Post #{job['id']} missed (due {job['scheduled_at']}, more than {MISSED_LIMIT_HOURS} h ago)")


def start():
    if not scheduler.running:
        scheduler.start()
        restore_jobs()
