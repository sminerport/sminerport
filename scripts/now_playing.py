#!/usr/bin/env python3
"""Render a "now playing / recently played" card from Spotify as a static SVG.

Run by .github/workflows/now-playing.yml, which publishes the result to the
`output` branch so the profile README can embed it without any live server.

    SPOTIFY_CLIENT_ID=... SPOTIFY_CLIENT_SECRET=... SPOTIFY_REFRESH_TOKEN=... \\
        python3 scripts/now_playing.py --out dist/now-playing.svg
    python3 scripts/now_playing.py --sample --out /tmp/sample.svg   # render without hitting the API

scripts/spotify_auth.py creates the refresh token. Spotify expires it after six
months; when a run fails with `invalid_grant`, run that script again.
"""

import argparse
import base64
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape

TOKEN_URL = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"
ENV = ("SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET", "SPOTIFY_REFRESH_TOKEN")
USER_AGENT = "sminerport-profile-now-playing/1.0 (+https://github.com/sminerport/sminerport)"

# Card geometry (CSS pixels).
WIDTH, HEIGHT = 480, 132
PAD = 16
ART = HEIGHT - 2 * PAD
TEXT_X = PAD + ART + PAD
TEXT_W = WIDTH - TEXT_X - PAD

BG, FG, MUTED, ACCENT, RULE = "#212121", "#ffffff", "#b3b3b3", "#1db954", "#333333"
FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"


class Unavailable(Exception):
    """Spotify could not be reached or is overloaded; the next run may well succeed."""


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def spotify(url, headers, data=None, attempts=3):
    """Call Spotify and return (status, parsed JSON or None for an empty body).

    Outages and rate limits are retried, then raised as Unavailable. Other error
    statuses are returned for the caller to explain.
    """
    req = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT, **headers})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                status, body = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, body = exc.code, exc.read()
        except (OSError, http.client.HTTPException) as exc:  # DNS, refused, reset, timed out
            status, body = None, str(exc).encode()
        if status is not None and status != 429 and status < 500:
            try:
                return status, json.loads(body) if body.strip() else None
            except ValueError:
                return status, {"error": body[:200].decode("utf-8", "replace")}
        if attempt < attempts:
            time.sleep(2 * attempt)
    reason = f"HTTP {status}" if status else body.decode("utf-8", "replace")
    raise Unavailable(f"{url.split('?')[0]}: {reason}")


def token_request(client_id, client_secret, **form):
    """POST a grant to Spotify's token endpoint and return the parsed response."""
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode("ascii")
    status, data = spotify(
        TOKEN_URL,
        {"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
        data=urllib.parse.urlencode(form).encode(),
    )
    if status != 200:
        data = data or {}
        hint = (
            " The refresh token has expired or been revoked: run scripts/spotify_auth.py again."
            if data.get("error") == "invalid_grant" and form.get("grant_type") == "refresh_token"
            else ""
        )
        raise RuntimeError(
            f"Spotify token request failed (HTTP {status}): "
            f"{data.get('error')}: {data.get('error_description')}.{hint}"
        )
    return data


def api_get(path, token):
    """GET a Web API path; None when Spotify has nothing to report (204)."""
    status, data = spotify(f"{API}{path}", {"Authorization": f"Bearer {token}"})
    if status not in (200, 204):
        error = (data or {}).get("error")
        message = error.get("message") if isinstance(error, dict) else error
        raise RuntimeError(f"Spotify GET {path.split('?')[0]} failed (HTTP {status}): {message}")
    return data


def pick_art(images):
    """Smallest cover that stays sharp at 2x; Spotify offers 640, 300 and 64 px."""
    sized = sorted((i for i in images if i.get("url")), key=lambda i: i.get("width") or 0)
    for img in sized:
        if (img.get("width") or 0) >= 2 * ART:
            return img["url"]
    return sized[-1]["url"] if sized else ""


def track_dict(item, now_playing):
    album = item.get("album") or {}
    return {
        "name": item.get("name", ""),
        "artist": ", ".join(a.get("name", "") for a in item.get("artists") or []),
        "album": album.get("name", ""),
        "url": (item.get("external_urls") or {}).get("spotify", ""),
        "now_playing": now_playing,
        "art_url": pick_art(album.get("images") or []),
    }


def latest_track(token):
    """Return the track playing now, else the last one played, as a dict; None without history."""
    current = api_get("/me/player/currently-playing", token) or {}
    item = current.get("item")  # null for podcasts and ads; a paused track still counts
    if item and item.get("type", "track") == "track":
        return track_dict(item, now_playing=bool(current.get("is_playing")))
    recent = api_get("/me/player/recently-played?limit=1", token) or {}
    items = recent.get("items") or []
    return track_dict(items[0]["track"], now_playing=False) if items else None


def art_data_uri(url):
    """Download album art and return it as a data: URI, or None on any failure."""
    if not url:
        return None
    try:
        raw = fetch(url)
    except Exception as exc:  # noqa: BLE001 - artwork is optional
        print(f"warning: could not fetch artwork: {exc}", file=sys.stderr)
        return None
    if raw.startswith(b"\x89PNG"):
        mime = "image/png"
    elif raw.startswith(b"\xff\xd8"):
        mime = "image/jpeg"
    elif raw.startswith(b"GIF8"):
        mime = "image/gif"
    elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        return None
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def clip(text, max_chars):
    text = " ".join(text.split())
    return text if len(text) <= max_chars else text[: max_chars - 1].rstrip() + "…"


def equalizer(now_playing, x, y, width, bar_w=3, gap=3, height=22):
    """Rows of bars under the text. Animated while something is playing, idle otherwise."""
    bars = []
    count = width // (bar_w + gap)
    for i in range(count):
        bx = x + i * (bar_w + gap)
        # Deterministic variety so the card looks lively without being noisy.
        duration = 600 + (i * 137) % 700
        delay = (i * 89) % 500
        style = f"animation-duration:{duration}ms;animation-delay:-{delay}ms" if now_playing else ""
        bars.append(
            f'<rect class="bar" x="{bx}" y="{y}" width="{bar_w}" height="{height}" rx="1.5" style="{style}"/>'
        )
    return "\n    ".join(bars)


def render(track):
    """Build the SVG for a track dict (see latest_track), or an empty state when None."""
    now_playing = bool(track and track["now_playing"])
    if track:
        status = "NOW PLAYING" if now_playing else "RECENTLY PLAYED"
        title = clip(track["name"], 34)
        subtitle = clip(track["artist"] + (f" · {track['album']}" if track["album"] else ""), 44)
        art = art_data_uri(track["art_url"])
    else:
        status, title, subtitle, art = "RECENTLY PLAYED", "Nothing played yet", "Check back soon", None

    if art:
        art_svg = f'<image href="{art}" x="{PAD}" y="{PAD}" width="{ART}" height="{ART}" clip-path="url(#art)" preserveAspectRatio="xMidYMid slice"/>'
    else:
        # Simple note glyph on a muted tile when there is no artwork.
        cx, cy = PAD + ART / 2, PAD + ART / 2
        art_svg = (
            f'<rect x="{PAD}" y="{PAD}" width="{ART}" height="{ART}" rx="8" fill="{RULE}"/>'
            f'<text x="{cx}" y="{cy + 14}" text-anchor="middle" font-size="40" fill="{MUTED}" font-family="{FONT}">♪</text>'
        )

    dot = (
        f'<circle class="dot" cx="{TEXT_X + 5}" cy="{PAD + 7}" r="4" fill="{ACCENT}"/>'
        if now_playing
        else f'<circle cx="{TEXT_X + 5}" cy="{PAD + 7}" r="4" fill="{MUTED}"/>'
    )
    eq_y = HEIGHT - PAD - 22
    bars_css = (
        f".bar{{fill:{ACCENT};transform-box:fill-box;transform-origin:bottom;"
        f"animation:eq 800ms ease-in-out infinite alternate}}"
        f"@keyframes eq{{from{{transform:scaleY(.15)}}to{{transform:scaleY(1)}}}}"
        f".dot{{animation:pulse 1.6s ease-in-out infinite}}"
        f"@keyframes pulse{{0%,100%{{opacity:1}}50%{{opacity:.35}}}}"
        if now_playing
        else f".bar{{fill:{RULE};transform-box:fill-box;transform-origin:bottom;transform:scaleY(.25)}}"
    )

    return f"""<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="{WIDTH}" height="{HEIGHT}" viewBox="0 0 {WIDTH} {HEIGHT}" role="img" aria-label="{escape(status.title())}: {escape(title)} by {escape(subtitle)}">
  <title>{escape(status.title())}: {escape(title)} — {escape(subtitle)}</title>
  <style>
    text{{font-family:{FONT}}}
    {bars_css}
  </style>
  <defs>
    <clipPath id="art"><rect x="{PAD}" y="{PAD}" width="{ART}" height="{ART}" rx="8"/></clipPath>
  </defs>
  <rect width="{WIDTH}" height="{HEIGHT}" rx="12" fill="{BG}"/>
  {art_svg}
  {dot}
  <text x="{TEXT_X + 16}" y="{PAD + 11}" font-size="11" font-weight="600" letter-spacing="1.5" fill="{MUTED}">{escape(status)}</text>
  <text x="{TEXT_X}" y="{PAD + 38}" font-size="18" font-weight="700" fill="{FG}">{escape(title)}</text>
  <text x="{TEXT_X}" y="{PAD + 58}" font-size="13" fill="{MUTED}">{escape(subtitle)}</text>
  <g>
    {equalizer(now_playing, TEXT_X, eq_y, TEXT_W - 50)}
  </g>
  <text x="{WIDTH - PAD}" y="{HEIGHT - PAD - 4}" text-anchor="end" font-size="10" fill="{MUTED}" opacity="0.8">Spotify</text>
</svg>
"""


SAMPLE = {
    "name": "Say Hello 2 Heaven - 25th Anniversary Mix",
    "artist": "Temple of the Dog",
    "album": "Temple of the Dog",
    "url": "",
    "now_playing": True,
    "art_url": "",
}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, help="where to write the SVG")
    ap.add_argument("--sample", action="store_true", help="render built-in sample data instead of calling Spotify")
    ap.add_argument("--idle", action="store_true", help="with --sample: render the 'recently played' state")
    args = ap.parse_args()

    if args.sample:
        track = dict(SAMPLE, now_playing=not args.idle)
    else:
        missing = [name for name in ENV if not os.environ.get(name)]
        if missing:
            sys.exit(f"::error::{', '.join(missing)} not set; run scripts/spotify_auth.py")
        client_id, client_secret, refresh_token = (os.environ[name] for name in ENV)
        try:
            tokens = token_request(client_id, client_secret, grant_type="refresh_token", refresh_token=refresh_token)
            track = latest_track(tokens["access_token"])
        except Unavailable as exc:
            # Not worth a failed run: write nothing so the workflow keeps the published card.
            print(f"::warning::Spotify unavailable ({exc}); keeping the current card")
            return
        except RuntimeError as exc:
            sys.exit(f"::error::{exc}")
        print(f"latest track: {json.dumps(track)}")

    svg = render(track)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write(svg)
    print(f"wrote {args.out} ({len(svg)} bytes)")


if __name__ == "__main__":
    main()
