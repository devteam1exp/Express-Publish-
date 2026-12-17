import os
import sys
import threading
import webbrowser

import paths
# Run from the app's own folder, so the database, uploads and settings are always found
# (also when started as the .exe or from a shortcut)
os.chdir(paths.DATA_DIR)

# Load every token / client ID / secret from the encrypted settings file (settings.dat).
# The first time, an old .env is imported automatically.
import settings_store
settings_store.init()

# Debug mode is OFF: through ngrok this app is on the internet, and Flask's debug mode
# would let a stranger run commands on this PC if an error page ever showed up.
DEBUG = (not paths.FROZEN) and os.getenv("FLASK_DEBUG_MODE", "off").strip().lower() in ("on", "1", "true", "yes")

if DEBUG:
    # Debug mode runs this file twice (a watcher + the real server). This flag lets app.py
    # start the scheduler only in the real server, so posts never go out twice.
    os.environ["PUBLISHER_DEBUG_RELOADER"] = "1"

from app import app

if __name__ == "__main__":
    print("Starting Express Publisher...")
    print("Open http://localhost:5000 in your browser")
    if paths.FROZEN:
        print("Keep this window open while you use the app (and for scheduled posts). Close it to stop the app.")
        threading.Timer(1.5, lambda: webbrowser.open("http://localhost:5000")).start()
    else:
        print("After changing any .py file, stop this window (Ctrl+C) and run  python main.py  again.")
    app.run(debug=DEBUG, host="0.0.0.0", port=5000, threaded=True)
