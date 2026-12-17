"""
Lets a running upload be STOPPED and report its PROGRESS.

Each upload gets one JobControl. The upload code calls:
    job.check()          -> stops right here if the user pressed Stop
    job.wait(3)          -> like time.sleep(3), but wakes up at once on Stop
    job.set_progress()   -> tells the web page how far a platform is
"""
import threading
import time


class Cancelled(BaseException):
    """Raised when the user presses Stop.
    (BaseException so the normal 'except Exception' blocks don't swallow it.)"""


class JobControl:
    def __init__(self):
        self._stop     = threading.Event()
        self.progress  = {}          # platform -> {"pct": 0-100 or None, "text": "..."}
        self.stage     = "Starting"
        self.started   = time.time()

    # ── stopping ──
    def cancel(self):
        self._stop.set()

    @property
    def cancelled(self):
        return self._stop.is_set()

    def check(self):
        if self._stop.is_set():
            raise Cancelled()

    def wait(self, seconds):
        if self._stop.wait(seconds):
            raise Cancelled()

    # ── progress ──
    def set_progress(self, platform, pct=None, text=None):
        self.progress[platform] = {"pct": pct, "text": text or ""}

    def set_stage(self, text):
        self.stage = text
