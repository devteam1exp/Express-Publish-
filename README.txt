EXPRESS PUBLISHER — publish one video/image to YouTube, Facebook, Instagram, TikTok and X

══ OPTION A: THE WINDOWS APP (.exe) ══════════════════════════════════

MAKE THE APP (once, on a PC that has Python)
  1. Double-click  build.bat   (takes 2-5 minutes)
  2. The app is in  dist\Express Publisher\   — zip that folder to share it

USE THE APP (any Windows PC, no Python needed)
  1. Unzip the folder anywhere (e.g. Desktop) and double-click  Express Publisher.exe
     The browser opens by itself. Keep the black window open while you work.
  2. Open  API Tokens  in the app, fill in your own keys, press  Save
  3. Press  Connect YouTube / Connect TikTok / Connect X  to sign in
  4. For Instagram and TikTok photos, also run ngrok:
        ngrok http --url=your-name.ngrok-free.dev 5000
  If Windows says "Windows protected your PC": More info -> Run anyway.

══ OPTION B: WITH PYTHON ═══════════════════════════════════════════

  1. pip install -r requirements.txt
  2. python main.py   ->  open http://localhost:5000
  3. API Tokens page: fill in your keys, Save, then the Connect buttons
  (An old .env file is imported automatically the first time, then renamed
   to .env.imported — delete it once everything works.)

WHERE YOUR DATA IS (next to main.py / the .exe)
  settings.dat     all tokens, client IDs and secrets — ENCRYPTED for this Windows
                   user only. Never share it; it won't open on another PC anyway.
  publisher.db     history + scheduled posts
  uploads\         uploaded files
  static\          logos you add (e.g. instagram.png)

FILES
  main.py          starts the app
  app.py           the web server (pages + API, API Tokens page)
  settings_store.py  saves the tokens encrypted (replaces .env)
  paths.py         finds the app's folders (also inside the .exe)
  uploader.py      uploads to every platform (in parallel)
  scheduler.py     scheduled posts (start early, go live at the exact time)
  video_prep.py    converts videos (Instagram/TikTok-safe and 16:9 YouTube copies)
  thumbnails.py    makes a thumbnail in each platform's size
  ai_caption.py    AI captions for each platform
  estimates.py     time estimates
  database.py      history + schedule (publisher.db)
  youtube_limit.py the app's own YouTube daily counter
  job_control.py   Stop button + live progress
  youtube_auth.py  Connect YouTube
  tiktok_auth.py   Connect TikTok
  x_auth.py        Connect X
  get_token.py     old YouTube login script (the Connect button replaces it)
  ExpressPublisher.spec + build.bat   build the .exe
  templates/index.html   the page you see in the browser
