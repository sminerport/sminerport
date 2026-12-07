#!/usr/bin/env python3
"""Authorize the now-playing card to read your Spotify listening activity.

Opens Spotify's consent page, catches the redirect on 127.0.0.1, swaps the code
for a refresh token and stores the three secrets now-playing.yml needs with
`gh secret set`. No secret is printed.

Once, in https://developer.spotify.com/dashboard: open your app (or create one;
the owner needs Premium), tick "Web API" and add the redirect URI
http://127.0.0.1:8888/callback. Then, from a terminal:

    python3 scripts/spotify_auth.py

Spotify expires refresh tokens after six months. When the workflow fails with
`invalid_grant`, run this again.
"""

import argparse
import getpass
import http.server
import os
import secrets
import select
import shutil
import subprocess
import sys
import urllib.parse
import webbrowser

from now_playing import ENV, latest_track, token_request

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
SCOPES = "user-read-currently-playing user-read-recently-played"


class Callback(http.server.BaseHTTPRequestHandler):
    query = None  # query string of the redirect, once it arrives

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/callback":
            self.send_error(404)
            return
        Callback.query = urllib.parse.parse_qs(parsed.query)
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Done. Close this tab and go back to the terminal.\n")

    def log_message(self, *args):  # the request line carries the code; keep it off the terminal
        pass


def open_browser(url):
    """Best effort (the URL is printed as well). Under WSL, hand it to Windows."""
    try:
        if shutil.which("wslview"):
            subprocess.run(["wslview", url], check=False)
        elif shutil.which("powershell.exe"):
            subprocess.run(["powershell.exe", "-NoProfile", "-Command", f"Start-Process '{url}'"], check=False)
        else:
            webbrowser.open(url)
    except OSError:
        pass


def wait_for_redirect(server):
    """Return the redirect's query, from the local server or from a URL pasted on stdin."""
    print(
        "Waiting for Spotify to send the browser back here. If the browser shows a\n"
        "connection error instead, paste the address it ended up on and press Enter."
    )
    server.timeout = 0.5
    stdin_open = True
    while Callback.query is None:
        server.handle_request()
        if stdin_open and select.select([sys.stdin], [], [], 0)[0]:
            line = sys.stdin.readline()
            stdin_open = bool(line)
            if line.strip():
                Callback.query = urllib.parse.parse_qs(urllib.parse.urlparse(line.strip()).query)
    return Callback.query


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default="sminerport/sminerport", help="repository whose Actions secrets to set")
    ap.add_argument("--port", type=int, default=8888, help="port of the redirect URI registered with Spotify")
    args = ap.parse_args()

    client_id = os.environ.get("SPOTIFY_CLIENT_ID") or input("Spotify client ID: ").strip()
    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET") or getpass.getpass("Spotify client secret (hidden): ").strip()
    redirect_uri = f"http://127.0.0.1:{args.port}/callback"
    state = secrets.token_urlsafe(16)
    url = f"{AUTHORIZE_URL}?" + urllib.parse.urlencode(
        {"client_id": client_id, "response_type": "code", "redirect_uri": redirect_uri, "scope": SCOPES, "state": state}
    )

    try:
        server = http.server.HTTPServer(("127.0.0.1", args.port), Callback)
    except OSError as exc:
        sys.exit(f"Cannot listen on {redirect_uri} ({exc}). Pass --port N and register that redirect URI instead.")
    print(f"Approve access on this page:\n\n  {url}\n")
    open_browser(url)
    query = wait_for_redirect(server)
    server.server_close()

    if query.get("state") != [state] or "code" not in query:
        sys.exit(f"Authorization failed: {query.get('error', ['no matching code came back'])[0]}")
    try:
        tokens = token_request(
            client_id, client_secret, grant_type="authorization_code", code=query["code"][0], redirect_uri=redirect_uri
        )
        track = latest_track(tokens["access_token"])
    except Exception as exc:  # noqa: BLE001 - report and stop before saving anything
        sys.exit(f"Spotify rejected the request: {exc}")
    print("Authorized. Latest track: " + (f"{track['name']} by {track['artist']}" if track else "none yet"))

    for name, value in zip(ENV, (client_id, client_secret, tokens["refresh_token"])):
        subprocess.run(["gh", "secret", "set", name, "--repo", args.repo], input=value, text=True, check=True)
    print(f"\nNext: gh workflow run now-playing.yml -R {args.repo}")


if __name__ == "__main__":
    main()
