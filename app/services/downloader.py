import asyncio
import fcntl
import hashlib
import json
import logging
import os
import re
import threading
from typing import Optional

import shutil
import tempfile
import uuid
from contextlib import contextmanager

# pyrefly: ignore [missing-import]
import httpx
import yt_dlp as _raw_yt_dlp

logger = logging.getLogger(__name__)


@contextmanager
def _cookiefile_lock(cookiefile: str):
    lock_file = open(cookiefile + ".lock", "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(lock_file, fcntl.LOCK_UN)
        lock_file.close()


_ydl_init_lock = threading.Lock()
_ydl_initialized = False


@contextmanager
def YoutubeDL(opts: dict):
    global _ydl_initialized
    cookiefile = opts.get("cookiefile")
    temp_path = None
    if cookiefile and os.path.isfile(cookiefile):
        temp_dir = tempfile.gettempdir()
        temp_path = os.path.join(temp_dir, f"cookies_{uuid.uuid4().hex}.txt")
        try:
            with _cookiefile_lock(cookiefile):
                shutil.copy2(cookiefile, temp_path)
            os.chmod(temp_path, 0o600)
            opts = {**opts, "cookiefile": temp_path}
            logger.debug("Copied cookies to temporary path: %s", temp_path)
        except Exception as e:
            logger.error("Failed to copy cookies to temp path: %s", e)
    try:
        # Serialize the very first YoutubeDL init so yt-dlp plugins aren't registered twice concurrently
        if not _ydl_initialized:
            with _ydl_init_lock:
                if not _ydl_initialized:
                    ydl = _raw_yt_dlp.YoutubeDL(opts)
                    _ydl_initialized = True
                else:
                    ydl = _raw_yt_dlp.YoutubeDL(opts)
        else:
            ydl = _raw_yt_dlp.YoutubeDL(opts)
        with ydl as ydl_ctx:
            yield ydl_ctx
    finally:
        if temp_path and os.path.exists(temp_path):
            if cookiefile and os.path.getsize(temp_path) > 0:
                try:
                    with _cookiefile_lock(cookiefile):
                        shutil.copy2(temp_path, cookiefile)
                    logger.debug("Persisted refreshed cookies back to %s", cookiefile)
                except Exception as e:
                    logger.warning("Failed to persist refreshed cookies to %s: %s", cookiefile, e)
            try:
                os.remove(temp_path)
                logger.debug("Removed temporary cookies file: %s", temp_path)
            except Exception as e:
                logger.warning("Failed to remove temporary cookies file %s: %s", temp_path, e)


_BOT_ERROR_MARKERS = (
    "sign in to confirm",
    "not a bot",
    "login_required",
    "the page needs to be reloaded",
    "cookies are no longer valid",
    "http error 403",
)


def is_bot_or_cookie_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _BOT_ERROR_MARKERS)


def build_fallback_opts(base_opts: dict, attempt: int) -> dict | None:
    """Return fallback yt-dlp options when YouTube triggers bot/cookie checks."""
    if attempt == 1:
        ea = dict(base_opts.get("extractor_args") or {})
        ea["youtube"] = {
            **(ea.get("youtube") or {}),
            "player_client": ["tv_embedded", "web_embedded", "android_vr"],
        }
        return {**base_opts, "extractor_args": ea}
    if attempt == 2 and base_opts.get("cookiefile"):
        stripped = {k: v for k, v in base_opts.items() if k != "cookiefile"}
        ea = dict(stripped.get("extractor_args") or {})
        ea["youtube"] = {
            **(ea.get("youtube") or {}),
            "player_client": ["android_vr", "tv_embedded"],
        }
        return {**stripped, "extractor_args": ea}
    return None


def _extract_with_fallback(opts: dict, url: str, download: bool = False):
    cur_opts = opts
    attempt = 0
    while True:
        try:
            with YoutubeDL(cur_opts) as ydl:
                return ydl.extract_info(url, download=download)
        except Exception as exc:
            attempt += 1
            nxt = build_fallback_opts(opts, attempt) if is_bot_or_cookie_error(exc) else None
            if not nxt:
                raise
            logger.warning(
                "yt-dlp bot/cookie error on %s (attempt %d): %s — retrying with fallback",
                url,
                attempt,
                str(exc)[:180],
            )
            cur_opts = nxt


def _ydl_base() -> dict:
    from app.config.settings import settings
    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "remote_components": ["ejs:github"],
        "extractor_args": {
            "youtubepot-bgutilhttp": {
                "base_url": [settings.BGUTIL_PROVIDER_URL],
            }
        },
    }
    if settings.COOKIES_FILE and os.path.isfile(settings.COOKIES_FILE) and os.path.getsize(settings.COOKIES_FILE) > 0:
        opts["cookiefile"] = settings.COOKIES_FILE
    elif settings.COOKIES_FILE:
        logger.warning(
            "COOKIES_FILE=%s is set but is missing, empty, or not a regular file — proceeding without cookies",
            settings.COOKIES_FILE,
        )
    elif settings.COOKIES_FROM_BROWSER:
        opts["cookiesfrombrowser"] = (settings.COOKIES_FROM_BROWSER,)
    if settings.USER_AGENT:
        opts["user_agent"] = settings.USER_AGENT
    if settings.PROXY_URL:
        opts["proxy"] = settings.PROXY_URL
    return opts


_download_locks: dict[str, asyncio.Lock] = {}
_info_cache: dict[str, tuple[float, dict]] = {}
_INFO_TTL = 300

PLATFORM_PATTERNS: dict[str, list[str]] = {
    "youtube": [r"youtube\.com", r"youtu\.be"],
    "instagram": [r"instagram\.com"],
    "facebook": [r"facebook\.com", r"fb\.watch"],
    "tiktok": [r"tiktok\.com"],
    "twitter": [r"twitter\.com", r"x\.com"],
    "reddit": [r"reddit\.com"],
    "vimeo": [r"vimeo\.com"],
    "dailymotion": [r"dailymotion\.com"],
}


def detect_platform(url: str) -> str:
    for platform, patterns in PLATFORM_PATTERNS.items():
        for pat in patterns:
            if re.search(pat, url, re.IGNORECASE):
                return platform
    return "unknown"


async def get_video_info(url: str) -> dict:
    import time as _time
    now = _time.monotonic()
    stale = [k for k, (ts, _) in _info_cache.items() if now - ts >= _INFO_TTL]
    for k in stale:
        del _info_cache[k]
    if url in _info_cache:
        return _info_cache[url][1]

    def _fetch() -> dict:
        return _extract_with_fallback({**_ydl_base(), "skip_download": True}, url, download=False)

    info = await asyncio.to_thread(_fetch)
    _info_cache[url] = (now, info)
    return info


async def get_suggestions(query: str) -> list[str]:
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            resp = await client.get(
                "https://suggestqueries.google.com/complete/search",
                params={"client": "youtube", "q": query},
            )
            text = resp.text
            start, end = text.index("["), text.rindex("]")
            data = json.loads(text[start : end + 1])
            return [
                s[0]
                for s in data[1]
                if "download" not in s[0].lower()
            ][:9]
        except Exception as exc:
            logger.error("Suggestions fetch failed: %s", exc)
            return []


_PARTIAL_EXTS = (".part", ".ytdl", ".temp", ".aria2")


def _find_cached(output_dir: str, cache_key: str) -> Optional[str]:
    if not os.path.isdir(output_dir):
        return None
    for fname in sorted(os.listdir(output_dir)):
        if fname.startswith(cache_key) and not fname.endswith(_PARTIAL_EXTS):
            fpath = os.path.join(output_dir, fname)
            if os.path.isfile(fpath) and os.path.getsize(fpath) > 0:
                return fpath
    return None


def _ydl_opts_base(output_tpl: str, ffmpeg_bin: str) -> dict:
    opts = {**_ydl_base(), "outtmpl": output_tpl, "nooverwrites": True,
            "concurrent_fragment_downloads": 4, "socket_timeout": 30}
    if ffmpeg_bin and ffmpeg_bin != "ffmpeg":
        opts["ffmpeg_location"] = ffmpeg_bin
    return opts


async def download_video_cached(url: str, height: int, output_dir: str, ffmpeg_bin: str = "ffmpeg") -> str:
    cache_key = hashlib.md5(f"v:{url}:{height}".encode()).hexdigest()[:16]

    if hit := _find_cached(output_dir, cache_key):
        return hit

    if cache_key not in _download_locks:
        _download_locks[cache_key] = asyncio.Lock()

    async with _download_locks[cache_key]:
        if hit := _find_cached(output_dir, cache_key):
            return hit

        os.makedirs(output_dir, exist_ok=True)
        output_tpl = os.path.join(output_dir, f"{cache_key}_%(title)s.%(ext)s")
        opts = _ydl_opts_base(output_tpl, ffmpeg_bin)
        opts.update({
            "format": (
                f"bestvideo[height<={height}][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]"
                f"/bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]"
                f"/bestvideo[height<={height}]+bestaudio"
                f"/best[height<={height}]"
            ),
            "merge_output_format": "mp4",
        })

        def _run() -> None:
            _extract_with_fallback(opts, url, download=True)

        await asyncio.to_thread(_run)

        if hit := _find_cached(output_dir, cache_key):
            logger.info("Downloaded video %s → %s", url, hit)
            return hit
        raise RuntimeError("Downloaded file not found after yt-dlp")


async def download_audio_cached(url: str, bitrate: int, output_dir: str, ffmpeg_bin: str = "ffmpeg") -> str:
    cache_key = hashlib.md5(f"a:{url}:{bitrate}".encode()).hexdigest()[:16]

    if hit := _find_cached(output_dir, cache_key):
        return hit

    if cache_key not in _download_locks:
        _download_locks[cache_key] = asyncio.Lock()

    async with _download_locks[cache_key]:
        if hit := _find_cached(output_dir, cache_key):
            return hit

        os.makedirs(output_dir, exist_ok=True)
        output_tpl = os.path.join(output_dir, f"{cache_key}_%(title)s.%(ext)s")
        opts = _ydl_opts_base(output_tpl, ffmpeg_bin)
        opts.update({
            "format": f"bestaudio[abr<={bitrate}]/bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(bitrate),
            }],
        })

        def _run() -> None:
            _extract_with_fallback(opts, url, download=True)

        await asyncio.to_thread(_run)

        if hit := _find_cached(output_dir, cache_key):
            logger.info("Downloaded audio %s → %s", url, hit)
            return hit
        raise RuntimeError("Downloaded audio file not found after yt-dlp")


async def search_videos(query: str, limit: int = 15) -> list[dict]:
    def _search() -> list[dict]:
        opts = {**_ydl_base(), "extract_flat": True}
        with YoutubeDL(opts) as ydl:
            result = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
            return result.get("entries", []) if result else []

    return await asyncio.to_thread(_search)
