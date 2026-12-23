# instagram-capture

An agent skill that reads a public Instagram post or reel without logging in: the caption, the
account, outbound links, and on request a reel's speech and the text shown on screen.

It uses Python's standard library and two short Swift scripts. It installs nothing and needs
no API key.

## What it does

1. Fetches `https://www.instagram.com/p/<shortcode>/embed/captioned/` with no cookies and a
   non-browser User-Agent, then parses the caption, account name, links and media address.
2. With `--media`, saves the image or video.
3. With `--transcribe`, transcribes a reel's speech using macOS's `SpeechTranscriber`.
4. With `--screen-text`, reads the text in an image, or in a reel's frames sampled once a second,
   using the Vision framework.
5. Writes each file with its SHA-256 hash and a `record.json` that lists what was read and what
   was not.

Speech and screen text are recognized on the Mac. No audio or image is sent anywhere.

## Requirements

- Python 3.11 or later for the caption capture. It uses nothing specific to macOS, but it has
  been run only on macOS.
- macOS 26 or later with the Xcode command line tools for `--transcribe` and `--screen-text`.
- For `--transcribe`, the English (US) dictation assets, which macOS installs when dictation is
  set up for that language. Transcription is English only.

## Use

As a skill, copy `skills/instagram-capture/` into your agent's skills directory. For Claude Code
that is `~/.claude/skills/`.

Directly:

```bash
python3 skills/instagram-capture/scripts/fetch_instagram.py --transcribe --screen-text \
  https://www.instagram.com/reel/<shortcode>/
```

Output goes to `./instagram-captures/<shortcode>/`, or to the directory given with `--out`:

| File | Content |
|---|---|
| `embed.html` | The page as fetched |
| `caption.txt` | The caption text |
| `media.mp4` or `media.jpg` | The video or image, when requested |
| `transcript.txt` | Recognized speech, when there was any |
| `screen-text.txt` | Each distinct line of on-screen text, under the time it first appeared |
| `record.json` | Addresses, retrieval time, hashes, statuses and omissions |

Capturing a post again replaces the files from the earlier capture, so a directory never mixes
two captures. If the request for the embed page fails, the earlier capture stays in place. A URL
that names a post already given in the same run is listed under `duplicates` and not fetched
again. On a filesystem that ignores letter case, two shortcodes that differ only in case would
share a directory; the second is refused with an error.

The command prints the same records as JSON. It exits 0 only if every post gave a caption, no
media download failed and no requested reading failed. It exits 1 otherwise, and 2 for a
rejected URL or a failed request for the embed page. Recognizing no speech or no text is not a
failure.

## Limits

- The embed page is undocumented. Instagram can change or withdraw it. A browser User-Agent
  sent without the matching `Sec-Fetch-*` headers receives an empty page, which is why the
  script identifies itself as a plain client. There are unverified reports that it returns a login
  shell from some data-center and VPN addresses.
- Testing was narrow. On 2026-12-23 it captured twelve of twelve public posts: seven reels and
  five single-image posts, from one home connection. No carousel was tested; the script records
  a carousel's later slides as not captured.
- Readings are machine output. The transcript misheard product names in testing. Screen text
  repeats lines with small errors on scrolling screens and can miss text shown for under a
  second. Neither is checked against the video.
- A video with no audio track is reported as a failed transcript, because the audio conversion
  fails; it is not told apart from a damaged file.
- Each local tool run stops after ten minutes. Screen text on a long video is expected to hit
  that limit and be reported as failed; the longest video read in testing was 98 seconds.
- The downloaded image or video is decoded by macOS's ImageIO and AVFoundation with no sandbox
  around them. Capture only posts you would be willing to open in an ordinary viewer.
- A media download is abandoned after ten minutes and at 300 MB.
- The publication date, comments, and private or login-only posts are not captured.
- The Swift scripts have no automated tests. The unit tests cover the Python code and replace
  the Swift scripts with stand-ins; the Swift scripts were exercised only by the runs above.

## Terms of use

Instagram's [`robots.txt`](https://www.instagram.com/robots.txt) disallows automated access and
states that collecting data by automated means requires its written permission. This skill makes
one request per post you name, plus one for its media if you ask. It follows at most three
redirects, checks before each that the target is an Instagram address over HTTPS, and each one is
a further request. Whether your use is permitted
is for you to decide; read Instagram's terms first. Do not use it for bulk collection, and do not
republish what you capture without the rights to do so.

## Development

```bash
python3 -m unittest discover -s tests
```

The tests make no request to Instagram or any other outside host; one starts a server on the
loopback address. They have been run only on macOS.

## License

MIT. See [LICENSE](LICENSE).
