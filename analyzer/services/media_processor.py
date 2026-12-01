import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import httpx
from django.conf import settings
from django.core.exceptions import ValidationError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from analyzer.models import Analysis, ViewFile
from .browser import DEFAULT_USER_AGENT, extract_browser_request_auth, open_browser_page
from .security import safe_file_path, safe_filename, validate_target_url
from .storage_service import (
    build_unique_filename,
    download_url_with_meta,
    get_project_dir,
    guess_extension_from_mime,
    save_project_bytes,
    upsert_view_file,
)

logger = logging.getLogger(__name__)

AUDIO_VIDEO_EXTENSIONS = frozenset(
    {
        ".mp4",
        ".webm",
        ".mkv",
        ".ogg",
        ".ogv",
        ".mov",
        ".mp3",
        ".wav",
        ".aac",
        ".flac",
        ".m4a",
        ".opus",
    }
)

MEDIA_LINK_EXTENSIONS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".svg",
    ".avif",
    ".ico",
    ".bmp",
    ".mp4",
    ".webm",
    ".mkv",
    ".ogg",
    ".ogv",
    ".mov",
    ".mp3",
    ".wav",
    ".aac",
    ".flac",
    ".m4a",
)

SEGMENT_EXTENSIONS = (".ts", ".m4s", ".cmfv", ".cmfa")
M3U8_URL_RE = re.compile(r"https?://[^\s\"'<>\\]+\.m3u8[^\s\"'<>\\]*", re.IGNORECASE)
CLIENT_ID_PARAM_RE = re.compile(r"[?&]client_id=([A-Za-z0-9_-]{16,64})")
SC_TRANSCODING_URL_RE = re.compile(
    r"https://api-v2\.soundcloud\.com/media/soundcloud:tracks:[^\"'\\\s<>]+/stream/(?:hls|progressive)",
    re.IGNORECASE,
)
SC_TRACK_AUTH_RE = re.compile(r'"track_authorization"\s*:\s*"([^"]+)"')

DEFAULT_MAX_MEDIA_STREAM_BYTES = 100 * 1024 * 1024  # 100 MB
MAX_HLS_DOWNLOADS_PER_RUN = 5
MAX_DIRECT_AV_DOWNLOADS_PER_RUN = 10


def _build_ffmpeg_headers(referer: str | None = None) -> str:
    lines = [f"User-Agent: {DEFAULT_USER_AGENT}"]
    if referer:
        lines.append(f"Referer: {referer}")
    return "\r\n".join(lines) + "\r\n"


def _run_ffmpeg_once(
    ffmpeg_bin: str,
    m3u8_url: str,
    out_path: Path,
    headers_blob: str,
    codec_args: list[str],
    timeout_sec: int,
) -> tuple[bool, str]:
    cmd = [
        ffmpeg_bin,
        "-protocol_whitelist",
        "http,https,tcp,tls,crypto",  # Exclude file protocol for security
        "-headers",
        headers_blob,
        "-y",
        "-i",
        m3u8_url,
        *codec_args,
        str(out_path),
    ]
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired:
        out_path.unlink(missing_ok=True)
        return False, "timeout"
    except OSError as exc:
        out_path.unlink(missing_ok=True)
        return False, str(exc)

    if result.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        stderr_tail = (result.stderr or b"").decode("utf-8", errors="ignore")[-400:].strip()
        out_path.unlink(missing_ok=True)
        return False, f"code {result.returncode}: {stderr_tail}"

    return True, ""


def download_hls_stream(m3u8_url: str, out_path: Path, referer: str | None = None) -> bool:
    # Download HLS stream via ffmpeg (no file protocol) with transcode fallback
    try:
        validate_target_url(m3u8_url)
    except ValidationError:
        logger.warning("SSRF-блокировка HLS URL: %s", m3u8_url)
        return False

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        logger.warning("ffmpeg не найден в PATH — скачивание HLS-потока %s пропущено.", m3u8_url)
        return False

    out_path.parent.mkdir(parents=True, exist_ok=True)
    headers_blob = _build_ffmpeg_headers(referer=referer)
    timeout_sec = getattr(settings, "FFMPEG_TIMEOUT_SEC", 120)

    # Attempt 1: fast stream copy without reencoding
    ok, err_info = _run_ffmpeg_once(
        ffmpeg_bin=ffmpeg_bin,
        m3u8_url=m3u8_url,
        out_path=out_path,
        headers_blob=headers_blob,
        codec_args=["-c", "copy"],
        timeout_sec=timeout_sec,
    )
    if ok:
        return True

    if err_info == "timeout":
        logger.warning("Таймаут ffmpeg для %s", m3u8_url)
        return False

    # Attempt 2: transcode to target container when stream copy fails
    ext = out_path.suffix.lower()
    if ext == ".mp3":
        fallback_args = ["-vn", "-acodec", "libmp3lame", "-q:a", "2"]
    elif ext == ".m4a":
        fallback_args = ["-vn", "-acodec", "aac", "-b:a", "192k"]
    else:
        fallback_args = ["-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac"]

    ok_fb, err_fb = _run_ffmpeg_once(
        ffmpeg_bin=ffmpeg_bin,
        m3u8_url=m3u8_url,
        out_path=out_path,
        headers_blob=headers_blob,
        codec_args=fallback_args,
        timeout_sec=timeout_sec,
    )
    if not ok_fb:
        logger.warning("ffmpeg не смог скачать HLS %s (%s; fallback: %s)", m3u8_url, err_info, err_fb)
        return False

    return True


def _download_hls_set(project: Analysis, m3u8_urls: set[str], referer: str) -> int:
    # Download unique HLS URLs and register them as ViewFile records
    project_dir = get_project_dir(project)
    saved_count = 0

    for idx, m3u8_url in enumerate(sorted(m3u8_urls)[:MAX_HLS_DOWNLOADS_PER_RUN], start=1):
        lower_url = m3u8_url.lower()
        is_video = any(k in lower_url for k in ("video", "mp4", "720", "1080", "res", "hlsv"))
        ext = "mp4" if is_video else ("mp3" if "mp3" in lower_url else "m4a")
        rel_name = f"media/stream_{idx}.{ext}"
        out_path = safe_file_path(project_dir, rel_name)
        if download_hls_stream(m3u8_url, out_path, referer=referer):
            upsert_view_file(
                project=project,
                rel_path=rel_name,
                name=out_path.name,
                file_type="media",
                file_size=out_path.stat().st_size,
            )
            saved_count += 1

    return saved_count


def _trigger_page_media_playback(page) -> None:
    # Dismiss cookie banners and trigger page media playback to start streams
    try:
        page.evaluate(
            """
            () => {
                // Dismiss blocking cookie banners
                const cookieSelectors = [
                    '#onetrust-accept-btn-handler',
                    'button[id*="accept" i]',
                    'button[data-testid*="cookie-accept" i]'
                ];
                for (const sel of cookieSelectors) {
                    const btn = document.querySelector(sel);
                    if (btn && typeof btn.click === 'function') {
                        try { btn.click(); } catch (_) {}
                        break;
                    }
                }

                // Click main player play button
                const playSelectors = [
                    '.fullHero .playButton',
                    '.soundTitle__playButton .playButton',
                    '.soundTitle__playButton button',
                    'a.playButton.sc-button-play',
                    'button.sc-button-play',
                    '.vjs-big-play-button',
                    '.plyr__control--overlaid',
                    'button[aria-label="Play"]',
                    'button[title="Play"]',
                    '[role="button"][aria-label*="Play" i]'
                ];
                for (const sel of playSelectors) {
                    const el = document.querySelector(sel);
                    if (el && typeof el.click === 'function') {
                        try { el.click(); } catch (_) {}
                        break;
                    }
                }

                // Trigger native video and audio elements
                document.querySelectorAll('video, audio').forEach((mediaEl) => {
                    try {
                        const p = mediaEl.play();
                        if (p && typeof p.catch === 'function') {
                            p.catch(() => {
                                mediaEl.muted = true;
                                try { mediaEl.play().catch(() => {}); } catch (_) {}
                            });
                        }
                    } catch (_) {}
                });
            }
            """
        )
    except Exception:
        logger.debug("Не удалось автоматически запустить плеер на странице", exc_info=True)


def _resolve_soundcloud_transcodings(
    text_blobs: list[str],
    client_id: str | None,
    headers: dict[str, str],
) -> tuple[set[str], list[str]]:
    # Resolve two step SoundCloud transcoding URLs into m3u8 or direct media URLs
    resolved_m3u8: set[str] = set()
    resolved_direct: list[str] = []
    if not client_id or not text_blobs:
        return resolved_m3u8, resolved_direct

    candidates: list[tuple[str, str | None]] = []
    seen_transcodings: set[str] = set()

    for blob in text_blobs:
        if "transcodings" not in blob and "/stream/" not in blob:
            continue
        auth_match = SC_TRACK_AUTH_RE.search(blob)
        track_auth = auth_match.group(1) if auth_match else None
        urls = SC_TRANSCODING_URL_RE.findall(blob)
        # Prefer progressive stream or first available track stream
        ordered = sorted(urls, key=lambda u: (0 if u.endswith("/progressive") else 1))
        for u in ordered:
            if u not in seen_transcodings:
                seen_transcodings.add(u)
                candidates.append((u, track_auth))
                if len(candidates) >= 2:
                    break
        if len(candidates) >= 2:
            break

    if not candidates:
        return resolved_m3u8, resolved_direct

    try:
        with httpx.Client(timeout=10.0, headers=headers, follow_redirects=False) as client:
            for trans_url, track_auth in candidates:
                parsed = urlparse(trans_url)
                q = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}
                q["client_id"] = client_id
                if track_auth:
                    q["track_authorization"] = track_auth
                full_api_url = urlunparse(parsed._replace(query=urlencode(q)))
                try:
                    validate_target_url(full_api_url)
                except ValidationError:
                    continue

                resp = client.get(full_api_url)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                media_url = data.get("url") if isinstance(data, dict) else None
                if not isinstance(media_url, str) or not media_url.startswith(("http://", "https://")):
                    continue
                if ".m3u8" in media_url.lower():
                    resolved_m3u8.add(media_url)
                else:
                    resolved_direct.append(media_url)
                # Stop after resolving one stream for the primary track
                if resolved_m3u8 or resolved_direct:
                    break
    except Exception:
        logger.debug("Не удалось разрешить двухшаговый поток transcodings", exc_info=True)

    return resolved_m3u8, resolved_direct


def download_stream_via_ytdlp(project: Analysis) -> list[ViewFile]:
    # Extract primary media stream via yt_dlp with SSRF check and single item limit
    try:
        import yt_dlp
    except ImportError:
        logger.debug("yt-dlp не установлен — fallback пропущен.")
        return []

    try:
        target_url = validate_target_url(project.target_url)
    except ValidationError as exc:
        logger.warning("SSRF-блокировка перед запуском yt-dlp: %s", exc)
        return []

    max_stream_bytes = getattr(
        settings,
        "SCRAPER_MAX_MEDIA_STREAM_BYTES",
        DEFAULT_MAX_MEDIA_STREAM_BYTES,
    )
    ffmpeg_bin = shutil.which("ffmpeg")
    project_dir = get_project_dir(project)
    media_dir = safe_file_path(project_dir, "media")
    media_dir.mkdir(parents=True, exist_ok=True)

    existing_names = {
        vf.name.lower(): vf.relative_path
        for vf in project.files.filter(file_type="media")
    }
    saved_files: list[ViewFile] = []

    with tempfile.TemporaryDirectory(prefix="ytdlp_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        ydl_opts: dict[str, Any] = {
            "outtmpl": str(tmp_dir / "%(title).100B.%(ext)s"),
            "noplaylist": True,
            "playlist_items": "1",
            "max_filesize": max_stream_bytes,
            "socket_timeout": 20,
            "retries": 2,
            "fragment_retries": 2,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "format": (
                "bestaudio[ext=m4a]/bestaudio[ext=mp3]/"
                "best[ext=mp4][height<=720]/bestaudio/best[height<=720]/best"
            ),
        }
        if ffmpeg_bin:
            ydl_opts["ffmpeg_location"] = ffmpeg_bin

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([target_url])
        except Exception as exc:
            logger.info("yt-dlp не извлёк поток для %s: %s", target_url, exc)
            return []

        for item in sorted(tmp_dir.iterdir()):
            if not item.is_file():
                continue
            if item.suffix.lower() in (".part", ".ytdl", ".temp", ".json"):
                continue
            size = item.stat().st_size
            if size == 0 or size > max_stream_bytes:
                continue

            ext = item.suffix.lstrip(".").lower() or "mp4"
            clean_name = build_unique_filename(
                item.name,
                source_key=f"ytdlp:{target_url}:{item.name}",
                used_names=existing_names,
                default=f"stream.{ext}",
                expected_ext=ext,
            )
            rel_path = f"media/{clean_name}"
            final_path = safe_file_path(project_dir, rel_path)
            shutil.move(str(item), str(final_path))

            vf = upsert_view_file(
                project=project,
                rel_path=rel_path,
                name=clean_name,
                file_type="media",
                file_size=size,
            )
            saved_files.append(vf)

    return saved_files


def _collect_media_urls_from_dom(page) -> list[str]:
    # Collect media URLs from DOM without reading binary buffers in JS
    raw_data = page.evaluate(
        """
        () => {
            const direct = [];
            const links = [];
            const pushTo = (arr, val) => {
                if (typeof val === 'string' && val.trim()) {
                    arr.push(val.trim());
                }
            };
            document.querySelectorAll('video').forEach((v) => {
                pushTo(direct, v.currentSrc || v.src);
                pushTo(direct, v.getAttribute('poster'));
                v.querySelectorAll('source').forEach((s) => pushTo(direct, s.src || s.getAttribute('src')));
            });
            document.querySelectorAll('audio').forEach((a) => {
                pushTo(direct, a.currentSrc || a.src);
                a.querySelectorAll('source').forEach((s) => pushTo(direct, s.src || s.getAttribute('src')));
            });
            document.querySelectorAll('img').forEach((img) => {
                pushTo(direct, img.currentSrc || img.src || img.getAttribute('src'));
            });
            document.querySelectorAll('a[href]').forEach((a) => {
                pushTo(links, a.getAttribute('href'));
            });
            return { direct, links };
        }
        """
    )
    if not isinstance(raw_data, dict):
        return []

    page_url = page.url
    base_host = urlparse(page_url).netloc.lower()
    candidates: list[str] = []
    seen: set[str] = set()

    def add_candidate(raw: str, require_same_host_media_ext: bool) -> None:
        if not isinstance(raw, str):
            return
        raw_clean = raw.strip()
        if not raw_clean or raw_clean.startswith(("data:", "blob:", "javascript:", "mailto:", "tel:")):
            return
        full_url = urljoin(page_url, raw_clean)
        parsed = urlparse(full_url)
        if parsed.scheme not in ("http", "https"):
            return
        if require_same_host_media_ext:
            if parsed.netloc.lower() != base_host or not parsed.path.lower().endswith(MEDIA_LINK_EXTENSIONS):
                return
        if full_url not in seen:
            seen.add(full_url)
            candidates.append(full_url)

    for raw in raw_data.get("direct") or []:
        add_candidate(raw, require_same_host_media_ext=False)
    for raw in raw_data.get("links") or []:
        add_candidate(raw, require_same_host_media_ext=True)

    return candidates


def extract_page_media(project: Analysis) -> int:
    # Extract page media via httpx with yt_dlp fallback if no audio/video found
    target_url = validate_target_url(project.target_url)
    timeout_ms = getattr(settings, "SCRAPER_NAV_TIMEOUT_MS", 60_000)
    page_wait_ms = getattr(settings, "SCRAPER_PAGE_WAIT_MS", 3_000)
    max_media_files = getattr(settings, "SCRAPER_MAX_MEDIA_FILES", 50)

    with open_browser_page() as (context, page):
        try:
            page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(page_wait_ms)
        except PlaywrightTimeoutError:
            logger.warning("Таймаут загрузки страницы при сборе медиа: %s", target_url)
            raise

        media_urls = _collect_media_urls_from_dom(page)[:max_media_files]
        headers, cookies = extract_browser_request_auth(context, page.url)

    project_dir = get_project_dir(project)
    media_dir = safe_file_path(project_dir, "media")
    media_dir.mkdir(parents=True, exist_ok=True)

    used_names: dict[str, str] = {}
    saved_count = 0
    av_saved_count = 0

    for idx, media_url in enumerate(media_urls, start=1):
        tmp_fd, tmp_name = tempfile.mkstemp(prefix="dl_media_", dir=str(media_dir))
        os.close(tmp_fd)
        tmp_path = Path(tmp_name)
        try:
            download_result = download_url_with_meta(
                media_url,
                tmp_path,
                headers=headers,
                cookies=cookies,
            )
            if download_result is None:
                tmp_path.unlink(missing_ok=True)
                continue

            size, content_type = download_result
            if size == 0:
                tmp_path.unlink(missing_ok=True)
                continue

            # Skip HTML error or placeholder pages returned instead of media
            mime_base = content_type.split(";", 1)[0].strip().lower()
            if mime_base in ("text/html", "application/xhtml+xml"):
                tmp_path.unlink(missing_ok=True)
                continue

            url_path_name = Path(urlparse(media_url).path).name
            raw_ext = Path(url_path_name).suffix.lstrip(".").lower() if url_path_name else ""
            ext_from_url = raw_ext if (raw_ext and f".{raw_ext}" in MEDIA_LINK_EXTENSIONS) else ""
            ext_from_mime = guess_extension_from_mime(content_type, fallback="bin")
            expected_ext = ext_from_url or ext_from_mime

            raw_name = url_path_name or f"media_{idx}.{expected_ext}"
            clean_name = build_unique_filename(
                raw_name,
                source_key=media_url,
                used_names=used_names,
                default=f"media_{idx}.{expected_ext}",
                expected_ext=expected_ext if not ext_from_url else None,
            )
            rel_path = f"media/{clean_name}"
            final_path = safe_file_path(project_dir, rel_path)
            os.replace(tmp_path, final_path)

            upsert_view_file(
                project=project,
                rel_path=rel_path,
                name=clean_name,
                file_type="media",
                file_size=size,
            )
            saved_count += 1
            if Path(clean_name).suffix.lower() in AUDIO_VIDEO_EXTENSIONS or mime_base.startswith(("audio/", "video/")):
                av_saved_count += 1
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    if av_saved_count == 0:
        ytdlp_files = download_stream_via_ytdlp(project)
        saved_count += len(ytdlp_files)

    return saved_count


def _download_deferred_av_urls(
    project: Analysis,
    av_urls: list[str],
    headers: dict[str, str],
    cookies: dict[str, str],
    used_media_names: dict[str, str],
) -> int:
    # Stream full audio/video files deferred from 206 Range or two step APIs
    if not av_urls:
        return 0

    project_dir = get_project_dir(project)
    media_dir = safe_file_path(project_dir, "media")
    media_dir.mkdir(parents=True, exist_ok=True)
    max_stream_bytes = getattr(
        settings,
        "SCRAPER_MAX_MEDIA_STREAM_BYTES",
        DEFAULT_MAX_MEDIA_STREAM_BYTES,
    )
    saved = 0

    for idx, media_url in enumerate(av_urls[:MAX_DIRECT_AV_DOWNLOADS_PER_RUN], start=1):
        tmp_fd, tmp_name = tempfile.mkstemp(prefix="dl_flow_", dir=str(media_dir))
        os.close(tmp_fd)
        tmp_path = Path(tmp_name)
        try:
            res = download_url_with_meta(
                media_url,
                tmp_path,
                headers=headers,
                cookies=cookies,
                max_bytes=max_stream_bytes,
            )
            if res is None or res[0] == 0:
                tmp_path.unlink(missing_ok=True)
                continue
            size, content_type = res
            mime_base = content_type.split(";", 1)[0].strip().lower()
            if mime_base in ("text/html", "application/xhtml+xml"):
                tmp_path.unlink(missing_ok=True)
                continue

            ext = guess_extension_from_mime(content_type, fallback="mp3")
            raw_basename = Path(urlparse(media_url).path).name or f"stream_direct_{idx}.{ext}"
            clean_name = build_unique_filename(
                raw_basename,
                source_key=media_url,
                used_names=used_media_names,
                default=f"stream_direct_{idx}.{ext}",
                expected_ext=ext,
            )
            rel_path = f"media/{clean_name}"
            final_path = safe_file_path(project_dir, rel_path)
            os.replace(tmp_path, final_path)

            upsert_view_file(
                project=project,
                rel_path=rel_path,
                name=clean_name,
                file_type="media",
                file_size=size,
            )
            saved += 1
        except Exception:
            tmp_path.unlink(missing_ok=True)
            logger.debug("Ошибка скачивания потока %s", media_url, exc_info=True)

    return saved


def capture_media_flow(project: Analysis, wait_ms: int | None = None) -> int:
    # Capture network JSON, media, and HLS flows with playback trigger and yt_dlp fallback
    target_url = validate_target_url(project.target_url)
    timeout_ms = getattr(settings, "SCRAPER_NAV_TIMEOUT_MS", 60_000)
    flow_wait_ms = wait_ms if wait_ms is not None else getattr(settings, "SCRAPER_FLOW_WAIT_MS", 10_000)
    max_file_bytes = getattr(settings, "SCRAPER_MAX_FILE_BYTES", 50 * 1024 * 1024)
    max_flow_files = getattr(settings, "SCRAPER_MAX_FLOW_FILES", 100)

    found_m3u8: set[str] = set()
    deferred_av_urls: list[str] = []
    seen_deferred_av: set[str] = set()
    json_blobs_for_streams: list[str] = []
    detected_client_id: str | None = None

    used_json_names: dict[str, str] = {}
    used_media_names: dict[str, str] = {}
    aux_captured_count = 0
    av_saved_count = 0

    def on_response(response) -> None:
        nonlocal aux_captured_count, av_saved_count, detected_client_id
        url = response.url
        url_lower = url.lower()
        content_type = (response.headers.get("content-type") or "").lower()

        if detected_client_id is None:
            cid_match = CLIENT_ID_PARAM_RE.search(url)
            if cid_match:
                detected_client_id = cid_match.group(1)

        # Collect HLS playlists for download after browser closes
        if ".m3u8" in url_lower or "mpegurl" in content_type:
            found_m3u8.add(url)
            return

        # Skip raw HLS/DASH media segments (.ts, .m4s)
        parsed_path_lower = urlparse(url_lower).path
        if "video/mp2t" in content_type or parsed_path_lower.endswith(SEGMENT_EXTENSIONS):
            return

        mime_base = content_type.split(";", 1)[0].strip().lower()
        is_json = mime_base == "application/json" or mime_base.endswith("+json") or "json" in mime_base
        is_av = mime_base.startswith(("audio/", "video/")) or any(
            token in mime_base for token in ("mpeg", "mp4", "webm", "ogg", "wav", "aac", "flac")
        )
        is_image = mime_base.startswith("image/")

        if not (is_json or is_av or is_image):
            return

        # Cap images/JSON by max_flow_files while allowing audio/video separately
        if not is_av and aux_captured_count >= max_flow_files:
            return
        if is_av and (av_saved_count + len(deferred_av_urls)) >= MAX_DIRECT_AV_DOWNLOADS_PER_RUN:
            return

        # Check Content Length before reading body to prevent OOM
        content_length = response.headers.get("content-length")
        if content_length and content_length.isdigit() and int(content_length) > max_file_bytes:
            logger.warning("Пропуск крупного потока %s (%s байт)", url, content_length)
            return

        status_code = getattr(response, "status", 200)
        # Defer 206 Range audio/video responses for full download later
        if is_av and status_code == 206:
            if url not in seen_deferred_av:
                seen_deferred_av.add(url)
                deferred_av_urls.append(url)
            return

        try:
            body = response.body()
        except Exception:
            if is_av and url not in seen_deferred_av:
                seen_deferred_av.add(url)
                deferred_av_urls.append(url)
            return

        if not body or len(body) > max_file_bytes:
            return

        raw_basename = Path(urlparse(url).path).name
        if is_json:
            text_preview = body.decode("utf-8", errors="ignore")
            for m3u8_match in M3U8_URL_RE.findall(text_preview):
                found_m3u8.add(m3u8_match)
            if "transcodings" in text_preview and len(json_blobs_for_streams) < 10:
                json_blobs_for_streams.append(text_preview)

            clean_name = build_unique_filename(
                raw_basename or "response.json",
                source_key=url,
                used_names=used_json_names,
                default="response.json",
                expected_ext="json",
            )
            save_project_bytes(project, clean_name, body, file_type="json", subdir="json")
            aux_captured_count += 1
            return

        ext = guess_extension_from_mime(content_type, fallback="bin")
        idx_num = aux_captured_count + av_saved_count + 1
        clean_name = build_unique_filename(
            raw_basename or f"flow_{idx_num}.{ext}",
            source_key=url,
            used_names=used_media_names,
            default=f"flow_{idx_num}.{ext}",
            expected_ext=ext,
        )
        save_project_bytes(project, clean_name, body, file_type="media", subdir="media")
        if is_av:
            av_saved_count += 1
        else:
            aux_captured_count += 1

    page_html = ""
    headers: dict[str, str] = {"Referer": target_url, "User-Agent": DEFAULT_USER_AGENT}
    cookies: dict[str, str] = {}

    with open_browser_page() as (context, page):
        page.on("response", on_response)
        try:
            page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
            # Wait for SPA player render, trigger playback, then listen to network
            initial_pause = min(2_500, max(0, flow_wait_ms // 3))
            if initial_pause:
                page.wait_for_timeout(initial_pause)
            _trigger_page_media_playback(page)
            page.wait_for_timeout(max(0, flow_wait_ms - initial_pause))
            try:
                page_html = page.content()
                if isinstance(page_html, str) and "transcodings" in page_html:
                    json_blobs_for_streams.insert(0, page_html)
                headers, cookies = extract_browser_request_auth(context, page.url)
            except Exception:
                pass
        except PlaywrightTimeoutError:
            logger.warning("Таймаут загрузки при перехвате потока %s", target_url)
            raise

    # Resolve two step transcodings if no direct m3u8 was captured
    if not found_m3u8 and json_blobs_for_streams:
        extra_m3u8, extra_direct = _resolve_soundcloud_transcodings(
            json_blobs_for_streams,
            client_id=detected_client_id,
            headers=headers,
        )
        found_m3u8.update(extra_m3u8)
        for u in extra_direct:
            if u not in seen_deferred_av:
                seen_deferred_av.add(u)
                deferred_av_urls.append(u)

    deferred_saved = _download_deferred_av_urls(
        project=project,
        av_urls=deferred_av_urls,
        headers=headers,
        cookies=cookies,
        used_media_names=used_media_names,
    )
    av_saved_count += deferred_saved

    hls_count = _download_hls_set(project, found_m3u8, referer=target_url)

    # Fallback to yt_dlp if browser capture found no audio/video or HLS
    ytdlp_count = 0
    if av_saved_count == 0 and hls_count == 0:
        ytdlp_count = len(download_stream_via_ytdlp(project))

    return aux_captured_count + av_saved_count + hls_count + ytdlp_count
