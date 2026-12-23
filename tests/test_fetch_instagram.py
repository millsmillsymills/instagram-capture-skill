"""Exercise Instagram embed capture offline against synthetic embed pages."""

import contextlib
import email.message
import hashlib
import http.client
import http.server
import importlib.util
import io
import json
import subprocess
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "skills/instagram-capture/scripts/fetch_instagram.py"
spec = importlib.util.spec_from_file_location("fetch_instagram", SCRIPT)
assert spec is not None and spec.loader is not None
fetcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fetcher)

POST = "https://www.instagram.com/p/Abc-123_xyz/"
EMBED = f"{POST}embed/captioned/"
IMAGE_URL = "https://scontent-a.cdninstagram.com/v/image.jpg?sig=1&x=2"
VIDEO_URL = "https://scontent-b.cdninstagram.com/v/video.mp4?sig=3"
CAPTION = (
    '<div class="Caption"><a class="CaptionUsername" href="https://www.instagram.com/fixture/">'
    "fixture.account</a><br /><br />First line &amp; more<br />Second line "
    '<a href="/explore/tags/tag/">#tag</a> '
    '<a href="https://example.invalid/project">example.invalid/project</a>'
    '<div class="CaptionComments"><a href="#">View all 9 comments</a></div></div>'
)
MEDIA = (
    '<a class="EmbeddedMedia" href="#"><img class="EmbeddedMediaImage" '
    'alt="Instagram post shared by &#064;fixture.account" '
    'src="https://scontent-a.cdninstagram.com/v/image.jpg?sig=1&amp;x=2" /></a>'
)
MEDIA_PATH = Path("captures") / "media.mp4"
SHELL = "<html><head><title>Instagram</title></head><body><script>login</script></body></html>"


def page(caption=CAPTION, media=MEDIA, video=None, sidecar=False):
    context = "null"
    if video:
        inner = json.dumps({"gql_data": {"shortcode_media": video}})
        context = json.dumps(inner)
    flags = f'{{"isSidecar":{str(sidecar).lower()},"contextJSON":{context}}}'
    return f"<html><body>{media}{caption}<script>{flags}</script></body></html>"


def http_error(url, code, headers):
    message = email.message.Message()
    for name, value in headers.items():
        message[name] = value
    return urllib.error.HTTPError(url, code, "x", message, io.BytesIO(b"x" * 99))


class Response:
    def __init__(self, body, declared=None):
        self.body = body if isinstance(body, bytes) else body.encode()
        self.headers = {} if declared is None else {"Content-Length": str(declared)}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, limit):
        chunk, self.body = self.body[:limit], self.body[limit:]
        return chunk


class Network:
    """Serve canned bodies by URL, answer `redirects` with a 302, and record every request."""

    def __init__(self, bodies, redirects=None, declared=None):
        self.bodies = bodies
        self.redirects = redirects or {}
        self.declared = declared
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        url = request.full_url
        if url in self.redirects:
            raise http_error(url, 302, {"Location": self.redirects[url]})
        if url not in self.bodies:
            raise urllib.error.URLError("no route")
        return Response(self.bodies[url], self.declared)

    def asked(self):
        return [request.full_url for request in self.requests]


class Shortcodes(unittest.TestCase):
    def test_accepts_post_reel_and_tracking_variants(self):
        for url in (
            "https://www.instagram.com/p/Abc-123_xyz/",
            "https://www.instagram.com/reel/Abc-123_xyz/?igsh=tracking",
            "https://instagram.com/reels/Abc-123_xyz",
            "https://www.instagram.com/some.user/p/Abc-123_xyz/?img_index=3",
            "https://www.instagram.com/tv/Abc-123_xyz/",
            "https://www.instagram.com/p/Abc-123_xyz/embed/captioned/",
        ):
            with self.subTest(url=url):
                self.assertEqual(fetcher.shortcode(url), "Abc-123_xyz")

    def test_rejects_other_hosts_schemes_and_non_post_paths(self):
        for url in (
            "http://www.instagram.com/p/Abc-123_xyz/",
            "https://instagram.com.example.invalid/p/Abc-123_xyz/",
            "https://www.instagram.com/some.user/",
            "https://www.instagram.com/explore/tags/p/",
            "https://www.instagram.com/reels/audio/1234567890123456/",
            "https://www.instagram.com/p/Abc-123_xyz/comments/",
            "https://www.instagram.com:8443/p/Abc-123_xyz/extra/",
            "",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                fetcher.shortcode(url)


class Parsing(unittest.TestCase):
    def test_image_post_caption_account_links_and_image(self):
        parsed = fetcher.parse_embed(page())
        self.assertEqual(parsed["account"], "fixture.account")
        self.assertEqual(
            parsed["caption"],
            "First line & more\nSecond line #tag example.invalid/project",
        )
        self.assertEqual(parsed["links"], ["https://example.invalid/project"])
        self.assertEqual(parsed["image_url"], IMAGE_URL)
        self.assertIsNone(parsed["video_url"])
        self.assertFalse(parsed["is_carousel"])

    def test_video_details_come_from_embedded_json(self):
        video = {"video_url": VIDEO_URL, "video_duration": 35.5}
        parsed = fetcher.parse_embed(page(video=video, sidecar=True))
        self.assertEqual(parsed["video_url"], VIDEO_URL)
        self.assertEqual(parsed["video_duration_seconds"], 35.5)
        self.assertTrue(parsed["is_carousel"])

    def test_shell_page_and_empty_caption_are_none_not_empty_string(self):
        self.assertIsNone(fetcher.parse_embed(SHELL)["caption"])
        self.assertIsNone(fetcher.parse_embed(SHELL)["image_url"])
        empty = '<div class="Caption"><a class="CaptionUsername">a</a></div>'
        self.assertIsNone(fetcher.parse_embed(page(caption=empty))["caption"])

    def test_blank_account_image_and_video_addresses_are_none(self):
        blank = (
            '<img class="EmbeddedMediaImage" src="" />'
            '<div class="Caption"><a class="CaptionUsername">  </a>text</div>'
        )
        parsed = fetcher.parse_embed(page(caption="", media=blank, video={"video_url": ""}))
        self.assertIsNone(parsed["account"])
        self.assertIsNone(parsed["image_url"])
        self.assertIsNone(parsed["video_url"])

    def test_carousel_flag_tolerates_whitespace(self):
        self.assertTrue(fetcher.parse_embed('{"isSidecar" : true}')["is_carousel"])
        self.assertFalse(fetcher.parse_embed('{"isSidecar": false}')["is_carousel"])

    def test_a_malformed_link_in_the_caption_is_kept_as_text_not_raised(self):
        caption = '<div class="Caption">see <a href="https://[bad/x">here</a></div>'
        parsed = fetcher.parse_embed(page(caption=caption))
        self.assertEqual(parsed["caption"], "see here")
        self.assertEqual(parsed["links"], ["https://[bad/x"])

    def test_video_fields_of_the_wrong_type_are_ignored(self):
        for video in (
            {"video_url": ["https://x"]},
            {"video_url": 7, "video_duration": "9"},
            {"video_url": {"a": 1}, "video_duration": True},
        ):
            with self.subTest(video=video):
                parsed = fetcher.parse_embed(page(video=video))
                self.assertIsNone(parsed["video_url"])
                self.assertIsNone(parsed["video_duration_seconds"])

    def test_malformed_embedded_json_yields_no_video(self):
        broken = '<script>{"contextJSON":"{not json"}</script>'
        self.assertEqual(fetcher.video_details(broken), (None, None))
        self.assertEqual(fetcher.video_details('{"contextJSON":"[1]"}'), (None, None))


class Capture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)

    def run_main(self, network, *args):
        stdout = io.StringIO()
        with (
            patch.object(fetcher, "open_url", network),
            contextlib.redirect_stdout(stdout),
        ):
            code = fetcher.main([*args, "--out", str(self.out)])
        return code, json.loads(stdout.getvalue())

    def test_writes_hashed_original_caption_and_record(self):
        body = page()
        network = Network({EMBED: body})
        supplied = "https://www.instagram.com/reel/Abc-123_xyz/?x=1"
        code, report = self.run_main(network, supplied)
        self.assertEqual(code, 0)
        self.assertEqual(report["errors"], [])
        record = report["documents"][0]
        directory = self.out / "Abc-123_xyz"
        self.assertEqual((directory / "embed.html").read_text(), body)
        self.assertEqual(record["original"]["sha256"], hashlib.sha256(body.encode()).hexdigest())
        caption = (directory / "caption.txt").read_bytes()
        self.assertEqual(record["extraction"]["sha256"], hashlib.sha256(caption).hexdigest())
        self.assertEqual(json.loads((directory / "record.json").read_text()), record)
        self.assertEqual(record["canonical_url"], POST)
        self.assertEqual(record["supplied_locator"], supplied)
        self.assertEqual(record["author_or_issuer"], "Instagram account fixture.account")
        self.assertEqual(record["extraction"]["status"], "partial")
        self.assertEqual(record["media_type"], "image")
        self.assertIsNone(record["media"])
        self.assertIn("text inside the image: not retrieved", record["extraction"]["omissions"])

    def test_request_sends_no_browser_user_agent_or_cookie(self):
        network = Network({EMBED: page()})
        self.run_main(network, POST)
        request = network.requests[0]
        self.assertEqual(request.get_header("User-agent"), fetcher.USER_AGENT)
        self.assertNotIn("Mozilla", request.get_header("User-agent"))
        self.assertFalse(request.has_header("Cookie"))

    def test_shell_page_is_unavailable_and_exits_one(self):
        code, report = self.run_main(Network({EMBED: SHELL}), POST)
        self.assertEqual(code, 1)
        extraction = report["documents"][0]["extraction"]
        self.assertEqual(extraction["status"], "unavailable")
        self.assertIsNone(extraction["locator"])
        self.assertIsNone(extraction["sha256"])
        self.assertIn("no caption block was found", extraction["omissions"])
        self.assertFalse((self.out / "Abc-123_xyz" / "caption.txt").exists())
        self.assertTrue((self.out / "Abc-123_xyz" / "embed.html").exists())

    def test_media_without_caption_is_partial_but_still_exits_one(self):
        network = Network({EMBED: page(caption="")})
        code, report = self.run_main(network, POST)
        self.assertEqual(code, 1)
        self.assertEqual(report["documents"][0]["extraction"]["status"], "partial")

    def test_media_flag_saves_video_in_preference_to_image(self):
        video = {"video_url": VIDEO_URL, "video_duration": 12}
        network = Network({EMBED: page(video=video), VIDEO_URL: b"video-bytes"})
        code, report = self.run_main(network, POST, "--media")
        self.assertEqual(code, 0)
        record = report["documents"][0]
        self.assertEqual(record["media"]["sha256"], hashlib.sha256(b"video-bytes").hexdigest())
        self.assertEqual((self.out / "Abc-123_xyz" / "media.mp4").read_bytes(), b"video-bytes")
        self.assertEqual(record["media_type"], "video")
        self.assertIn(
            "video frames and spoken audio: saved but not transcribed",
            record["extraction"]["omissions"],
        )

    def test_media_flag_saves_image_and_carousel_is_noted(self):
        network = Network({EMBED: page(sidecar=True), IMAGE_URL: b"image-bytes"})
        code, report = self.run_main(network, POST, "--media")
        self.assertEqual(code, 0)
        self.assertEqual((self.out / "Abc-123_xyz" / "media.jpg").read_bytes(), b"image-bytes")
        self.assertIn(
            "carousel slides after the first were not captured",
            report["documents"][0]["extraction"]["omissions"],
        )

    def test_media_on_unexpected_host_is_refused_without_a_request(self):
        video = {"video_url": "https://cdninstagram.com.example.invalid/v.mp4"}
        network = Network({EMBED: page(video=video)})
        code, report = self.run_main(network, POST, "--media", "--transcribe", "--screen-text")
        self.assertEqual(code, 1)
        record = report["documents"][0]
        self.assertIn("refused address outside the expected hosts", record["media_error"])
        self.assertIsNone(record["media"])
        for reading in (record["transcript"], record["screen_text"]):
            self.assertEqual(reading, {"status": "failed", "reason": record["media_error"]})
        self.assertIn("not retrieved (refused", record["extraction"]["omissions"][0])
        self.assertEqual(len(network.requests), 1)

    def hashes_match(self, record):
        directory = self.out / "Abc-123_xyz"
        self.assertEqual(json.loads((directory / "record.json").read_text()), record)
        named = [record["original"], record["extraction"], record["media"]]
        named += [record["transcript"], record["screen_text"]]
        for entry in named:
            if entry and entry.get("locator"):
                data = Path(entry["locator"]).read_bytes()
                self.assertEqual(hashlib.sha256(data).hexdigest(), entry["sha256"])

    def test_failed_media_download_replaces_the_capture_with_a_consistent_one(self):
        video = {"video_url": VIDEO_URL, "video_duration": 3}
        with patch.object(fetcher, "transcribe", lambda media: "spoken"):
            self.run_main(
                Network({EMBED: page(video=video), VIDEO_URL: b"video-bytes"}), POST, "--transcribe"
            )
        changed = page(caption=CAPTION.replace("First", "Edited"), video=video)
        code, report = self.run_main(Network({EMBED: changed}), POST, "--media")
        self.assertEqual(code, 1)
        record = report["documents"][0]
        self.assertIn("failed", record["media_error"])
        self.hashes_match(record)
        names = sorted(p.name for p in (self.out / "Abc-123_xyz").iterdir())
        self.assertEqual(names, ["caption.txt", "embed.html", "record.json"])

    def test_the_same_post_twice_is_captured_once_and_reported(self):
        network = Network({EMBED: page()})
        again = "https://www.instagram.com/reel/Abc-123_xyz/?igsh=x"
        code, report = self.run_main(network, POST, again)
        self.assertEqual(code, 0)
        self.assertEqual(len(network.requests), 1)
        self.assertEqual(len(report["documents"]), 1)
        self.assertEqual(report["duplicates"], [{"supplied_locator": again, "same_post_as": POST}])
        self.hashes_match(report["documents"][0])

    def test_a_directory_holding_another_post_is_refused_without_a_request(self):
        self.run_main(Network({EMBED: page()}), POST)
        held = self.out / "Abc-123_xyz"
        other = self.out / "aBC-123_XYZ"
        if not other.exists():
            held.rename(other)
        network = Network({})
        code, report = self.run_main(network, "https://www.instagram.com/p/aBC-123_XYZ/")
        self.assertEqual(code, 2)
        self.assertIn("differs only in letter case", report["errors"][0]["error"])
        self.assertEqual(network.requests, [])
        self.assertTrue((other / "caption.txt").exists())

    def test_a_symlinked_capture_directory_is_refused_without_a_request(self):
        target = self.out / "elsewhere"
        target.mkdir(parents=True)
        (self.out / "Abc-123_xyz").symlink_to(target, target_is_directory=True)
        network = Network({EMBED: page()})
        code, report = self.run_main(network, POST)
        self.assertEqual(code, 2)
        self.assertIn("symbolic link", report["errors"][0]["error"])
        self.assertEqual(network.requests, [])
        self.assertEqual(list(target.iterdir()), [])

    def test_a_download_that_outlasts_the_deadline_fails(self):
        clock = iter(range(0, 10**6, 400))
        with (
            patch.object(fetcher.time, "monotonic", lambda: next(clock)),
            patch.object(fetcher, "CHUNK", 4),
        ):
            code, report = self.run_main(Network({EMBED: page()}), POST)
        self.assertEqual(code, 2)
        self.assertIn("download took longer than 600 s", report["errors"][0]["error"])

    def test_a_body_arriving_in_chunks_is_read_whole(self):
        with patch.object(fetcher, "CHUNK", 7):
            code, _ = self.run_main(Network({EMBED: page()}), POST)
        self.assertEqual(code, 0)
        saved = (self.out / "Abc-123_xyz" / "embed.html").read_text()
        self.assertEqual(saved, page())

    def test_an_unexpected_error_mid_capture_leaves_no_partial_files(self):
        self.run_main(Network({EMBED: page()}), POST)
        with (
            patch.object(fetcher, "parse_embed", side_effect=RuntimeError("boom")),
            self.assertRaises(RuntimeError),
        ):
            self.run_main(Network({EMBED: page()}), POST)
        self.assertEqual(list((self.out / "Abc-123_xyz").iterdir()), [])

    def test_transcribe_requested_without_media_fails_the_reading(self):
        code, report = self.run_main(Network({EMBED: page(media="")}), POST, "--transcribe")
        self.assertEqual(code, 1)
        failed = {"status": "failed", "reason": fetcher.NO_MEDIA}
        self.assertEqual(report["documents"][0]["transcript"], failed)

    def test_media_alone_without_media_in_the_embed_is_not_a_failure(self):
        code, report = self.run_main(Network({EMBED: page(media="")}), POST, "--media")
        self.assertEqual(code, 0)
        self.assertIsNone(report["documents"][0]["media_error"])

    def test_redirect_off_instagram_is_an_error(self):
        network = Network({EMBED: page()}, {EMBED: "https://example.invalid/login"})
        code, report = self.run_main(network, POST)
        self.assertEqual(code, 2)
        self.assertIn("refused address outside the expected hosts", report["errors"][0]["error"])
        self.assertEqual(network.asked(), [EMBED])
        self.assertFalse((self.out / "Abc-123_xyz").exists())

    def test_truncated_or_malformed_responses_are_errors_not_tracebacks(self):
        for error in (
            http.client.IncompleteRead(b"part"),
            http.client.BadStatusLine("x"),
            http.client.InvalidURL("bad port"),
        ):

            def broken(request, error=error):
                raise error

            with (
                self.subTest(error=type(error).__name__),
                patch.object(fetcher, "open_url", broken),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
            ):
                code = fetcher.main([POST, "--out", str(self.out)])
            self.assertEqual(code, 2)
            self.assertIn("failed", json.loads(stdout.getvalue())["errors"][0]["error"])

    def test_capturing_again_replaces_the_earlier_files(self):
        video = {"video_url": VIDEO_URL, "video_duration": 3}
        first = Network({EMBED: page(video=video), VIDEO_URL: b"video-bytes"})
        with (
            patch.object(fetcher, "read_frames", lambda media: [(0.0, ["On screen"])]),
            patch.object(fetcher, "transcribe", lambda media: "spoken"),
        ):
            self.run_main(first, POST, "--transcribe", "--screen-text")
        directory = self.out / "Abc-123_xyz"
        self.assertEqual(len(list(directory.iterdir())), 6)
        code, _ = self.run_main(Network({EMBED: SHELL}), POST)
        self.assertEqual(code, 1)
        self.assertEqual(sorted(p.name for p in directory.iterdir()), ["embed.html", "record.json"])

    def test_failed_fetch_leaves_the_earlier_capture_in_place(self):
        self.run_main(Network({EMBED: page()}), POST)
        code, _ = self.run_main(Network({}), POST)
        self.assertEqual(code, 2)
        self.assertTrue((self.out / "Abc-123_xyz" / "caption.txt").exists())

    def test_screen_text_requested_without_media_fails_the_reading(self):
        code, report = self.run_main(Network({EMBED: page(media="")}), POST, "--screen-text")
        self.assertEqual(code, 1)
        screen = report["documents"][0]["screen_text"]
        self.assertEqual(screen, {"status": "failed", "reason": fetcher.NO_MEDIA})

    def test_network_failure_and_oversize_body_are_errors(self):
        code, report = self.run_main(Network({}), POST)
        self.assertEqual(code, 2)
        self.assertIn("failed", report["errors"][0]["error"])
        with patch.object(fetcher, "HTML_LIMIT", 10):
            code, report = self.run_main(Network({EMBED: page()}), POST)
        self.assertEqual(code, 2)
        self.assertIn("exceeded the 10-byte limit", report["errors"][0]["error"])

    def test_invalid_url_is_reported_and_other_urls_still_run(self):
        network = Network({EMBED: page()})
        code, report = self.run_main(network, "https://example.invalid/p/Abc-123_xyz/", POST)
        self.assertEqual(code, 2)
        self.assertEqual(len(report["documents"]), 1)
        self.assertEqual(
            report["errors"][0]["supplied_locator"], "https://example.invalid/p/Abc-123_xyz/"
        )
        self.assertEqual(len(network.requests), 1)

    def transcribe_run(self, outcome):
        video = {"video_url": VIDEO_URL, "video_duration": 12}
        network = Network({EMBED: page(video=video), VIDEO_URL: b"video-bytes"})
        with patch.object(fetcher, "transcribe", outcome):
            code, report = self.run_main(network, POST, "--transcribe")
        return code, report["documents"][0]

    def test_transcribe_saves_video_and_hashed_transcript(self):
        code, record = self.transcribe_run(lambda video: "spoken words")
        self.assertEqual(code, 0)
        directory = self.out / "Abc-123_xyz"
        self.assertEqual((directory / "media.mp4").read_bytes(), b"video-bytes")
        saved = (directory / "transcript.txt").read_bytes()
        self.assertEqual(saved, b"spoken words\n")
        self.assertEqual(record["transcript"]["status"], "saved")
        self.assertEqual(record["transcript"]["sha256"], hashlib.sha256(saved).hexdigest())
        self.assertIn("SpeechTranscriber", record["transcript"]["tool_and_version"])
        self.assertEqual(
            record["extraction"]["omissions"][:2],
            [
                "spoken audio: machine transcript saved, not checked against the video",
                "on-screen text: saved but not read",
            ],
        )
        self.assertEqual(record["extraction"]["status"], "partial")

    def test_failed_transcription_is_recorded_and_exits_one(self):
        def broken(video):
            raise fetcher.ToolError("speech assets missing")

        code, record = self.transcribe_run(broken)
        self.assertEqual(code, 1)
        self.assertEqual(
            record["transcript"], {"status": "failed", "reason": "speech assets missing"}
        )
        self.assertIn(
            "spoken audio: failed (speech assets missing)",
            record["extraction"]["omissions"],
        )
        self.assertFalse((self.out / "Abc-123_xyz" / "transcript.txt").exists())
        self.assertTrue((self.out / "Abc-123_xyz" / "caption.txt").exists())

    def test_silent_video_is_no_speech_not_a_failure_or_empty_file(self):
        code, record = self.transcribe_run(lambda video: "")
        self.assertEqual(code, 0)
        self.assertEqual(record["transcript"], {"status": "no-speech"})
        self.assertIn("spoken audio: no speech was recognized", record["extraction"]["omissions"])
        self.assertFalse((self.out / "Abc-123_xyz" / "transcript.txt").exists())

    def test_transcribe_on_image_post_saves_image_and_skips_speech(self):
        network = Network({EMBED: page(), IMAGE_URL: b"image-bytes"})
        with patch.object(fetcher, "transcribe") as transcribe:
            code, report = self.run_main(network, POST, "--transcribe")
        self.assertEqual(code, 0)
        transcribe.assert_not_called()
        self.assertIsNone(report["documents"][0]["transcript"])
        self.assertTrue((self.out / "Abc-123_xyz" / "media.jpg").exists())

    def screen_run(self, frames, body=None, media=None):
        video = {"video_url": VIDEO_URL, "video_duration": 3}
        bodies = {EMBED: body or page(video=video), **(media or {VIDEO_URL: b"video-bytes"})}
        with (
            patch.object(fetcher, "read_frames", frames),
            patch.object(fetcher, "transcribe") as transcribe,
        ):
            code, report = self.run_main(Network(bodies), POST, "--screen-text")
        transcribe.assert_not_called()
        return code, report["documents"][0]

    def test_screen_text_lists_each_line_once_at_first_appearance(self):
        frames = [
            (0.0, ["Title", "repo/name"]),
            (1.0, ["Title", "repo/name"]),
            (2.0, ["Title", "Install", "Install"]),
            (61.0, []),
        ]
        code, record = self.screen_run(lambda media: frames)
        self.assertEqual(code, 0)
        directory = self.out / "Abc-123_xyz"
        saved = (directory / "screen-text.txt").read_bytes()
        self.assertEqual(saved, b"[0:00]\nTitle\nrepo/name\n\n[0:02]\nInstall\n")
        self.assertEqual(record["screen_text"]["status"], "saved")
        self.assertEqual(record["screen_text"]["sha256"], hashlib.sha256(saved).hexdigest())
        self.assertIn("4 frames sampled every 1 s", record["screen_text"]["command_or_method"])
        self.assertIsNone(record["transcript"])
        self.assertEqual(
            record["extraction"]["omissions"][:2],
            [
                "spoken audio: saved but not transcribed",
                "on-screen text: machine-read text saved, not checked against the source",
            ],
        )

    def test_screen_text_reads_an_image_post_without_time_headers(self):
        code, record = self.screen_run(
            lambda media: [(None, ["Heading", "Body line"])],
            body=page(),
            media={IMAGE_URL: b"image-bytes"},
        )
        self.assertEqual(code, 0)
        saved = (self.out / "Abc-123_xyz" / "screen-text.txt").read_text()
        self.assertEqual(saved, "Heading\nBody line\n")
        self.assertIn("one image", record["screen_text"]["command_or_method"])
        self.assertEqual(
            record["extraction"]["omissions"][0],
            "text inside the image: machine-read text saved, not checked against the source",
        )

    def test_frames_without_text_are_no_text_not_a_failure_or_empty_file(self):
        code, record = self.screen_run(lambda media: [(0.0, []), (1.0, ["", "  "])])
        self.assertEqual(code, 0)
        self.assertEqual(record["screen_text"], {"status": "no-text"})
        self.assertIn("on-screen text: no text was recognized", record["extraction"]["omissions"])
        self.assertFalse((self.out / "Abc-123_xyz" / "screen-text.txt").exists())

    def test_failed_screen_reading_is_recorded_and_exits_one(self):
        def broken(media):
            raise fetcher.ToolError("swift exited 4: unreadable")

        code, record = self.screen_run(broken)
        self.assertEqual(code, 1)
        self.assertEqual(record["screen_text"]["status"], "failed")
        self.assertIn(
            "on-screen text: failed (swift exited 4: unreadable)",
            record["extraction"]["omissions"],
        )

    def test_both_readings_run_together_on_a_video(self):
        video = {"video_url": VIDEO_URL, "video_duration": 3}
        network = Network({EMBED: page(video=video), VIDEO_URL: b"video-bytes"})
        with (
            patch.object(fetcher, "read_frames", lambda media: [(0.0, ["On screen"])]),
            patch.object(fetcher, "transcribe", lambda media: "spoken"),
        ):
            code, report = self.run_main(network, POST, "--transcribe", "--screen-text")
        record = report["documents"][0]
        self.assertEqual(code, 0)
        self.assertEqual(record["transcript"]["status"], "saved")
        self.assertEqual(record["screen_text"]["status"], "saved")
        self.assertEqual(len(network.requests), 2)


class Addresses(unittest.TestCase):
    def test_only_plain_https_on_an_allowed_host_passes(self):
        for target in (
            "https://evil.example/bounce",
            "http://www.instagram.com/plain",
            "ftp://www.instagram.com/x",
            "https://www.instagram.com:8443/p/x/",
            "https://www.instagram.com:port/p/x/",
            "https://www.instagram.com.evil.example/",
            "https://user@www.instagram.com/",
            "https://user:secret@www.instagram.com/",
            "https://[::1]/",
            "https:///p/x/",
        ):
            with self.subTest(target=target), self.assertRaises(fetcher.FetchError):
                fetcher.check_address(target, fetcher.HOSTS.__contains__)
        fetcher.check_address("https://www.instagram.com:443/p/x/", fetcher.HOSTS.__contains__)

    def test_media_hosts_are_names_under_the_cdn_suffix_only(self):
        for target in (
            "https://[::1%25.cdninstagram.com]/v.mp4",
            "https://[::ffff:169.254.169.254%25.cdninstagram.com]/v.mp4",
            "https://cdninstagram.com.evil.example/v.mp4",
            "https://evilcdninstagram.com/v.mp4",
            "https://user:secret@x.cdninstagram.com/v.mp4",
            "https://x.cdninstagram.com:8443/v.mp4",
        ):
            with self.subTest(target=target), self.assertRaises(fetcher.FetchError):
                fetcher.check_address(target, fetcher.is_media_host)
        fetcher.check_address(VIDEO_URL, fetcher.is_media_host)


class Redirects(unittest.TestCase):
    def fetch(self, network, url=EMBED, limit=1000):
        with patch.object(fetcher, "open_url", network):
            return fetcher.fetch(url, limit, fetcher.HOSTS.__contains__)

    def test_a_redirect_within_the_allowed_hosts_is_followed_one_request_per_hop(self):
        login = "https://www.instagram.com/accounts/login/"
        network = Network({login: "shell"}, {EMBED: "/accounts/login/"})
        self.assertEqual(self.fetch(network), b"shell")
        self.assertEqual(network.asked(), [EMBED, login])

    def test_a_redirect_elsewhere_is_refused_before_any_request_to_it(self):
        for target in ("https://evil.example/x", "http://www.instagram.com/x", "ftp://h/x"):
            network = Network({target: "body"}, {EMBED: target})
            with self.subTest(target=target), self.assertRaises(fetcher.FetchError):
                self.fetch(network)
            self.assertEqual(network.asked(), [EMBED])

    def test_a_redirect_chain_is_cut_off(self):
        hops = [f"https://www.instagram.com/hop/{n}" for n in range(9)]
        network = Network({}, dict(zip([EMBED, *hops], hops, strict=False)))
        with self.assertRaises(fetcher.FetchError) as raised:
            self.fetch(network)
        self.assertIn("gave up after 3 redirects", str(raised.exception))
        self.assertEqual(len(network.requests), fetcher.MAX_REDIRECTS + 1)

    def test_a_redirect_without_a_location_and_other_statuses_are_failures(self):
        def answer(code, headers):
            def raise_it(request):
                raise http_error(request.full_url, code, headers)

            return raise_it

        for code, headers in ((302, {}), (404, {}), (500, {"Location": "https://evil.example/"})):
            with self.subTest(code=code), self.assertRaises(fetcher.FetchError) as raised:
                self.fetch(answer(code, headers))
            self.assertIn(f"HTTP Error {code}", str(raised.exception))

    def test_the_first_address_is_checked_before_any_request(self):
        network = Network({})
        with self.assertRaises(fetcher.FetchError):
            self.fetch(network, "http://www.instagram.com/p/x/")
        self.assertEqual(network.requests, [])

    def test_a_body_shorter_than_declared_is_an_error_and_a_full_one_is_not(self):
        with self.assertRaises(fetcher.FetchError) as raised:
            self.fetch(Network({EMBED: b"x" * 400}, declared=900))
        self.assertIn("ended after 400 of 900 bytes", str(raised.exception))
        self.assertEqual(self.fetch(Network({EMBED: b"x" * 400}, declared=400)), b"x" * 400)

    def test_the_real_opener_does_not_follow_a_redirect_or_send_cookies(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("Cookie")))
                self.send_response(302)
                self.send_header("Location", "/second")
                self.send_header("Set-Cookie", "session=1")
                self.send_header("Content-Length", "5")
                self.end_headers()
                self.wfile.write(b"12345")

            def log_message(self, format, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        request = fetcher.urllib.request.Request(f"http://127.0.0.1:{server.server_port}/first")
        for _ in range(2):
            with self.assertRaises(urllib.error.HTTPError) as raised:
                fetcher.open_url(request)
            self.assertEqual(raised.exception.headers["Location"], "/second")
            raised.exception.close()
        self.assertEqual(seen, [("/first", None), ("/first", None)])


class ScreenReading(unittest.TestCase):
    def run_reader(self, stdout):
        done = subprocess.CompletedProcess([], 0, stdout, "")
        with (
            patch.object(fetcher.sys, "platform", "darwin"),
            patch.object(fetcher.subprocess, "run", return_value=done) as run,
        ):
            frames = fetcher.read_frames(MEDIA_PATH)
        return frames, run.call_args.args[0]

    def test_frame_times_that_are_not_finite_numbers_are_unreadable_output(self):
        for bad in ('"x"', "[1]", "{}", "true", "NaN", "Infinity", "-1"):
            with self.subTest(t=bad), self.assertRaises(fetcher.ToolError):
                self.run_reader(f'{{"lines":["a"],"t":{bad}}}\n')

    def test_parses_helper_json_lines_and_passes_the_interval(self):
        stdout = '{"lines":["a","b"],"t":0}\n\n{"lines":[],"t":1}\n{"lines":["c"],"t":null}\n'
        frames, command = self.run_reader(stdout)
        self.assertEqual(frames, [(0, ["a", "b"]), (1, []), (None, ["c"])])
        self.assertEqual(
            command,
            [
                fetcher.SWIFT,
                str(fetcher.READER),
                str(MEDIA_PATH.resolve()),
                str(fetcher.FRAME_INTERVAL_SECONDS),
            ],
        )
        self.assertTrue(fetcher.READER.is_file())

    def test_unreadable_helper_output_is_a_tool_error(self):
        for stdout in ("not json\n", '{"t":0}\n', '{"lines":5,"t":0}\n', "[1]\n"):
            with self.subTest(stdout=stdout), self.assertRaises(fetcher.ToolError) as raised:
                self.run_reader(stdout)
            self.assertIn("unreadable output", str(raised.exception))

    def test_first_appearances_of_nothing_is_empty(self):
        self.assertEqual(fetcher.first_appearances([]), "")
        self.assertEqual(fetcher.first_appearances([(0.0, [])]), "")


class Transcription(unittest.TestCase):
    def completed(self, code=0, stdout="", stderr=""):
        return subprocess.CompletedProcess([], code, stdout, stderr)

    def test_converts_audio_then_recognizes_it_with_the_helper(self):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            return self.completed(stdout="  hello there \n")

        with (
            patch.object(fetcher.sys, "platform", "darwin"),
            patch.object(fetcher.subprocess, "run", run),
        ):
            self.assertEqual(fetcher.transcribe(MEDIA_PATH), "hello there")
        convert, recognize = calls
        self.assertEqual(convert[0], fetcher.AFCONVERT)
        self.assertEqual(convert[-2], str(MEDIA_PATH.resolve()))
        self.assertEqual(recognize[:2], [fetcher.SWIFT, str(fetcher.HELPER)])
        self.assertEqual(recognize[2], convert[-1])
        self.assertEqual(recognize[3], fetcher.SPEECH_LOCALE)
        self.assertTrue(fetcher.HELPER.is_file())

    def test_tool_failure_missing_tool_and_timeout_raise_with_context(self):
        outcomes = {
            "exited 3: assets not installed": lambda *a, **k: self.completed(
                3, stderr="note\nassets not installed\n"
            ),
            "exited 1: no error output": lambda *a, **k: self.completed(1),
            "did not run": FileNotFoundError("missing"),
            "did not run:": subprocess.TimeoutExpired("swift", 1),
        }
        for expected, outcome in outcomes.items():
            with (
                self.subTest(expected=expected),
                patch.object(fetcher.sys, "platform", "darwin"),
                patch.object(fetcher.subprocess, "run", side_effect=outcome),
                self.assertRaises(fetcher.ToolError) as raised,
            ):
                fetcher.transcribe(MEDIA_PATH)
            self.assertIn(expected, str(raised.exception))

    def test_other_platforms_fail_before_running_anything(self):
        with (
            patch.object(fetcher.sys, "platform", "linux"),
            patch.object(fetcher.subprocess, "run") as run,
            self.assertRaises(fetcher.ToolError),
        ):
            fetcher.transcribe(MEDIA_PATH)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
