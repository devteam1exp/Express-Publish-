# -*- mode: python ; coding: utf-8 -*-
# Build recipe for the Windows app. Don't run this file directly — double-click build.bat.
#   Result: dist\Express Publisher\Express Publisher.exe  (one folder — zip the folder to share it)
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

datas  = [("templates", "templates")]                   # the page
datas += collect_data_files("googleapiclient")          # YouTube API description files (needed offline)
datas += collect_data_files("imageio_ffmpeg")           # the ffmpeg program for preparing videos
datas += copy_metadata("apscheduler")                   # scheduled posts look up their parts by name
datas += copy_metadata("google-api-python-client")

hiddenimports  = collect_submodules("apscheduler")      # scheduled posts
hiddenimports += ["settings_store", "paths", "youtube_auth", "env_store"]

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "pytest"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Express Publisher",
    console=True,          # a small black window shows the log; close it to stop the app
    upx=False,             # UPX packing makes antivirus programs suspicious — keep it off
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    upx=False,
    name="Express Publisher",
)
