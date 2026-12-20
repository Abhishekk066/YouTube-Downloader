import asyncio
import logging
import re
from typing import AsyncIterator

from app.config.settings import settings

logger = logging.getLogger(__name__)

FFMPEG = settings.FFMPEG_BIN
_CHUNK = 65536
_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def build_ffmpeg_header_args(headers: dict | None = None) -> list[str]:
    """Return ffmpeg input proxy and header flags matching yt-dlp's extracted http_headers."""
    args: list[str] = []
    if settings.PROXY_URL and settings.PROXY_URL.startswith(("http://", "https://")):
        args.extend(["-http_proxy", settings.PROXY_URL])
    if headers:
        header_lines = "".join(
            f"{k}: {v}\r\n" for k, v in headers.items() if k and v
        )
        if header_lines:
            args.extend(["-headers", header_lines])
            return args
    ua = settings.USER_AGENT or _DEFAULT_UA
    args.extend(["-user_agent", ua])
    return args


async def _stream_ffmpeg(cmd: list[str], label: str) -> AsyncIterator[bytes]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        while True:
            chunk = await proc.stdout.read(_CHUNK)
            if not chunk:
                break
            yield chunk
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        stderr_data = b""
        try:
            if proc.stderr is not None:
                stderr_data = await proc.stderr.read()
        except Exception:
            pass
        rc = await proc.wait()
        if rc not in (0, -9, -15) and stderr_data:
            logger.error(
                "ffmpeg %s exited with %s: %s",
                label,
                rc,
                stderr_data.decode(errors="replace").strip()[:500],
            )


async def stream_merged_video(
    video_url: str,
    audio_url: str | None = None,
    video_headers: dict | None = None,
    audio_headers: dict | None = None,
) -> AsyncIterator[bytes]:
    v_hdr = build_ffmpeg_header_args(video_headers)
    if audio_url:
        a_hdr = build_ffmpeg_header_args(audio_headers)
        cmd = [
            FFMPEG,
            *v_hdr,
            "-i", video_url,
            *a_hdr,
            "-i", audio_url,
            "-map", "0:v",
            "-map", "1:a",
            "-c:v", "copy",
            "-c:a", "copy",
            "-movflags", "frag_keyframe+empty_moov",
            "-f", "mp4",
            "-loglevel", "error",
            "pipe:1",
        ]
    else:
        cmd = [
            FFMPEG,
            *v_hdr,
            "-i", video_url,
            "-map", "0:v",
            "-map", "0:a?",
            "-c:v", "copy",
            "-c:a", "copy",
            "-movflags", "frag_keyframe+empty_moov",
            "-f", "mp4",
            "-loglevel", "error",
            "pipe:1",
        ]
    async for chunk in _stream_ffmpeg(cmd, "merged_video"):
        yield chunk


async def stream_fmp4(
    video_url: str,
    audio_url: str | None,
    start: float = 0.0,
    video_headers: dict | None = None,
    audio_headers: dict | None = None,
) -> AsyncIterator[bytes]:
    v_hdr = build_ffmpeg_header_args(video_headers)
    if audio_url:
        a_hdr = build_ffmpeg_header_args(audio_headers)
        cmd = [
            FFMPEG,
            *v_hdr,
            "-ss", f"{start:.3f}", "-i", video_url,
            *a_hdr,
            "-ss", f"{start:.3f}", "-i", audio_url,
            "-map", "0:v", "-map", "1:a",
            "-c:v", "copy", "-c:a", "aac",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            "-f", "mp4",
            "-loglevel", "error",
            "pipe:1",
        ]
    else:
        cmd = [
            FFMPEG,
            *v_hdr,
            "-ss", f"{start:.3f}", "-i", video_url,
            "-map", "0:v", "-map", "0:a?",
            "-c:v", "copy", "-c:a", "aac",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            "-f", "mp4",
            "-loglevel", "error",
            "pipe:1",
        ]
    async for chunk in _stream_ffmpeg(cmd, "fmp4"):
        yield chunk


async def stream_hls_segment(
    video_url: str,
    audio_url: str | None,
    start: float,
    duration: float,
    video_headers: dict | None = None,
    audio_headers: dict | None = None,
) -> AsyncIterator[bytes]:
    v_hdr = build_ffmpeg_header_args(video_headers)
    if audio_url:
        # Separate video + audio streams
        a_hdr = build_ffmpeg_header_args(audio_headers)
        cmd = [
            FFMPEG,
            *v_hdr,
            "-ss", f"{start:.3f}", "-i", video_url,
            *a_hdr,
            "-ss", f"{start:.3f}", "-i", audio_url,
            "-t", f"{duration:.3f}",
            "-map", "0:v", "-map", "1:a",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "128k",
            "-af", "aresample=async=1",
            "-output_ts_offset", f"{start:.3f}",
            "-f", "mpegts",
            "-loglevel", "error",
            "pipe:1",
        ]
    else:
        # Single combined a/v stream — perfect A/V sync, no chunk drift
        cmd = [
            FFMPEG,
            *v_hdr,
            "-ss", f"{start:.3f}", "-i", video_url,
            "-t", f"{duration:.3f}",
            "-map", "0:v", "-map", "0:a?",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "128k",
            "-af", "aresample=async=1",
            "-output_ts_offset", f"{start:.3f}",
            "-f", "mpegts",
            "-loglevel", "error",
            "pipe:1",
        ]
    async for chunk in _stream_ffmpeg(cmd, "hls_segment"):
        yield chunk


def sanitize_filename(name: str) -> str:
    name = re.sub(r"\s+", "_", name)
    name = re.sub(r'[|/\\#:*?"<>]', "", name)
    name = re.sub(r"_+", "_", name)
    return name
