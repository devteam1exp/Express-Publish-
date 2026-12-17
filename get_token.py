from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import requests
import json
import webbrowser

import os
import paths
import settings_store

# (Easier now: the API Tokens page has a "Connect YouTube" button that does all of this.)
# Read the Google app keys from the app's saved settings (never type secrets into the code)
os.chdir(paths.DATA_DIR)
settings_store.init()
CLIENT_ID     = os.getenv("YOUTUBE_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("YOUTUBE_CLIENT_SECRET", "")
if not CLIENT_ID or not CLIENT_SECRET:
    raise SystemExit("Enter the YouTube Client ID and Client Secret on the API Tokens page first")
REDIRECT_URI  = "http://localhost:5050/"
SCOPE = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube"

auth_code = None

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        global auth_code
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        if "code" in params:
            auth_code = params["code"][0]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<h1>Success! Go back to terminal.</h1>")
        else:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b"No code found.")
    def log_message(self, format, *args):
        pass

auth_url = (
    f"https://accounts.google.com/o/oauth2/auth"
    f"?client_id={CLIENT_ID}"
    f"&redirect_uri=http%3A%2F%2Flocalhost%3A5050%2F"
    f"&scope={SCOPE}"
    f"&response_type=code"
    f"&access_type=offline"
    f"&prompt=consent"
)

print("Opening browser...")
webbrowser.open(auth_url)
print("Waiting for Google to redirect...")

server = HTTPServer(("localhost", 5050), Handler)
server.handle_request()

if auth_code:
    print("Got code! Getting tokens...")
    res = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "code":          auth_code,
            "client_id":     CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "redirect_uri":  REDIRECT_URI,
            "grant_type":    "authorization_code"
        }
    )
    data = res.json()
    if "refresh_token" in data:
        print(f"\n✅ SUCCESS!")
        print(f"YOUTUBE_REFRESH_TOKEN={data['refresh_token']}")
        # Also save straight into the app settings so the app uses it
        try:
            settings_store.save({"YOUTUBE_REFRESH_TOKEN": data["refresh_token"]})
            print("✅ Saved in the app's settings — restart the app")
        except Exception as e:
            print(f"⚠️  Could not save automatically ({e}) — paste the token in the API Tokens page")
    else:
        print("\n❌ Error:", json.dumps(data, indent=2))
else:
    print("❌ No code received")

input("\nPress Enter to close...")