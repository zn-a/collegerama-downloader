#!/usr/bin/env python3
"""Download your Collegerama lectures and rebuild the web player layout.

Needs: Python 3.9+, `pip install requests playwright`, Microsoft Edge, ffmpeg on PATH.
Usage:  python collegerama.py <lecture or course URL> [...]
An Edge window opens for your NetID login when a new token is needed.
"""
import base64
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
import requests

HERE = Path(__file__).resolve().parent
PORTAL = "https://collegeramavideoportal.tudelft.nl/api/v1"
MEDIASITE = "https://collegerama.tudelft.nl/Mediasite"

# Layout from the web player (smartzoom regions): (x, y, width, height)
CANVAS = (1920, 1080)
SLIDES = (0, 135, 1440, 810)
CAMERA = (1440, 405, 480, 270)


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "warning", "-stats", "-y",
                    *map(str, args)], check=True)


READ_TOKEN = """() => {
  for (const store of [sessionStorage, localStorage])
    for (const [key, value] of Object.entries(store))
      if (key.startsWith('oidc.user:')) {
        const user = JSON.parse(value);
        if (user.expires_at > Date.now() / 1000 + 300) return user.access_token;
      }
  return null;
}"""


def still_valid(token):
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))["exp"] > time.time() + 300
    except (IndexError, KeyError, ValueError):
        return False


def get_token(url):
    """Reuse token.txt while it is valid, otherwise log in through an Edge window."""
    cache = HERE / "token.txt"
    if cache.exists():
        token = cache.read_text(encoding="utf-8-sig").strip().strip("\"'")
        if still_valid(token):
            return token
    from playwright.sync_api import Error, sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch_persistent_context(
            str(HERE / "browser-profile"), channel="msedge", headless=False)
        page = browser.pages[0] if browser.pages else browser.new_page()
        page.goto(url)
        print("Log in with your NetID in the Edge window (click Log in if needed)...")
        deadline = time.time() + 300
        while time.time() < deadline:
            try:
                if page.url.startswith("https://collegeramavideoportal.tudelft.nl/"):
                    token = page.evaluate(READ_TOKEN)
                    if token:
                        cache.write_text(token, encoding="utf-8")
                        browser.close()
                        return token
                page.wait_for_timeout(1000)
            except Error:  # page was navigating, or the window was closed
                if not browser.pages:
                    break
                page = browser.pages[-1]
                time.sleep(1)
    sys.exit("Login was not completed")


def output_name(url, title):
    """Course code (if the title lacks it) + title + academic year from the URL."""
    name = re.sub(r'[<>:"/\\|?*]+', "_", title).strip()
    course = re.search(r"/catalogue/([^/?]+)/", url)
    if course and course[1].lower() not in name.lower():
        name = f"{course[1].upper()}_{name}"
    year = re.search(r"academicYear=(\d{4}-\d{4})", url)
    return f"{name}_{year[1]}" if year else name


def course_lectures(s, url, token):
    """Turn a course URL into lecture URLs; a lecture URL is returned unchanged."""
    if re.search(r"(?:presentation|Play)/", url):
        return [url]
    m = re.search(r"/catalogue/([^/?#]+)", url)
    if not m:
        sys.exit(f"Not a lecture or course URL: {url}")
    course = m[1]

    def get(path):
        r = s.get(f"{PORTAL}/nodes/{path}", headers={"Authorization": f"Bearer {token}"},
                  timeout=30)
        if r.status_code in (401, 403):
            sys.exit(
                f"Access refused for {path}. If this persists, delete token.txt")
        r.raise_for_status()
        return r.json()

    # ?academicYear=... selects one year; without it, take every year
    year = re.search(r"academicYear=([^&#]+)", url)
    if year:
        folders = [year[1]]
    else:
        folders = [c["slug"]
                   for c in get(f"{course}/").get("children") or []] + [course]

    lectures = {}
    for folder in folders:
        query = f"?academicYear={folder}" if folder != course else ""
        for p in get(f"{folder}/presentations/").get("value") or []:
            lectures.setdefault(
                p["Id"], f"{url.split('/catalogue/')[0]}/catalogue/{course}/presentation/{p['Id']}{query}")
    print(f"{course}: found {len(lectures)} lectures")
    return list(lectures.values())


def output_folder(url):
    """lectures/COURSE_YEAR, built from the lecture URL."""
    course = re.search(r"/catalogue/([^/?#]+)", url)
    if not course:
        return HERE / "lectures"
    year = re.search(r"academicYear=(\d{4}-\d{4})", url)
    name = course[1].upper() + (f"_{year[1]}" if year else "")
    return HERE / "lectures" / name


def player_options(s, pid, token):
    r = s.post(f"{PORTAL}/authorization-tickets/", json={"presentationId": pid},
               headers={"Authorization": f"Bearer {token}"}, timeout=30)
    if r.status_code in (401, 403):
        (HERE / "token.txt").unlink(missing_ok=True)
        sys.exit("Token rejected: run the command again to log in")
    r.raise_for_status()
    body = {"getPlayerOptionsRequest": {
        "ResourceId": pid, "QueryString": f"?authTicket={r.json()['TicketId']}",
        "UseScreenReader": False, "UrlReferrer": ""}}
    r = s.post(f"{MEDIASITE}/PlayerService/PlayerService.svc/json/GetPlayerOptions",
               json=body, timeout=30)
    r.raise_for_status()
    pres = r.json()["d"].get("Presentation")
    if not pres:
        sys.exit(f"No presentation returned: {r.json()['d']}")
    return pres


def candidate_urls(stream):
    """Streaming manifests first; a bare .mp4 address is rejected by the CDN."""
    listed = [u["Location"] for u in stream["VideoUrls"]]
    manifests = [u for u in listed if re.search(
        r"m3u8|\.mpd|mpd-time|manifest", u, re.I)]
    built = []
    for u in listed:
        parts = urlsplit(u)
        if parts.path.lower().endswith(".mp4") and "/MediasiteDeliver/" in parts.path:
            for fmt in ("m3u8-aapl", "mpd-time-csf"):
                built.append(urlunsplit(parts._replace(
                    path=f"{parts.path}/manifest(format={fmt})")))
    manifests.sort(key=lambda u: "m3u8" not in u.lower())
    return list(dict.fromkeys(manifests + built + listed))


def download_video(stream, out):
    if out.exists():
        return out
    tmp = out.with_suffix(".part.mp4")
    for url in candidate_urls(stream):
        print(f"Trying {url.split('?')[0]}")
        hls = "m3u8" in url.lower()
        variants = [["-allowed_extensions", "ALL", "-extension_picky", "0"],
                    ["-allowed_extensions", "ALL"]] if hls else [[]]
        for extra in variants:
            try:
                ffmpeg(*extra, "-i", url, "-c", "copy", tmp)
            except subprocess.CalledProcessError:
                continue
            tmp.replace(out)
            return out
    sys.exit(
        "All video addresses failed: send the output above with playbackTicket values removed")


def download_slides(s, stream, duration_ms, folder):
    """Fetch slide images and write an ffmpeg concat list with their timings."""
    folder.mkdir(exist_ok=True)
    slides = sorted(stream["Slides"], key=lambda x: x["Time"])
    ticket = stream.get("SlidePlaybackTicketId")
    template = stream["SlideImageFileNameTemplate"]
    lines = []
    if slides[0]["Time"] > 0:  # black until the first slide appears
        ffmpeg("-f", "lavfi", "-i", f"color=black:s={SLIDES[2]}x{SLIDES[3]}",
               "-vf", "format=yuvj420p", "-frames:v", "1", folder / "blank.jpg")
        lines += ["file 'blank.jpg'",
                  f"duration {slides[0]['Time'] / 1000:.3f}"]
    for i, slide in enumerate(slides):
        name = re.sub(r"\{0:D(\d+)\}",
                      lambda m: str(slide.get("Number", i + 1)).zfill(int(m[1])), template)
        path = folder / name
        if not path.exists():
            r = s.get(stream["SlideBaseUrl"] + name,
                      params={"playbackticket": ticket} if ticket else None, timeout=60)
            r.raise_for_status()
            if not r.headers.get("content-type", "").startswith("image"):
                sys.exit(f"Slide request did not return an image: {r.url}")
            path.write_bytes(r.content)
        # Same size and pixel format for every frame, or ffmpeg rebuilds the filter graph
        norm = folder / f"norm_{name}"
        if not norm.exists():
            ffmpeg("-i", path, "-vf", f"{fit(SLIDES)},format=yuvj420p",
                   "-frames:v", "1", "-q:v", "2", norm)
        name = norm.name
        end = slides[i + 1]["Time"] if i + 1 < len(slides) else duration_ms
        lines += [f"file '{name}'",
                  f"duration {max(end - slide['Time'], 40) / 1000:.3f}"]
    # concat demuxer needs the last file repeated
    lines.append(f"file '{name}'")
    listing = folder / "slides.txt"
    listing.write_text("\n".join(lines), encoding="utf-8")
    return listing


def fit(box):
    w, h = box[2], box[3]
    return (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1")


def merge(left_args, camera, out, seconds):
    inputs = [*left_args, "-i", camera]
    graph = (f"color=black:s={CANVAS[0]}x{CANVAS[1]}:r=25[bg];"
             f"[0:v]fps=25,{fit(SLIDES)}[s];[1:v]fps=25,{fit(CAMERA)}[c];"
             f"[bg][s]overlay={SLIDES[0]}:{SLIDES[1]}[a];"
             f"[a][c]overlay={CAMERA[0]}:{CAMERA[1]}[v]")
    banner = HERE / "banner.png"
    label = "[v]"
    if banner.exists():
        inputs += ["-i", banner]
        graph += ";[v][2:v]overlay=(W-w)/2:10[vb]"
        label = "[vb]"
    ffmpeg(*inputs, "-filter_complex", graph, "-map", label, "-map", "1:a:0",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
           "-c:a", "copy", "-t", f"{seconds:.3f}", "-movflags", "+faststart", out)


def process(s, url, token):
    m = re.search(r"(?:presentation|Play)/([0-9a-fA-F]{32,34})", url)
    if not m:
        sys.exit(f"Not a lecture URL: {url}")
    pid = m[1]
    pres = player_options(s, pid, token)
    work = HERE / "work" / pid
    work.mkdir(parents=True, exist_ok=True)
    out = output_folder(
        url) / f"{output_name(url, pres.get('Title') or pid)}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    old = HERE / "lectures" / out.name  # downloaded before course folders existed
    if old != out and old.exists() and not out.exists():
        old.replace(out)
    if out.exists():
        return print(f"Skipping, already done: {out.name}")

    videos = [x for x in pres["Streams"] if x.get("VideoUrls")]
    if not videos:
        sys.exit("No video streams found")
    videos.sort(key=lambda x: (
        not x.get("PlaybackAudioSource"), x.get("StreamType", 99)))
    camera = download_video(videos[0], work / "camera.mp4")
    seconds = pres["Duration"] / 1000

    slide_stream = next((x for x in pres["Streams"] if x.get("Slides")), None)
    if len(videos) > 1:      # screen was recorded as real video
        left = ["-i", download_video(videos[1], work / "screen.mp4")]
    elif slide_stream:       # screen is a series of timed images
        listing = download_slides(
            s, slide_stream, pres["Duration"], work / "slides")
        left = ["-f", "concat", "-safe", "0", "-i", listing]
    else:                    # camera only
        return camera.replace(out)
    partial = work / "merged.mp4"
    merge(left, camera, partial, seconds)
    partial.replace(out)
    print(f"Saved {out}")


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    failed = []
    with requests.Session() as s:
        for given in sys.argv[1:]:
            lectures = course_lectures(s, given, get_token(given))
            for i, url in enumerate(lectures, 1):
                print(f"[{i}/{len(lectures)}] {url}")
                # renewed here if it expired during a long batch
                token = get_token(url)
                try:
                    process(s, url, token)
                except (Exception, SystemExit) as error:  # carry on with the next one
                    print(f"Failed: {error}")
                    failed.append(url)
    if failed:
        sys.exit("These lectures failed:\n" + "\n".join(failed))


if __name__ == "__main__":
    main()
