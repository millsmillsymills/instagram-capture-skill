"""Capture a public Instagram post or reel through its logged-out embed page.

Reads https://www.instagram.com/p/<shortcode>/embed/captioned/ without cookies
or a browser User-Agent, saves the HTML and the extracted caption with their
SHA-256 hashes, and prints a JSON report with one record per post.
--media also saves the image or video the embed points at. --transcribe also
writes a machine transcript of a video's speech, using macOS 26's
SpeechTranscriber through transcribe_speech.swift. --screen-text also
writes the text visible in an image or in a video's frames, sampled once a
second, using the Vision framework through read_screen_text.swift.
Both run on-device. The embed is an undocumented page: a capture is never
`complete`, and one with neither caption nor media is `unavailable`, not
empty. Exit 0 only if every post yielded a caption and no media download or
requested reading failed; 1 otherwise; 2 for an invalid URL or a failed request
for the embed page. Capturing a post again replaces the files of its earlier
capture.
"""

import argparse
import hashlib
import http.client
import json
import math
import platform
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

DEFAULT_OUT = Path("instagram-captures")
HOSTS = {"instagram.com", "www.instagram.com"}
MEDIA_HOST_SUFFIX = ".cdninstagram.com"
SHORTCODE = re.compile(
    r"^/(?:[A-Za-z0-9._]+/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]{5,40})"
    r"/?(?:embed(?:/captioned)?/?)?$"
)
CAROUSEL = re.compile(r'"isSidecar"\s*:\s*true')
OUTPUT_NAMES = (
    "embed.html",
    "caption.txt",
    "media.mp4",
    "media.jpg",
    "transcript.txt",
    "screen-text.txt",
    "record.json",
)
CONTEXT = re.compile(r'"contextJSON":"((?:[^"\\]|\\.)*)"')
# A browser User-Agent without matching Sec-Fetch-* headers is served an empty
# JavaScript shell instead of the rendered embed, so identify as a plain client.
USER_AGENT = "instagram-capture-skill"
HTML_LIMIT = 5 * 1024 * 1024
MEDIA_LIMIT = 300 * 1024 * 1024
TIMEOUT = 30
DOWNLOAD_SECONDS = 600
CHUNK = 1 << 16
UNAVAILABLE = "embed returned neither caption nor media"
HOSTNAME = re.compile(r"[a-z0-9.-]+")
REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
MAX_REDIRECTS = 3
NO_MEDIA = "the embed exposed no image or video to read"
HELPER = Path(__file__).with_name("transcribe_speech.swift")
AFCONVERT = "/usr/bin/afconvert"
SWIFT = "/usr/bin/swift"
SPEECH_LOCALE = "en-US"
READER = Path(__file__).with_name("read_screen_text.swift")
FRAME_INTERVAL_SECONDS = 1
SPEECH_OUTCOMES = {
    "saved": "machine transcript saved, not checked against the video",
    "no-speech": "no speech was recognized",
}
SCREEN_OUTCOMES = {
    "saved": "machine-read text saved, not checked against the source",
    "no-text": "no text was recognized",
}
TOOL_TIMEOUT = 600


class FetchError(Exception):
    """A request failed, was redirected off the expected host, or was too large."""


class ToolError(Exception):
    """A local macOS tool could not run to completion or returned unusable output."""


def shortcode(url):
    """Return the post shortcode from a post, reel or tv URL, ignoring its query."""
    parts = urlsplit(url.strip())
    if parts.scheme != "https" or parts.hostname not in HOSTS:
        raise ValueError(f"not an https instagram.com URL: {url!r}")
    match = SHORTCODE.match(parts.path)
    if not match:
        raise ValueError(f"no post shortcode in path {parts.path!r}; expected /p/, /reel/ or /tv/")
    return match.group(1)


class CaptionParser(HTMLParser):
    """Collect the account name, caption text and outbound links of an embed."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.state = "before"
        self.in_username = False
        self.account = None
        self.text = []
        self.links = []
        self.image_url = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "img" and "EmbeddedMediaImage" in classes and not self.image_url:
            self.image_url = attrs.get("src")
        if self.state == "before" and tag == "div" and "Caption" in classes:
            self.state = "in"
        elif self.state == "in":
            self.caption_tag(tag, attrs, classes)

    def caption_tag(self, tag, attrs, classes):
        if tag == "div":
            self.state = "done"
        elif tag == "br":
            self.text.append("\n")
        elif tag == "a" and "CaptionUsername" in classes:
            self.in_username = True
        elif tag == "a":
            href = attrs.get("href") or ""
            if href.startswith(("http://", "https://")) and href not in self.links:
                self.links.append(href)

    def handle_endtag(self, tag):
        if self.state != "in":
            return
        if tag == "a":
            self.in_username = False
        elif tag == "div":
            self.state = "done"

    def handle_data(self, data):
        if self.state != "in":
            return
        if self.in_username:
            self.account = (self.account or "") + data
        else:
            self.text.append(data)


def video_details(text):
    """Return (video_url, duration_seconds) from the embed's JSON, or (None, None)."""
    match = CONTEXT.search(text)
    if not match:
        return None, None
    try:
        context = json.loads(json.loads(f'"{match.group(1)}"'))
        media = context["gql_data"]["shortcode_media"]
    except (ValueError, KeyError, TypeError):
        return None, None
    if not isinstance(media, dict):
        return None, None
    url, duration = media.get("video_url"), media.get("video_duration")
    timed = isinstance(duration, (int, float)) and not isinstance(duration, bool)
    return (url if isinstance(url, str) else None), (duration if timed else None)


def parse_embed(text):
    """Extract what a rendered embed exposes; absent parts stay None, never ''."""
    parser = CaptionParser()
    parser.feed(text)
    parser.close()
    caption = "".join(parser.text).strip() if parser.state != "before" else None
    video_url, duration = video_details(text)
    return {
        "account": (parser.account or "").strip() or None,
        "caption": caption or None,
        "links": parser.links,
        "image_url": parser.image_url or None,
        "video_url": video_url or None,
        "video_duration_seconds": duration,
        "is_carousel": bool(CAROUSEL.search(text)),
    }


def check_address(url, allowed_host):
    """Raise FetchError unless url is plain https on the default port of an allowed host."""
    try:
        parts = urlsplit(url)
        plain = parts.scheme == "https" and parts.port in (None, 443) and parts.username is None
    except ValueError as error:
        raise FetchError(f"refused malformed address {url!r}: {error}") from error
    host = parts.hostname or ""
    if not plain or not HOSTNAME.fullmatch(host) or not allowed_host(host):
        raise FetchError(f"refused address outside the expected hosts: {url!r}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Surface a redirect as an HTTPError, so its target is checked and its body is not read."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_url(request):
    """Open one request without cookies and without following a redirect."""
    return urllib.request.build_opener(NoRedirect).open(request, timeout=TIMEOUT)


def read_body(response, size):
    """Read up to size bytes, giving up when the whole download outlasts DOWNLOAD_SECONDS."""
    deadline = time.monotonic() + DOWNLOAD_SECONDS
    chunks, held = [], 0
    while held < size:
        if time.monotonic() > deadline:
            raise TimeoutError(f"download took longer than {DOWNLOAD_SECONDS} s")
        chunk = response.read(min(CHUNK, size - held))
        if not chunk:
            break
        chunks.append(chunk)
        held += len(chunk)
    return b"".join(chunks)


def read_response(url, limit):
    """Make one GET; return (body, None), or (None, target) when the answer is a redirect."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with open_url(request) as response:
            body = read_body(response, limit + 1)
            declared = response.headers.get("Content-Length", "")
    except urllib.error.HTTPError as error:
        target = error.headers.get("Location") if error.code in REDIRECT_CODES else None
        error.close()
        if not target:
            raise FetchError(f"GET {url} failed: {error}") from error
        return None, urljoin(url, target)
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as error:
        raise FetchError(f"GET {url} failed: {error}") from error
    if len(body) > limit:
        raise FetchError(f"{url} exceeded the {limit}-byte limit")
    if declared.isdigit() and len(body) < int(declared):
        raise FetchError(f"GET {url} ended after {len(body)} of {declared} bytes")
    return body, None


def fetch(url, limit, allowed_host):
    """GET url without cookies; check every hop's address and refuse oversize bodies."""
    for _ in range(MAX_REDIRECTS + 1):
        check_address(url, allowed_host)
        body, url = read_response(url, limit)
        if body is not None:
            return body
    raise FetchError(f"gave up after {MAX_REDIRECTS} redirects, the last to {url}")


def is_media_host(host):
    return host.endswith(MEDIA_HOST_SUFFIX)


def display(path):
    """Report a path relative to the working directory when it is inside it."""
    try:
        return path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return str(path)


def save(path, data):
    path.write_bytes(data)
    return {"locator": display(path), "sha256": hashlib.sha256(data).hexdigest()}


def save_media(parsed, directory):
    """Download the post's video, or its image when there is no video."""
    url, name = parsed["video_url"], "media.mp4"
    if not url:
        url, name = parsed["image_url"], "media.jpg"
    if not url:
        return None
    return save(directory / name, fetch(url, MEDIA_LIMIT, is_media_host))


def run_tool(command):
    """Run a local macOS tool and return its stdout, or raise with the end of its stderr."""
    if sys.platform != "darwin":
        raise ToolError(f"{Path(command[0]).name} needs macOS 26 or later")
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=TOOL_TIMEOUT, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ToolError(f"{command[0]} did not run: {error}") from error
    if done.returncode != 0:
        detail = done.stderr.strip().splitlines()[-1:] or ["no error output"]
        raise ToolError(f"{command[0]} exited {done.returncode}: {detail[0]}")
    return done.stdout


def transcribe(video):
    """Return the recognized speech in a saved video; '' when none was recognized."""
    with tempfile.TemporaryDirectory() as scratch:
        audio = Path(scratch) / "audio.wav"
        run_tool(
            [
                AFCONVERT,
                "-f",
                "WAVE",
                "-d",
                "LEI16@16000",
                "-c",
                "1",
                str(video.resolve()),
                str(audio),
            ]
        )
        return run_tool([SWIFT, str(HELPER), str(audio), SPEECH_LOCALE]).strip()


def save_transcript(video, directory):
    """Transcribe a saved video and report the outcome as saved, no-speech or failed."""
    try:
        text = transcribe(video)
    except ToolError as error:
        return {"status": "failed", "reason": str(error)}
    if not text:
        return {"status": "no-speech"}
    return {
        "status": "saved",
        **save(directory / "transcript.txt", (text + "\n").encode()),
        "tool_and_version": f"macOS {platform.mac_ver()[0]} SpeechTranscriber, {SPEECH_LOCALE}",
        "command_or_method": "audio converted to 16 kHz mono WAV with afconvert, "
        "then recognized on-device",
    }


def read_frames(media):
    """Return [(seconds or None, [lines])] for a saved video's frames or a saved image."""
    output = run_tool([SWIFT, str(READER), str(media.resolve()), str(FRAME_INTERVAL_SECONDS)])
    try:
        rows = [json.loads(line) for line in output.splitlines() if line.strip()]
        return [(frame_time(row["t"]), [str(text) for text in row["lines"]]) for row in rows]
    except (ValueError, KeyError, TypeError) as error:
        raise ToolError(f"{READER.name} printed unreadable output: {error}") from error


def frame_time(value):
    """Return a frame's time in seconds, or None for a still image."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"frame time {value!r} is not a number")
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"frame time {value!r} is out of range")
    return value


def first_appearances(frames):
    """List each distinct line once, under the time of the first frame that showed it."""
    seen, blocks = set(), []
    for seconds, lines in frames:
        shown = dict.fromkeys(line.strip() for line in lines)
        fresh = [line for line in shown if line and line not in seen]
        seen.update(fresh)
        if not fresh:
            continue
        if seconds is not None:
            fresh.insert(0, f"[{int(seconds) // 60}:{int(seconds) % 60:02d}]")
        blocks.append("\n".join(fresh))
    return "\n\n".join(blocks)


def save_screen_text(media, directory):
    """Read a saved image or video's visible text; report saved, no-text or failed."""
    try:
        frames = read_frames(media)
    except ToolError as error:
        return {"status": "failed", "reason": str(error)}
    text = first_appearances(frames)
    if not text:
        return {"status": "no-text"}
    sampling = (
        "one image"
        if frames[0][0] is None
        else f"{len(frames)} frames sampled every {FRAME_INTERVAL_SECONDS} s"
    )
    return {
        "status": "saved",
        **save(directory / "screen-text.txt", (text + "\n").encode()),
        "tool_and_version": f"macOS {platform.mac_ver()[0]} Vision VNRecognizeTextRequest",
        "command_or_method": f"{sampling}, recognized on-device; each distinct line is "
        "listed once, at its first appearance",
    }


def outcome(result, wording, untouched):
    """Describe one reading for the omissions list."""
    if not result:
        return untouched
    if result["status"] == "failed":
        return f"failed ({result['reason']})"
    return wording[result["status"]]


def media_omissions(parsed, readings):
    """Say how far the post's image or video was read."""
    video = bool(parsed["video_url"])
    if not readings["media"]:
        kind = "video frames and spoken audio" if video else "text inside the image"
        failure = readings["media_error"]
        return [f"{kind}: not retrieved" + (f" ({failure})" if failure else "")]
    on_screen = outcome(readings["screen_text"], SCREEN_OUTCOMES, "saved but not read")
    if not video:
        return [f"text inside the image: {on_screen}"]
    if not readings["transcript"] and not readings["screen_text"]:
        return ["video frames and spoken audio: saved but not transcribed"]
    speech = outcome(readings["transcript"], SPEECH_OUTCOMES, "saved but not transcribed")
    return [f"spoken audio: {speech}", f"on-screen text: {on_screen}"]


def omissions(parsed, readings):
    """Name what this capture did not read, so a reviewer cannot assume it."""
    missing = [
        *media_omissions(parsed, readings),
        "publication date is not in the embed",
        "comments were not captured",
    ]
    if parsed["is_carousel"]:
        missing.append("carousel slides after the first were not captured")
    if not parsed["caption"]:
        missing.append("no caption block was found")
    return missing


def unread(parsed, want, reason):
    """Mark each requested reading as failed because there was no media to read."""
    failed = {"status": "failed", "reason": reason}
    video_or_unknown = bool(parsed["video_url"]) or not parsed["image_url"]
    return {
        "transcript": failed if "transcript" in want and video_or_unknown else None,
        "screen_text": failed if "screen_text" in want else None,
    }


def read_media(parsed, directory, want):
    """Save and read the post's media as far as `want` asks; unrequested parts stay None."""
    readings = {"media": None, "media_error": None, "transcript": None, "screen_text": None}
    if not want:
        return readings
    try:
        readings["media"] = save_media(parsed, directory)
    except FetchError as error:
        readings["media_error"] = str(error)
    if not readings["media"]:
        reason = readings["media_error"] or NO_MEDIA
        return {**readings, **unread(parsed, want, reason)}
    path = directory / ("media.mp4" if parsed["video_url"] else "media.jpg")
    if "transcript" in want and parsed["video_url"]:
        readings["transcript"] = save_transcript(path, directory)
    if "screen_text" in want:
        readings["screen_text"] = save_screen_text(path, directory)
    return readings


def refuse_other_post(directory, canonical):
    """Raise ValueError when directory is a link or holds a post whose shortcode differs in case."""
    if directory.is_symlink():
        raise ValueError(f"{display(directory)} is a symbolic link; refusing to write through it")
    try:
        held = json.loads((directory / "record.json").read_text()).get("canonical_url")
    except (OSError, ValueError, AttributeError):
        return
    if held and held != canonical:
        raise ValueError(
            f"{display(directory)} already holds {held}, whose shortcode differs only in "
            "letter case on this filesystem; capture this post with another --out"
        )


def clear(directory):
    directory.mkdir(parents=True, exist_ok=True)
    for name in OUTPUT_NAMES:
        (directory / name).unlink(missing_ok=True)


def capture(url, out, want=frozenset()):
    """Fetch one post and write embed.html, caption.txt and record.json under out.

    Args:
        url: The supplied post, reel or tv URL.
        out: Directory that receives one sub-directory per shortcode.
        want: Any of "media", "transcript" and "screen_text"; the last two imply media.
    """
    code = shortcode(url)
    canonical = f"https://www.instagram.com/p/{code}/"
    embed_url = f"{canonical}embed/captioned/"
    retrieved = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    directory = out / code
    refuse_other_post(directory, canonical)
    body = fetch(embed_url, HTML_LIMIT, HOSTS.__contains__)
    clear(directory)
    try:
        return write_capture(directory, body, want, (url, canonical, embed_url, retrieved))
    except BaseException:
        clear(directory)
        raise


def write_capture(directory, body, want, addresses):
    """Write one fetched embed's files and its record.json; return the record."""
    url, canonical, embed_url, retrieved = addresses
    original = save(directory / "embed.html", body)
    parsed = parse_embed(body.decode("utf-8", errors="replace"))
    has_media = bool(parsed["video_url"] or parsed["image_url"])
    extraction = {"locator": None, "sha256": None}
    if parsed["caption"]:
        extraction = save(directory / "caption.txt", (parsed["caption"] + "\n").encode())
    readings = read_media(parsed, directory, want)
    unavailable = not parsed["caption"] and not has_media
    record = {
        "kind": "instagram-post",
        "author_or_issuer": parsed["account"] and f"Instagram account {parsed['account']}",
        "published": None,
        "supplied_locator": url,
        "canonical_url": canonical,
        "retrieved_at": retrieved,
        "original": original,
        "extraction": {
            **extraction,
            "tool_and_version": f"fetch_instagram.py, Python {sys.version.split()[0]}",
            "command_or_method": f"GET {embed_url} logged out; caption parsed from HTML",
            "status": "unavailable" if unavailable else "partial",
            "omissions": omissions(parsed, readings),
            "unavailable_reason": UNAVAILABLE if unavailable else None,
        },
        "media_type": "video" if parsed["video_url"] else "image" if has_media else None,
        "video_duration_seconds": parsed["video_duration_seconds"],
        **readings,
        "links": parsed["links"],
        "availability_limits": "mutable post read through an undocumented logged-out embed; "
        "media URLs are signed and expire",
    }
    (directory / "record.json").write_text(json.dumps(record, indent=2) + "\n")
    return record


def incomplete(document):
    """True when a post has no caption, its media download failed or a reading failed."""
    readings = (document["transcript"], document["screen_text"])
    missing = not document["extraction"]["locator"] or document["media_error"]
    return bool(missing) or any(reading and reading["status"] == "failed" for reading in readings)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("urls", nargs="+", metavar="URL", help="post, reel or tv URL")
    parser.add_argument(
        "--out", type=Path, default=DEFAULT_OUT, help="default: ./instagram-captures"
    )
    parser.add_argument("--media", action="store_true", help="also save the image or video")
    parser.add_argument(
        "--transcribe",
        action="store_true",
        help="also save a video and a machine transcript of its speech (macOS 26+)",
    )
    parser.add_argument(
        "--screen-text",
        action="store_true",
        help="also save the media and the text visible in it (macOS 26+)",
    )
    args = parser.parse_args(argv)
    chosen = {"media": args.media, "transcript": args.transcribe, "screen_text": args.screen_text}
    want = frozenset(name for name, asked in chosen.items() if asked)
    documents, errors, duplicates, first = [], [], [], {}
    for url in args.urls:
        try:
            code = shortcode(url)
            if code in first:
                duplicates.append({"supplied_locator": url, "same_post_as": first[code]})
                continue
            first[code] = url
            documents.append(capture(url, args.out, want))
        except (ValueError, FetchError) as error:
            errors.append({"supplied_locator": url, "error": str(error)})
    report = {"documents": documents, "errors": errors, "duplicates": duplicates}
    print(json.dumps(report, indent=2))
    if errors:
        return 2
    return 1 if any(incomplete(document) for document in documents) else 0


if __name__ == "__main__":
    sys.exit(main())
