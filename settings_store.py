"""
Saves every token, client ID, secret and setting of the app — instead of the .env file.

- The values are kept in  settings.dat  next to the app (or the .exe).
- On Windows the file is encrypted with Windows' own protection (DPAPI):
  only the same Windows user on the same PC can read it. A copied file is useless elsewhere.
- On other systems (e.g. a Linux server) Windows protection doesn't exist, so the file is
  only scrambled and readable by the file's owner — keep that server private.
- At start-up all values are put into the app's environment, so the rest of the code
  keeps using os.getenv("NAME") exactly as before.
- The first time, an old .env file is imported automatically and renamed to
  ".env.imported" (delete it once everything works — it still holds the secrets in plain text).
"""
import base64
import json
import os
import sys
import threading

import paths

FILE        = paths.data("settings.dat")
_LOCK       = threading.Lock()
_MAGIC_WIN  = b"EPS1"      # encrypted with Windows DPAPI
_MAGIC_PLAIN = b"EPS0"     # only scrambled (no DPAPI available)
_values     = {}           # current settings (name -> text)
READY       = False        # True after init()


# ── Windows DPAPI (built into Windows, no extra install) ────────────────────
def _dpapi(data, protect):
    """Encrypt (protect=True) or decrypt bytes with the Windows user's key."""
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf  = ctypes.create_string_buffer(data, len(data))
    blob_in  = BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = BLOB()
    crypt32  = ctypes.windll.crypt32
    UI_FORBIDDEN = 0x01
    if protect:
        ok = crypt32.CryptProtectData(ctypes.byref(blob_in), ctypes.c_wchar_p("Express Publisher"),
                                      None, None, None, UI_FORBIDDEN, ctypes.byref(blob_out))
    else:
        ok = crypt32.CryptUnprotectData(ctypes.byref(blob_in), None,
                                        None, None, None, UI_FORBIDDEN, ctypes.byref(blob_out))
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def _encode(values):
    raw = json.dumps(values, ensure_ascii=False).encode("utf-8")
    if sys.platform == "win32":
        try:
            return _MAGIC_WIN + _dpapi(raw, True)
        except Exception as e:
            print(f"[Settings] ⚠️  Windows encryption failed ({e}) — saving without it")
    return _MAGIC_PLAIN + base64.b64encode(raw[::-1])


def _decode(blob):
    if blob.startswith(_MAGIC_WIN):
        raw = _dpapi(blob[len(_MAGIC_WIN):], False)
    elif blob.startswith(_MAGIC_PLAIN):
        raw = base64.b64decode(blob[len(_MAGIC_PLAIN):])[::-1]
    else:
        raise ValueError("unknown settings file format")
    data = json.loads(raw.decode("utf-8"))
    return {str(k): str(v) for k, v in data.items() if v is not None}


# ── reading / writing ───────────────────────────────────────────────────────
def _write_file(values):
    tmp = FILE + ".tmp"
    with open(tmp, "wb") as f:
        f.write(_encode(values))
    os.replace(tmp, FILE)                     # all-or-nothing: never a half-written file
    if sys.platform != "win32":
        try:
            os.chmod(FILE, 0o600)             # only the owner may read it
        except OSError:
            pass


def _read_file():
    with open(FILE, "rb") as f:
        return _decode(f.read())


def _import_env_file():
    """First start: copy an old .env into the settings, then rename it."""
    for env_path in (paths.data(".env"), paths.app_file(".env")):
        if not os.path.isfile(env_path):
            continue
        try:
            from dotenv import dotenv_values
            found = {k: (v or "") for k, v in dotenv_values(env_path).items() if k}
        except Exception as e:
            print(f"[Settings] ⚠️  Could not read {env_path}: {e}")
            continue
        if not found:
            continue
        _values.update({k: v for k, v in found.items() if v.strip()})
        _write_file(_values)
        try:
            os.replace(env_path, env_path + ".imported")
            print(f"[Settings] ✅ Imported {len(found)} values from .env into settings.dat. "
                  f"The old file is now '.env.imported' — delete it once everything works.")
        except OSError:
            print(f"[Settings] ✅ Imported {len(found)} values from .env (could not rename the old file)")
        return


def init():
    """Call once at start-up, before the rest of the app is imported."""
    global READY
    with _LOCK:
        _values.clear()
        if os.path.isfile(FILE):
            try:
                _values.update(_read_file())
            except Exception as e:
                bad = FILE + ".unreadable"
                try:
                    os.replace(FILE, bad)
                except OSError:
                    pass
                print(f"[Settings] ❌ settings.dat could not be opened ({e}). It may come from another PC or "
                      f"Windows user. Saved it as settings.dat.unreadable — enter your tokens again on the API Tokens page.")
        else:
            _import_env_file()
        for k, v in _values.items():
            os.environ[k] = v
        READY = True
    print(f"[Settings] {len(_values)} settings loaded from settings.dat")


def get(name, default=""):
    with _LOCK:
        return _values.get(name, default)


def all_values():
    with _LOCK:
        return dict(_values)


def save(updates):
    """updates = {"NAME": "value"}; a value of None removes that setting."""
    with _LOCK:
        for k, v in updates.items():
            k = str(k).strip()
            if not k:
                continue
            if v is None:
                _values.pop(k, None)
                os.environ.pop(k, None)
            else:
                v = str(v).replace("\r", "").replace("\n", "").strip()
                _values[k] = v
                os.environ[k] = v
        _write_file(_values)
