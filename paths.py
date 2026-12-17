"""
Where the app finds its files — works both as normal Python and as the .exe.

APP_DIR  = the app's own files that never change (the page templates).
           Inside the .exe these are unpacked by PyInstaller.
DATA_DIR = everything the app saves and the user may add: settings, database,
           uploads, logos in "static", stats. Always next to main.py / the .exe,
           so nothing is lost when the app closes.
"""
import os
import sys

FROZEN   = getattr(sys, "frozen", False)                      # True when running as the .exe
APP_DIR  = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.dirname(os.path.abspath(sys.executable)) if FROZEN \
           else os.path.dirname(os.path.abspath(__file__))


def data(*parts):
    """A path inside the data folder, e.g. data("publisher.db")."""
    return os.path.join(DATA_DIR, *parts)


def app_file(*parts):
    """A path inside the app's own files, e.g. app_file("templates")."""
    return os.path.join(APP_DIR, *parts)
