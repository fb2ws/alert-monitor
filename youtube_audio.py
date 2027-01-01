#!/usr/bin/env python3
"""Detect new YouTube channel uploads, download tiny audio files, and email them.

Designed for authorized personal use with public YouTube videos. The YouTube
Data API is used for detection; yt-dlp downloads only the specific unseen video.
"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import smtplib
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
import urllib.error
import urllib.request
import urllib.parse
from email.mime.audio import MIMEAudio
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.header import Header
from pathlib import Path

YOUTUBE_API_BASE = "https://www.googleapis.com/youtube/v3"
YOUTUBE_DATA_API_KEY = os.environ.get("YOUTUBE_DATA_API_KEY", "").strip()
YOUTUBE_API_TIMEOUT_SECONDS = 30
YOUTUBE_API_RETRIES = 5
YOUTUBE_API_BACKOFF_MAX_SECONDS = 30.0
YOUTUBE_API_RETRY_JITTER_SECONDS = 2.0
YOUTUBE_API_MAX_RESULTS = 15
CHANNELS = {
    "HKLocalTV": {
        "id": "UCzuzpkqcLSDmqnVpkksriow",
        "url": "https://www.youtube.com/@HKLocalTV/videos",
    },
    "Qiage": {
        "id": "UCwWgaLuFZBRB-dQQP7pxnbA",
        "url": "https://www.youtube.com/@qiage/videos",
    },
    "memeHongKong": {
        "id": "UCu_YquoQYKR3GpP82TO-zRw",
        "url": "https://www.youtube.com/@memehongkong/videos",
        "title_contains": "蕭若元",
        "title_excludes": ["書房"],
    },
    "WhirlingCloudsValley": {
        "id": "UCCVFgDdTfiGxQ695BxMBMUg",
        "url": "https://www.youtube.com/@WhirlingCloudsValley/videos",
        "title_contains": "Ch.",
    },
    "LionInvestment": {
        "id": "UCgyTp-zlMz6D-6BSB9yB62A",
        "url": "https://www.youtube.com/@Lion哥的投資世界/videos",
        "title_excludes": ["中文字幕", "有片", "廣東話"],
    },
    "PassionTimeshk2012": {
        "id": "UCoAf_IAZKhnUb0AajE5VSyA",
        "url": "https://www.youtube.com/@PassionTimeshk2012/videos",
        "title_contains": "大香港早晨",
        "title_excludes": ["精華"],
        "defer_live": True,
    },
    "hkpeanutscom": {
        "id": "UCsaaqRi_Y0a1-MmdHG7FypQ",
        "url": "https://www.youtube.com/@hkpeanutscom/streams",
        "title_contains": "大君伐",
        "title_requires_text_before": "| 大君伐",
        "live_only": True,
        "max_new_videos_per_run": 4,
    },
}
CHANNEL_SUBJECT_PREFIXES = {
    "HKLocalTV": "神駒",
    "Qiage": "港燦",
    "memeHongKong": "燈神",
    "WhirlingCloudsValley": "陶傑",
    "LionInvestment": "Liongor",
    "PassionTimeshk2012": "PassionTimes",
    "hkpeanutscom": "花生台",
}
STATE_PATH = Path(os.environ.get("YOUTUBE_STATE_FILE", "youtube_state.json"))
BOOTSTRAP_ALERT = os.environ.get("YOUTUBE_BOOTSTRAP_ALERT", "false").lower() == "true"
MAX_NEW_VIDEOS_PER_RUN = int(os.environ.get("YOUTUBE_MAX_NEW_PER_RUN", "3"))
DISABLED_CHANNELS = {
    value.strip().lstrip("@").casefold()
    for value in re.split(r"[\n,]", os.environ.get("YOUTUBE_DISABLED_CHANNELS", ""))
    if value.strip()
}
MAX_HISTORY = 100
MAX_UNAVAILABLE_RETRIES = 24  # About 6 hours with a 15-minute workflow schedule.
MAX_ATTACHMENT_BYTES = 24 * 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 15 * 60
USER_AGENT = "Mozilla/5.0 (compatible; PersonalYouTubeAudioMonitor/1.0)"
# Check SponsorBlock immediately for memeHongKong. Until timing samples exist,
# use the fallback wait. Afterwards, use median readiness time plus 30 minutes.
MEMEHONGKONG_SPONSORBLOCK_MAX_WAIT_HOURS = 3.8
MEMEHONGKONG_SEND_WITHOUT_SEGMENTS = True
# Set to False after choosing a satisfactory wait threshold. When enabled,
# timing samples are stored in youtube_state.json under memeHongKong.
MEMEHONGKONG_SPONSORBLOCK_STATS_ENABLED = True
# Keep a rolling recent-data window rather than allowing old videos to dilute
# the current SponsorBlock timing behavior indefinitely.
MEMEHONGKONG_SPONSORBLOCK_STATS_MAX_SAMPLES = 20
MEMEHONGKONG_SPONSORBLOCK_STATS_MIN_SAMPLES = 5
MEMEHONGKONG_SPONSORBLOCK_WAIT_BUFFER_HOURS = 10 / 60
SPONSORBLOCK_API_URL = "https://sponsor.ajay.app/api/skipSegments"
SPONSORBLOCK_TIMEOUT_SECONDS = 20
WHIRLINGCLOUDSVALLEY_TRIM_TAIL_SECONDS = 3 * 60 + 18
HKPEANUTSCOM_TRIM_HEAD_SECONDS = 90
HKPEANUTSCOM_TRIM_TAIL_SECONDS = 30
HONG_KONG_TIMEZONE = timezone(timedelta(hours=8), name="HKT")
METADATA_PAUSE_MIN = max(0.0, float(os.environ.get("YOUTUBE_METADATA_PAUSE_MIN", "3")))
METADATA_PAUSE_MAX = max(METADATA_PAUSE_MIN, float(os.environ.get("YOUTUBE_METADATA_PAUSE_MAX", "10")))


def log(message: str) -> None:
    print(f"[YOUTUBE] {message}", flush=True)


def log_rule() -> None:
    log("#" * 78)


def random_pause(label: str, minimum: float, maximum: float) -> None:
    """Throttle sequential requests without retrying or parallelizing them."""
    if maximum <= 0:
        return
    seconds = random.uniform(minimum, maximum)
    log(f"pause {seconds:.1f}s before {label}")
    time.sleep(seconds)


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {"channels": {}}
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("state is not an object")
        state.setdefault("channels", {})
        log(f"state loaded: {STATE_PATH} ({len(state['channels'])} channel entries)")
        return state
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(f"Cannot load {STATE_PATH}: {exc}") from exc


def save_state(state: dict) -> None:
    temporary = STATE_PATH.with_suffix(STATE_PATH.suffix + ".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, STATE_PATH)


def uploads_playlist_id(channel_id: str) -> str:
    """Convert a YouTube channel ID into its uploads playlist ID."""
    if not channel_id.startswith("UC") or len(channel_id) < 3:
        raise RuntimeError(f"Invalid YouTube channel ID: {channel_id}")
    return "UU" + channel_id[2:]


def youtube_api_json(endpoint: str, params: dict[str, str], context: str) -> dict:
    """Call the YouTube Data API with bounded retries for transient failures."""
    if not YOUTUBE_DATA_API_KEY:
        raise RuntimeError("YOUTUBE_DATA_API_KEY is missing")

    query = dict(params)
    query["key"] = YOUTUBE_DATA_API_KEY
    url = f"{YOUTUBE_API_BASE}/{endpoint}?{urllib.parse.urlencode(query)}"
    last_error = None
    for attempt in range(YOUTUBE_API_RETRIES):
        request = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=YOUTUBE_API_TIMEOUT_SECONDS) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, dict):
                raise RuntimeError(f"YouTube Data API returned a non-object response for {context}")
            return payload
        except urllib.error.HTTPError as exc:
            last_error = exc
            body = exc.read().decode("utf-8", errors="replace")
            retryable = exc.code in {429, 500, 502, 503, 504}
            if not retryable or attempt == YOUTUBE_API_RETRIES - 1:
                raise RuntimeError(
                    f"YouTube Data API request failed for {context}: HTTP {exc.code}: {body[-500:]}"
                ) from exc
            retry_after = 0.0
            try:
                retry_after = float(exc.headers.get("Retry-After", "0"))
            except (AttributeError, TypeError, ValueError):
                pass
            base_delay = max(retry_after, 2.0 ** attempt)
            delay = min(
                YOUTUBE_API_BACKOFF_MAX_SECONDS,
                base_delay + random.uniform(0.0, YOUTUBE_API_RETRY_JITTER_SECONDS),
            )
            log(
                f"YouTube Data API HTTP {exc.code} for {context}; "
                f"retrying in {delay:.1f}s ({attempt + 1}/{YOUTUBE_API_RETRIES - 1})"
            )
            time.sleep(delay)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt == YOUTUBE_API_RETRIES - 1:
                raise RuntimeError(f"YouTube Data API request failed for {context}: {exc}") from exc
            delay = min(
                YOUTUBE_API_BACKOFF_MAX_SECONDS,
                (2.0 ** attempt) + random.uniform(0.0, YOUTUBE_API_RETRY_JITTER_SECONDS),
            )
            log(
                f"YouTube Data API network error for {context}; "
                f"retrying in {delay:.1f}s ({attempt + 1}/{YOUTUBE_API_RETRIES - 1})"
            )
            time.sleep(delay)

    raise RuntimeError(f"YouTube Data API request failed for {context}: {last_error or 'no response'}")


def validate_youtube_api_key() -> None:
    """Validate the configured key without exposing its value in logs."""
    if not YOUTUBE_DATA_API_KEY:
        raise RuntimeError("YOUTUBE_DATA_API_KEY is missing")
    log("YouTube Data API: key is configured; value is hidden")
    validation_channel_id = CHANNELS["HKLocalTV"]["id"]
    payload = youtube_api_json(
        "channels",
        {"part": "id", "id": validation_channel_id},
        "API key validation",
    )
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise RuntimeError("API key was accepted but the validation channel was not returned")
    log("YouTube Data API: key validation succeeded; API access is working")


def fetch_feed(
    channel_id: str,
    live_only: bool = False,
    channel_name: str = "",
    defer_live: bool = False,
) -> list[dict]:
    """Fetch newest uploads, optionally classifying live-broadcast videos."""
    channel_label = channel_name or channel_id
    playlist_id = uploads_playlist_id(channel_id)
    payload = youtube_api_json(
        "playlistItems",
        {
            "part": "snippet",
            "playlistId": playlist_id,
            "maxResults": str(YOUTUBE_API_MAX_RESULTS),
        },
        f"channel {channel_label}",
    )
    entries = []
    for item in payload.get("items", []):
        snippet = item.get("snippet") or {}
        resource = snippet.get("resourceId") or {}
        video_id = str(resource.get("videoId") or "").strip()
        title = str(snippet.get("title") or "").strip()
        published = str(snippet.get("publishedAt") or "").strip()
        if video_id and title:
            entries.append({
                "id": video_id,
                "title": title,
                "published": published,
                "updated": published,
                "url": f"https://www.youtube.com/watch?v={video_id}",
            })
    log(f"{channel_label}: YouTube Data API connected; playlistItems.list returned {len(entries)} candidate(s)")
    if (live_only or defer_live) and entries:
        video_ids = ",".join(item["id"] for item in entries)
        live_payload = youtube_api_json(
            "videos",
            {
                "part": "liveStreamingDetails",
                "id": video_ids,
            },
            f"live-stream classification for {channel_label}",
        )
        live_details = {
            str(item.get("id") or "").strip(): item.get("liveStreamingDetails") or {}
            for item in live_payload.get("items", [])
            if isinstance(item, dict) and isinstance(item.get("liveStreamingDetails"), dict)
        }
        live_ids = set(live_details)
        log(
            f"{channel_label}: YouTube Data API connected; videos.list classified "
            f"{len(live_ids)} live-stream candidate(s) from {len(entries)} candidate(s)"
        )
        if live_only:
            entries = [item for item in entries if item["id"] in live_ids]
        elif defer_live:
            for item in entries:
                details = live_details.get(item["id"], {})
                item["active_live_candidate"] = bool(details) and not details.get("actualEndTime")
    if not entries:
        if live_only:
            return []
        raise RuntimeError(f"YouTube Data API returned no uploads for channel {channel_id}")
    return entries


def safe_filename(name: str) -> str:
    name = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", name).strip(" .")
    if not name:
        return "youtube-audio"
    # Linux limits a single filename to 255 UTF-8 bytes, not 255 characters.
    # Chinese characters commonly use three bytes, so character-only slicing
    # can still produce an invalidly long filename for FFmpeg.
    safe_bytes = name.encode("utf-8")[:120]
    name = safe_bytes.decode("utf-8", errors="ignore").rstrip(" .")
    return name or "youtube-audio"


def published_datetime(video: dict) -> datetime | None:
    """Parse a YouTube publication timestamp as an aware UTC datetime."""
    value = str(video.get("published") or "").strip()
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def hong_kong_published_text(video: dict) -> str:
    published = published_datetime(video)
    if published is None:
        return str(video.get("published") or "Unknown")
    return published.astimezone(HONG_KONG_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S HKT")


def video_age_hours(video: dict) -> float | None:
    published = published_datetime(video)
    if published is None:
        return None
    age = datetime.now(timezone.utc) - published
    return max(0.0, age.total_seconds() / 3600.0)


def sponsorblock_segments(video_id: str) -> list[dict] | None:
    """Return submitted SponsorBlock segments, or None when the API is unavailable."""
    query = urllib.parse.urlencode({"videoID": video_id})
    request = urllib.request.Request(
        f"{SPONSORBLOCK_API_URL}?{query}",
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=SPONSORBLOCK_TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # SponsorBlock uses 404 when no segments have been submitted for the
        # video. Other HTTP errors mean the availability check itself failed.
        if exc.code == 404:
            return []
        log(f"SponsorBlock API HTTP {exc.code} for {video_id}; will retry later")
        return None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        log(f"SponsorBlock API check failed for {video_id}: {exc}; will retry later")
        return None

    if not isinstance(payload, list):
        log(f"SponsorBlock API returned unexpected data for {video_id}; will retry later")
        return None
    return [segment for segment in payload if isinstance(segment, dict)]


def recent_sponsorblock_values(channel_state: dict) -> list[float]:
    """Return only the newest bounded window of valid timing samples."""
    samples = channel_state.get("sponsorblock_ready_hours", {})
    if not isinstance(samples, dict):
        return []
    values = []
    for value in list(samples.values())[-MEMEHONGKONG_SPONSORBLOCK_STATS_MAX_SAMPLES:]:
        try:
            values.append(float(value))
        except (TypeError, ValueError):
            continue
    return values


def effective_sponsorblock_wait_hours(channel_state: dict) -> float:
    """Return the current wait threshold from observed readiness statistics."""
    if not MEMEHONGKONG_SPONSORBLOCK_STATS_ENABLED:
        return MEMEHONGKONG_SPONSORBLOCK_MAX_WAIT_HOURS
    values = recent_sponsorblock_values(channel_state)
    if len(values) < MEMEHONGKONG_SPONSORBLOCK_STATS_MIN_SAMPLES:
        return MEMEHONGKONG_SPONSORBLOCK_MAX_WAIT_HOURS
    return statistics.median(values) + MEMEHONGKONG_SPONSORBLOCK_WAIT_BUFFER_HOURS


def meme_sponsorblock_decision(video: dict, channel_state: dict) -> str:
    """Return ready, wait, or send_without_segments for one memeHongKong video."""
    segments = sponsorblock_segments(video["id"])
    age_hours = video_age_hours(video)
    wait_hours = effective_sponsorblock_wait_hours(channel_state)
    if segments:
        log(f"memeHongKong: SponsorBlock ready for {video['id']} ({len(segments)} segment(s))")
        return "ready"

    if age_hours is None:
        log(f"memeHongKong: publication time unavailable for {video['id']}; processing without SponsorBlock segments")
        return "send_without_segments" if MEMEHONGKONG_SEND_WITHOUT_SEGMENTS else "wait"

    if age_hours >= wait_hours and MEMEHONGKONG_SEND_WITHOUT_SEGMENTS:
        log(
            f"memeHongKong: SponsorBlock has no segments for {video['id']} after "
            f"{age_hours:.1f} hour(s); dynamic wait was {wait_hours:.2f} hour(s); "
            "sending without SponsorBlock removal"
        )
        return "send_without_segments"

    log(
        f"memeHongKong: SponsorBlock not ready for {video['id']} "
        f"({age_hours:.1f}/{wait_hours:.2f} hour(s)); retrying later"
    )
    return "wait"


def record_sponsorblock_ready_sample(channel_state: dict, video: dict) -> None:
    """Store first-observed SponsorBlock readiness and log average/median latency."""
    if not MEMEHONGKONG_SPONSORBLOCK_STATS_ENABLED:
        return
    published = published_datetime(video)
    if published is None:
        log(f"memeHongKong: cannot record SponsorBlock timing for {video['id']} without publication time")
        return

    samples = channel_state.setdefault("sponsorblock_ready_hours", {})
    if video["id"] in samples:
        return

    elapsed_hours = max(0.0, (datetime.now(timezone.utc) - published).total_seconds() / 3600.0)
    samples[video["id"]] = round(elapsed_hours, 4)
    while len(samples) > MEMEHONGKONG_SPONSORBLOCK_STATS_MAX_SAMPLES:
        samples.pop(next(iter(samples)))

    values = [float(value) for value in samples.values()]
    average = statistics.mean(values)
    median = statistics.median(values)
    log(
        f"memeHongKong: SponsorBlock timing sample for {video['id']}: "
        f"{elapsed_hours:.2f} hour(s) from publication; "
        f"samples={len(values)}, average={average:.2f} hour(s), "
        f"median={median:.2f} hour(s)"
    )


def log_sponsorblock_timing_summary(channel_state: dict) -> None:
    """Log the current timing summary when instrumentation is enabled."""
    if not MEMEHONGKONG_SPONSORBLOCK_STATS_ENABLED:
        return
    samples = channel_state.get("sponsorblock_ready_hours", {})
    if not samples:
        return
    values = recent_sponsorblock_values(channel_state)
    if not values:
        return
    effective_wait = effective_sponsorblock_wait_hours(channel_state)
    log(
        f"memeHongKong: SponsorBlock timing summary: samples={len(values)}, "
        f"average={statistics.mean(values):.2f} hour(s), "
        f"median={statistics.median(values):.2f} hour(s), "
        f"max={max(values):.2f} hour(s), "
        f"active_wait={effective_wait:.2f} hour(s) "
        f"({'dynamic' if len(values) >= MEMEHONGKONG_SPONSORBLOCK_STATS_MIN_SAMPLES else 'fallback'}; "
        f"minimum samples={MEMEHONGKONG_SPONSORBLOCK_STATS_MIN_SAMPLES})"
    )


def run_command(args: list[str], timeout: int) -> None:
    log("Running: " + " ".join(args[:3]) + (" ..." if len(args) > 3 else ""))
    try:
        result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"command timed out after {timeout}s: {args[0]}") from exc
    if result.returncode != 0:
        tail = (result.stdout or "")[-2000:]
        raise RuntimeError(f"{args[0]} failed with exit code {result.returncode}: {tail}")


def yt_dlp_prefix() -> list[str]:
    """Return optional authentication arguments without logging cookie data."""
    cookie_file = os.environ.get("YOUTUBE_COOKIES_FILE", "").strip()
    if cookie_file:
        path = Path(cookie_file)
        if not path.is_file():
            raise RuntimeError(f"YOUTUBE_COOKIES_FILE does not exist: {cookie_file}")
        if path.stat().st_size == 0:
            raise RuntimeError("YOUTUBE_COOKIES_FILE is empty")
        first_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        if not any(line.startswith("# Netscape HTTP Cookie File") or line.startswith("# HTTP Cookie File") for line in first_lines[:3]):
            raise RuntimeError("YOUTUBE_COOKIES_FILE is not Netscape/Mozilla cookie-file format")
        return ["--cookies", cookie_file]
    return []


def inspect_video(video: dict) -> dict:
    """Read lightweight yt-dlp metadata before downloading any media."""
    if not shutil.which("yt-dlp"):
        raise RuntimeError("yt-dlp is not installed")
    random_pause(f"metadata inspection {video['id']}", METADATA_PAUSE_MIN, METADATA_PAUSE_MAX)
    args = [
        "yt-dlp", "--ignore-config", "--js-runtimes", "deno", *yt_dlp_prefix(),
        "--dump-single-json", "--skip-download", "--ignore-no-formats-error",
        "--no-playlist",
        "--no-warnings", video["url"],
    ]
    log(f"inspecting metadata: {video['id']}")
    try:
        result = subprocess.run(
            args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=120, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"metadata inspection timed out: {video['id']}") from exc
    if result.returncode != 0:
        raise RuntimeError(f"metadata inspection failed for {video['id']}: {(result.stdout or '')[-1200:]}")
    output = (result.stdout or "").strip()
    try:
        metadata = json.loads(output)
        if isinstance(metadata, dict):
            return metadata
    except json.JSONDecodeError:
        pass

    # yt-dlp normally emits one JSON object, but extractor diagnostics or a
    # challenge response can precede/follow it even with --no-warnings. Find
    # the first valid object instead of rejecting otherwise usable metadata.
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", output):
        try:
            candidate, _end = decoder.raw_decode(output[match.start():])
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict) and (candidate.get("id") or candidate.get("webpage_url")):
            log(f"metadata parser recovered JSON after yt-dlp diagnostic output: {video['id']}")
            return candidate

    tail = output[-1200:] if output else "<empty output>"
    raise RuntimeError(f"yt-dlp returned invalid metadata for {video['id']}: {tail}")


def video_skip_reason(metadata: dict) -> str | None:
    """Return a permanent/deferred skip reason, or None if downloadable."""
    # The /shorts/ URL is the reliable signal available from yt-dlp metadata.
    urls = [metadata.get("webpage_url", ""), metadata.get("original_url", "")]
    if any(re.search(r"youtube\.com/shorts/", url, re.IGNORECASE) for url in urls):
        return "short"

    live_status = str(metadata.get("live_status") or "").casefold()
    if live_status == "is_upcoming":
        # Do not add this ID to seen_ids. A later run can process it after the
        # premiere has finished and YouTube reports a completed recording.
        return "premiere"
    if metadata.get("is_live") is True or live_status == "is_live":
        # Do not add this ID to seen_ids. A later run can process the completed
        # recording once YouTube reports live_status=was_live/not_live.
        return "live"
    return None


def is_youtube_temporary_error(error: Exception) -> bool:
    """Recognize temporary YouTube access/status errors that should be retried."""
    text = str(error).casefold().replace("’", "'")
    bot_challenge = (
        "sign in to confirm" in text
        and "not a bot" in text
    )
    scheduled_premiere = "premieres in" in text or "premiere in" in text
    no_player_response = "failed to extract any player response" in text
    invalid_metadata = "yt-dlp returned invalid metadata" in text
    transient_network = any(marker in text for marker in (
        "network is unreachable",
        "connection reset by peer",
        "connection refused",
        "connection timed out",
        "temporary failure in name resolution",
        "name or service not known",
        "failed to establish a new connection",
    ))
    return (
        bot_challenge
        or scheduled_premiere
        or no_player_response
        or invalid_metadata
        or transient_network
    )


def is_youtube_retryable_unavailable_error(error: Exception) -> bool:
    """Identify rate limits and availability responses worth retrying later."""
    text = str(error).casefold().replace("’", "'")
    return (
        "http error 429" in text
        or "too many requests" in text
        or "video unavailable" in text
        or "this content isn't available" in text
        or "requested format is not available" in text
    )


def is_temporary_email_delivery_error(error: Exception) -> bool:
    """Recognize temporary SMTP/Gmail rejection responses that should defer."""
    text = str(error).casefold().replace("’", "'")
    return (
        "451" in text
        and any(marker in text for marker in ("smtp", "gsmtp", "mail server", "temporarily rejected"))
    ) or "4.3.0 mail server temporarily rejected" in text


def is_temporary_detection_error(error: Exception) -> bool:
    """Return whether a temporary YouTube Data API failure should defer one channel."""
    text = str(error).casefold()
    return any(marker in text for marker in (
        "youtube data api request failed",
        "http 429", "http 500", "http 502", "http 503", "http 504",
        "timed out", "temporary failure", "urlopen error",
        "connection reset", "network is unreachable",
    ))


def download_thumbnail(video: dict, metadata: dict, workdir: Path) -> Path | None:
    """Download the best available YouTube thumbnail for MP3 album art.

    Album art is helpful but must not prevent an otherwise valid audio alert
    from being delivered when YouTube's thumbnail endpoint is unavailable.
    """
    thumbnail_url = str(metadata.get("thumbnail") or "").strip()
    if not thumbnail_url:
        thumbnail_url = f"https://i.ytimg.com/vi/{video['id']}/hqdefault.jpg"
    thumbnail_path = workdir / "thumbnail"
    request = urllib.request.Request(thumbnail_url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            thumbnail_bytes = response.read()
        if not thumbnail_bytes:
            raise RuntimeError("thumbnail response was empty")
        thumbnail_path.write_bytes(thumbnail_bytes)
        log(f"downloaded thumbnail: {video['id']} | {len(thumbnail_bytes):,} bytes")
        return thumbnail_path
    except Exception as exc:
        log(f"WARNING thumbnail unavailable for {video['id']}; sending MP3 without album art: {exc}")
        return None


def create_audio(
    video: dict,
    metadata: dict,
    workdir: Path,
    trim_head_seconds: int = 0,
    trim_tail_seconds: int = 0,
    id3_title: str | None = None,
) -> Path:
    if not shutil.which("yt-dlp"):
        raise RuntimeError("yt-dlp is not installed")
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg is not installed")

    source_template = str(workdir / "source.%(ext)s")
    run_command(
        [
            "yt-dlp", "--ignore-config", "--js-runtimes", "deno", *yt_dlp_prefix(),
            "--no-playlist",
            "--no-part",
            "--no-write-info-json",
            "--no-write-thumbnail",
            "--restrict-filenames",
            # Select any available audio source. The later FFmpeg step always
            # converts it to mono 32 kbps MP3, so a strict worst-audio format
            # selector provides no benefit and can fail when YouTube exposes
            # only a restricted client-specific format set.
            "--format", "bestaudio/best",
            "--sponsorblock-remove", "all",
            "--output", source_template,
            video["url"],
        ],
        DOWNLOAD_TIMEOUT_SECONDS,
    )
    sources = [p for p in workdir.glob("source.*") if p.is_file() and p.suffix not in {".part", ".ytdl"}]
    if len(sources) != 1:
        raise RuntimeError(f"expected one downloaded source, found {len(sources)}")

    source = sources[0]
    if source.stat().st_size == 0:
        raise RuntimeError("yt-dlp produced an empty audio file")
    log(f"downloaded source: {video['id']} | {source.suffix.lstrip('.').upper()} | {source.stat().st_size:,} bytes")

    thumbnail = download_thumbnail(video, metadata, workdir)
    output = workdir / f"{safe_filename(video['title'])}.mp3"
    duration = metadata.get("duration")
    try:
        duration = float(duration)
    except (TypeError, ValueError):
        duration = 0.0
    requested_trim_seconds = trim_head_seconds + trim_tail_seconds
    can_trim = requested_trim_seconds > 0 and duration > requested_trim_seconds
    keep_seconds = duration - requested_trim_seconds if can_trim else 0.0
    # Convert to a small, broadly compatible speech-oriented MP3 so Gmail's
    # encoded attachment remains well below its 25 MB message limit.
    ffmpeg_args = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
    ]
    if can_trim and trim_head_seconds > 0:
        # Input seeking trims only the audio source; placing -ss after the
        # thumbnail input can discard the single-frame attached picture.
        ffmpeg_args.extend(["-ss", f"{trim_head_seconds:.3f}"])
    ffmpeg_args.extend(["-i", str(source)])
    if thumbnail:
        ffmpeg_args.extend([
            "-i", str(thumbnail),
            "-map", "0:a:0",
            "-map", "1:v:0",
            "-c:v", "mjpeg",
            "-disposition:v:0", "attached_pic",
        ])
    else:
        ffmpeg_args.extend(["-map", "0:a:0"])
    trim_head_applied = 0
    trim_tail_applied = 0
    if can_trim:
        if trim_head_seconds > 0:
            trim_head_applied = trim_head_seconds
        if trim_tail_seconds > 0:
            ffmpeg_args.extend(["-t", f"{keep_seconds:.3f}"])
            trim_tail_applied = trim_tail_seconds
        log(
            f"trimming {trim_head_applied}s from start and {trim_tail_applied}s from end "
            f"of {video['id']} | duration={duration:.1f}s | keeping={keep_seconds:.1f}s"
        )
    elif requested_trim_seconds > 0:
        log(
            f"trim skipped for {video['id']} | duration={duration:.1f}s is not longer "
            f"than requested {requested_trim_seconds}s"
        )
    ffmpeg_args.extend([
        "-vn" if not thumbnail else "-map_metadata", "-1",
        "-ac", "1", "-ar", "22050",
        "-codec:a", "libmp3lame", "-b:a", "32k", str(output),
    ])
    if id3_title:
        # Write a UTF-8 ID3v2 title while keeping the attachment filename
        # ASCII-safe for the hkpeanuts iPhone/VLC compatibility workaround.
        ffmpeg_args[-1:-1] = [
            "-id3v2_version", "3",
            "-write_id3v1", "1",
            "-metadata", f"title={id3_title}",
            "-metadata:s:a:0", f"title={id3_title}",
        ]
    run_command(ffmpeg_args, 10 * 60)
    if not output.exists() or output.stat().st_size == 0:
        raise RuntimeError("FFmpeg produced no audio file")
    if output.stat().st_size > MAX_ATTACHMENT_BYTES:
        raise RuntimeError(f"converted audio is {output.stat().st_size} bytes, above the 24 MB safety limit")
    log(
        f"converted: {video['id']} | MP3 mono 32k | {output.stat().st_size:,} bytes | "
        f"album_art={'yes' if thumbnail else 'no'} | "
        f"head_trim={trim_head_applied}s | tail_trim={trim_tail_applied}s | "
        f"id3_title={'yes' if id3_title else 'no'}"
    )
    return output


def send_email(channel_name: str, video: dict, audio_path: Path) -> None:
    user = os.environ.get("EMAIL_USER")
    password = os.environ.get("EMAIL_PASS")
    raw_recipients = os.environ.get("RECEIVER_EMAILS", "")
    recipients = [value.strip() for value in re.split(r"[,;\n]+", raw_recipients) if value.strip()]
    if not user or not password or not recipients:
        raise RuntimeError("EMAIL_USER, EMAIL_PASS, and RECEIVER_EMAILS are required for YouTube alerts")

    message = MIMEMultipart()
    subject_prefix = CHANNEL_SUBJECT_PREFIXES.get(channel_name, channel_name)
    subject_title = re.sub(r"[\r\n]+", " ", str(video.get("title") or "YouTube video")).strip()
    message["Subject"] = f"{subject_prefix}: {subject_title}"
    message["From"] = user
    message["To"] = ", ".join(recipients)
    message["X-Alert-Monitor"] = "youtube-audio"

    published = hong_kong_published_text(video)
    body = (
        f"Video: {video['url']}\n"
        f"Published: {published}\n\n"
        "A small speech-oriented audio file is attached.\n"
        "Format: MP3, mono, 32 kbps\n"
    )
    message.attach(MIMEText(body, "plain", "utf-8"))
    with audio_path.open("rb") as audio_file:
        if audio_path.suffix.lower() != ".mp3":
            raise RuntimeError(f"expected an MP3 attachment, got {audio_path.name}")
        attachment = MIMEAudio(audio_file.read(), _subtype="mpeg")
    if channel_name == "hkpeanutscom":
        # iPhone Mail still fails to decode the Chinese filename for this
        # channel only. Use the proven ASCII fallback for hkpeanuts while
        # retaining Chinese filenames for every other channel.
        title_filename = f"youtube-{video['id']}.mp3"
        attachment.add_header("Content-Disposition", "attachment", filename=title_filename)
    else:
        # Other channels retain their Chinese title filenames using explicit
        # RFC2047 encoding instead of Python's problematic filename* form.
        title_filename = f"{safe_filename(str(video.get('title') or 'youtube-audio'))}.mp3"
        encoded_filename = Header(title_filename, "utf-8").encode()
        attachment["Content-Disposition"] = f'attachment; filename="{encoded_filename}"'
    message.attach(attachment)

    log(f"sending email: {channel_name} | {video['id']} | attachment={title_filename}")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
        server.login(user, password)
        refused = server.sendmail(user, recipients, message.as_string())
    if refused:
        refused_addresses = ", ".join(sorted(refused))
        raise RuntimeError(f"Gmail refused recipient(s): {refused_addresses}")
    log(f"email accepted: {channel_name} | {video['id']}")


def title_waiting_for_edit(video: dict, config: dict) -> bool:
    """Return whether a configured title marker still lacks its leading text."""
    marker = str(config.get("title_requires_text_before") or "").strip()
    if not marker:
        return False
    title = str(video.get("title") or "")
    position = title.casefold().find(marker.casefold())
    return position >= 0 and not title[:position].strip()


def process_channel(state: dict, channel_name: str, config: dict) -> None:
    live_only = bool(config.get("live_only"))
    defer_live = bool(config.get("defer_live"))
    channel_max_new = max(1, int(config.get("max_new_videos_per_run", MAX_NEW_VIDEOS_PER_RUN)))
    channel_state = state["channels"].setdefault(channel_name, {"seen_ids": []})
    was_disabled = (
        channel_state.get("disabled") is True
        or channel_state.get("status") == "disabled by YOUTUBE_DISABLED_CHANNELS"
    )
    feed_items = fetch_feed(
        config["id"],
        live_only=live_only,
        channel_name=channel_name,
        defer_live=defer_live,
    )
    if not feed_items:
        if live_only:
            channel_state["disabled"] = False
            channel_state["status"] = "no live-stream candidates"
            log(f"{channel_name}: no live-stream candidates")
            return
        raise RuntimeError("YouTube Data API returned no channel uploads")

    channel_state["disabled"] = False
    retry_counts = channel_state.setdefault("retry_counts", {})
    email_retry_counts = channel_state.setdefault("email_retry_counts", {})
    if channel_name == "memeHongKong":
        log_sponsorblock_timing_summary(channel_state)
    fresh_baseline = was_disabled
    if fresh_baseline:
        channel_state["seen_ids"] = []
        channel_state["retry_counts"] = {}
        retry_counts = channel_state["retry_counts"]
        log(
            f"{channel_name}: re-enabled after being disabled; current candidates will be marked "
            "seen without email"
        )
    seen = set(channel_state.get("seen_ids", []))
    initializing = not seen
    title_filter = config.get("title_contains", "").strip()
    configured_excludes = config.get("title_excludes", [])
    if isinstance(configured_excludes, str):
        configured_excludes = [configured_excludes]
    title_excludes = [term.strip() for term in configured_excludes if term.strip()]
    if live_only:
        log(f"{channel_name}: live-stream-only API filter enabled")
    waiting_for_title_edit = [
        item for item in feed_items
        if title_waiting_for_edit(item, config)
    ]
    matching = [
        item for item in feed_items
        if (not title_filter or title_filter.casefold() in item["title"].casefold())
        and all(term.casefold() not in item["title"].casefold() for term in title_excludes)
        and item not in waiting_for_title_edit
    ]
    skipped = [item for item in feed_items if item not in matching and item not in waiting_for_title_edit]
    if title_filter:
        log(f"{channel_name}: title filter={title_filter!r} | matched={len(matching)} | skipped={len(skipped)}")
    elif title_excludes:
        log(f"{channel_name}: title exclusions={title_excludes!r} | matched={len(matching)} | skipped={len(skipped)}")
    if waiting_for_title_edit:
        log(
            f"{channel_name}: deferred {len(waiting_for_title_edit)} video(s) because the title "
            "is still awaiting text before the configured marker; will retry later"
        )
    if title_filter or title_excludes:
        # Permanently remember non-matching uploads. They never enter the
        # email queue and should not be reconsidered on every later run.
        skipped_new_ids = {item["id"] for item in skipped if item["id"] not in seen}
        if skipped_new_ids:
            seen.update(skipped_new_ids)
            channel_state["seen_ids"] = list(seen)[-MAX_HISTORY:]
            channel_state["skipped_ids_count"] = channel_state.get("skipped_ids_count", 0) + len(skipped_new_ids)
            log(f"{channel_name}: permanently skipped {len(skipped_new_ids)} non-matching video(s)")
            save_state(state)

    if initializing and not BOOTSTRAP_ALERT:
        # First run is a baseline for every upload, including filtered-out
        # videos. Do not email historical matches. Active live candidates are
        # retained when a channel explicitly uses deferred-live handling so
        # they can be retried after the broadcast becomes a normal video.
        baseline_items = [
            item for item in feed_items
            if not (defer_live and item.get("active_live_candidate"))
            and item not in waiting_for_title_edit
        ]
        seen.update(item["id"] for item in baseline_items)
        channel_state["seen_ids"] = list(seen)[-MAX_HISTORY:]
        channel_state["latest_id"] = feed_items[0]["id"]
        channel_state["latest_title"] = feed_items[0]["title"]
        if fresh_baseline:
            channel_state["status"] = (
                f"fresh baseline initialized with {len(baseline_items)} current item(s); "
                f"deferred {len(feed_items) - len(baseline_items)} active live candidate(s); no email sent"
            )
        else:
            channel_state["status"] = (
                f"initialized with {len(baseline_items)} existing item(s); "
                f"deferred {len(feed_items) - len(baseline_items)} active live candidate(s); no email sent"
            )
        save_state(state)
        log(f"{channel_name}: {channel_state['status']}")
        return
    log(
        f"{channel_name}: feed={len(feed_items)} | latest={feed_items[0]['id']} "
        f"| {feed_items[0]['title']} | seen={len(seen)}"
    )
    if not seen and BOOTSTRAP_ALERT:
        # Explicit test/opt-in mode: process the newest item first.
        unseen = [item for item in matching if item["id"] not in seen][:channel_max_new]
    else:
        # Normal mode processes a backlog oldest-first so delivery order is
        # chronological when more than one upload is waiting.
        unseen = [item for item in reversed(matching) if item["id"] not in seen]

    if unseen and channel_name == "memeHongKong":
        eligible = []
        waiting_count = 0
        for item in unseen:
            decision = meme_sponsorblock_decision(item, channel_state)
            if decision == "wait":
                waiting_count += 1
            else:
                if decision == "ready":
                    record_sponsorblock_ready_sample(channel_state, item)
                    save_state(state)
                eligible.append(item)
        if waiting_count:
            log(
                f"{channel_name}: deferred {waiting_count} video(s) because SponsorBlock "
                f"has not submitted segments yet; max wait="
                f"{effective_sponsorblock_wait_hours(channel_state):.2f} hour(s)"
            )
        unseen = eligible

    log(f"{channel_name}: matching={len(matching)} | unseen_matching={len(unseen)}")
    if not unseen:
        channel_state["status"] = "no new videos"
        log(f"{channel_name}: no new videos")
        return

    log(f"{channel_name}: queued={len(unseen)}; this run will process up to {channel_max_new}")
    processed = 0
    deferred = 0
    deferred_premieres = 0
    deferred_live = 0
    for video in unseen[:channel_max_new]:
        log(f"{channel_name}: processing {video['id']} | {video['title']}")
        try:
            metadata = inspect_video(video)
            skip_reason = video_skip_reason(metadata)
            if skip_reason == "short":
                seen.add(video["id"])
                channel_state["skipped_shorts_count"] = channel_state.get("skipped_shorts_count", 0) + 1
                channel_state["seen_ids"] = list(seen)[-MAX_HISTORY:]
                channel_state["status"] = f"skipped Short: {video['id']}"
                save_state(state)
                log(f"{channel_name}: skipped Short {video['id']} (recorded permanently)")
                continue
            if skip_reason in {"premiere", "live"}:
                if skip_reason == "premiere":
                    deferred_premieres += 1
                else:
                    deferred_live += 1
                channel_state["status"] = f"deferred {skip_reason}: {video['id']}"
                save_state(state)
                log(f"{channel_name}: deferred {skip_reason} {video['id']} (will retry later)")
                continue
            with tempfile.TemporaryDirectory(prefix="youtube-audio-") as temporary_dir:
                trim_tail_seconds = (
                    WHIRLINGCLOUDSVALLEY_TRIM_TAIL_SECONDS
                    if channel_name == "WhirlingCloudsValley"
                    else HKPEANUTSCOM_TRIM_TAIL_SECONDS
                    if channel_name == "hkpeanutscom"
                    else 0
                )
                trim_head_seconds = (
                    HKPEANUTSCOM_TRIM_HEAD_SECONDS
                    if channel_name == "hkpeanutscom"
                    else 0
                )
                audio_path = create_audio(
                    video,
                    metadata,
                    Path(temporary_dir),
                    trim_head_seconds=trim_head_seconds,
                    trim_tail_seconds=trim_tail_seconds,
                    id3_title=video.get("title") if channel_name == "hkpeanutscom" else None,
                )
                audio_bytes = audio_path.stat().st_size
                send_email(channel_name, video, audio_path)
        except Exception as exc:
            if is_temporary_email_delivery_error(exc):
                email_retry_count = int(email_retry_counts.get(video["id"], 0)) + 1
                email_retry_counts[video["id"]] = email_retry_count
                channel_state["status"] = (
                    f"deferred temporary email delivery failure for {video['id']} "
                    f"(retry {email_retry_count})"
                )
                save_state(state)
                log(
                    f"{channel_name}: WARNING deferred {video['id']} because Gmail temporarily "
                    f"rejected the message (451); retry {email_retry_count} remains enabled; "
                    "workflow will not be marked failed"
                )
                continue
            if is_youtube_retryable_unavailable_error(exc):
                retry_count = int(retry_counts.get(video["id"], 0)) + 1
                if retry_count >= MAX_UNAVAILABLE_RETRIES:
                    seen.add(video["id"])
                    retry_counts.pop(video["id"], None)
                    channel_state["seen_ids"] = list(seen)[-MAX_HISTORY:]
                    channel_state["skipped_unavailable_count"] = channel_state.get("skipped_unavailable_count", 0) + 1
                    channel_state["status"] = (
                        f"permanently skipped unavailable video {video['id']} "
                        f"after {MAX_UNAVAILABLE_RETRIES} retries"
                    )
                    save_state(state)
                    log(
                        f"{channel_name}: permanently skipped {video['id']} after "
                        f"{MAX_UNAVAILABLE_RETRIES} unavailable/rate-limit retries"
                    )
                else:
                    retry_counts[video["id"]] = retry_count
                    channel_state["status"] = (
                        f"deferred unavailable/rate-limited video {video['id']} "
                        f"(retry {retry_count}/{MAX_UNAVAILABLE_RETRIES})"
                    )
                    save_state(state)
                    log(
                        f"{channel_name}: WARNING deferred {video['id']} due to YouTube "
                        f"429/unavailable response; retry {retry_count}/{MAX_UNAVAILABLE_RETRIES}; "
                        "workflow will not be marked failed"
                    )
                continue
            if is_youtube_temporary_error(exc):
                deferred += 1
                channel_state["status"] = f"deferred YouTube bot challenge: {video['id']}"
                save_state(state)
                log(
                    f"{channel_name}: WARNING deferred {video['id']} because YouTube "
                    "returned a temporary access or player-extraction status; "
                    "retry remains enabled; "
                    "workflow will not be marked failed"
                )
                continue
            log(f"{channel_name}: FAILED {video['id']} | retry will remain enabled | {exc}")
            raise RuntimeError(f"{channel_name} video {video['id']} failed: {exc}") from exc

        # Checkpoint after every successful delivery. If a later video fails,
        # earlier successful emails are not sent again on the next run.
        seen.add(video["id"])
        retry_counts.pop(video["id"], None)
        email_retry_counts.pop(video["id"], None)
        processed += 1
        channel_state["seen_ids"] = list(seen)[-MAX_HISTORY:]
        channel_state["latest_id"] = video["id"]
        channel_state["latest_title"] = video["title"]
        channel_state["latest_url"] = video["url"]
        channel_state["latest_bytes"] = audio_bytes
        channel_state["status"] = f"delivered {processed} video(s) this run"
        save_state(state)
        log(f"{channel_name}: delivered and checkpointed {video['id']}")

    channel_state["seen_ids"] = list(seen)[-MAX_HISTORY:]
    deferred_parts = []
    if deferred_premieres:
        deferred_parts.append(f"deferred {deferred_premieres} premiere(s)")
    if deferred_live:
        deferred_parts.append(f"deferred {deferred_live} live video(s)")
    if deferred:
        deferred_parts.append(f"deferred {deferred} temporary access issue(s)")
    if deferred_parts:
        delivery = f"sent {processed} new audio email(s)" if processed else "no email sent"
        channel_state["status"] = f"{delivery}; {'; '.join(deferred_parts)}"
    else:
        channel_state["status"] = f"sent {processed} new audio email(s)"


def main() -> int:
    state = load_state()
    log_rule()
    log("YOUTUBE AUDIO MONITOR - RUN START")
    log_rule()
    log(
        f"run started: channels={','.join(CHANNELS)} | "
        f"disabled={','.join(sorted(DISABLED_CHANNELS)) or 'none'} | "
        "reenable_baseline=automatic | "
        f"bootstrap={BOOTSTRAP_ALERT} | max_per_channel={MAX_NEW_VIDEOS_PER_RUN}"
    )
    try:
        validate_youtube_api_key()
    except Exception as exc:
        log(f"YouTube Data API: key validation FAILED; {exc}")
        return 1
    failures = []
    channel_items = list(CHANNELS.items())
    total_channels = len(channel_items)
    for index, (channel_name, config) in enumerate(channel_items, start=1):
        log_rule()
        log(f"CHANNEL {index}/{total_channels}: {channel_name}")
        log_rule()
        if channel_name.casefold() in DISABLED_CHANNELS:
            channel_state = state["channels"].setdefault(channel_name, {})
            channel_state["disabled"] = True
            channel_state["status"] = "disabled by YOUTUBE_DISABLED_CHANNELS"
            log(f"{channel_name}: disabled; feed not checked and no email sent")
            continue
        try:
            process_channel(state, channel_name, config)
        except Exception as exc:
            channel_state = state["channels"].setdefault(channel_name, {})
            if is_temporary_detection_error(exc):
                channel_state["status"] = f"deferred temporary YouTube Data API outage: {exc}"
                log(f"{channel_name}: WARNING deferred because YouTube Data API was temporarily unavailable: {exc}")
            else:
                failures.append(f"{channel_name}: {type(exc).__name__}: {exc}")
                channel_state["status"] = f"ERROR: {type(exc).__name__}: {exc}"
                log(f"{channel_name}: ERROR: {exc}")
    save_state(state)
    log_rule()
    log("RUN SUMMARY")
    log_rule()
    for channel_name in CHANNELS:
        channel_state = state["channels"].get(channel_name, {})
        log(f"{channel_name}: {channel_state.get('status', 'not processed')}")
    log_rule()
    log("YOUTUBE AUDIO MONITOR - RUN END")
    log_rule()
    if failures:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
