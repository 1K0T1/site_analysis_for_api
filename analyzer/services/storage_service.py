import hashlib
import logging
import mimetypes
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import urljoin

import httpx
from django.conf import settings
from django.core.exceptions import ValidationError

from analyzer.models import Analysis, ViewFile
from .security import safe_file_path, safe_filename, validate_target_url
from .sync_bridge import run_in_clean_sync_thread

# Logger for storage service
logger = logging.getLogger(__name__)

# Explicit MIME to extension map (independent of OS registry)
MIME_EXTENSION_MAP: dict[str, str] = {
    "application/json": "json",
    "application/vnd.apple.mpegurl": "m3u8",
    "application/x-mpegurl": "m3u8",
    "audio/aac": "aac",
    "audio/flac": "flac",
    "audio/mp4": "m4a",
    "audio/mpeg": "mp3",
    "audio/ogg": "ogg",
    "audio/wav": "wav",
    "audio/webm": "webm",
    "audio/x-wav": "wav",
    "image/avif": "avif",
    "image/bmp": "bmp",
    "image/gif": "gif",
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/svg+xml": "svg",
    "image/vnd.microsoft.icon": "ico",
    "image/webp": "webp",
    "image/x-icon": "ico",
    "video/mp2t": "ts",
    "video/mp4": "mp4",
    "video/ogg": "ogv",
    "video/quicktime": "mov",
    "video/webm": "webm",
    "video/x-matroska": "mkv",
}


def get_project_dir(project: Analysis) -> Path:
    base_dir = Path(settings.MEDIA_ROOT) / "projects"
    project_dir = safe_file_path(base_dir, str(project.id))
    project_dir.mkdir(parents=True, exist_ok=True)
    return project_dir


def resolve_project_file(project: Analysis, view_file: ViewFile) -> Path:
    return safe_file_path(get_project_dir(project), view_file.relative_path)


def guess_extension_from_mime(content_type: str | None, fallback: str = "bin") -> str:
    # Determine file extension from MIME type ignoring parameters
    if not content_type:
        return fallback
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime in MIME_EXTENSION_MAP:
        return MIME_EXTENSION_MAP[mime]
    guessed = mimetypes.guess_extension(mime)
    if guessed:
        return guessed.lstrip(".").lower()
    return fallback


def build_unique_filename(
    raw_name: str,
    source_key: str,
    used_names: dict[str, str],
    default: str = "file.bin",
    expected_ext: str | None = None,
    max_len: int = 150,
) -> str:
    # Build safe filename and avoid overwrites on name collisions
    clean_name = safe_filename(raw_name, default=default, max_len=max_len)
    if expected_ext:
        ext = expected_ext.lstrip(".").lower()
        if ext and not clean_name.lower().endswith(f".{ext}"):
            stem_budget = max(1, max_len - len(ext) - 1)
            clean_name = f"{clean_name[:stem_budget]}.{ext}"

    lower_key = clean_name.lower()
    existing_source = used_names.get(lower_key)
    if existing_source is None or existing_source == source_key:
        used_names[lower_key] = source_key
        return clean_name

    # Append short deterministic hash on collision between different URLs
    short_hash = hashlib.sha1(source_key.encode("utf-8")).hexdigest()[:8]
    path_obj = Path(clean_name)
    suffix = path_obj.suffix
    stem = path_obj.stem or "file"
    stem_budget = max(1, max_len - len(suffix) - len(short_hash) - 1)
    unique_name = f"{stem[:stem_budget]}_{short_hash}{suffix}"
    used_names[unique_name.lower()] = source_key
    return unique_name


def upsert_view_file(
    project: Analysis,
    rel_path: str,
    name: str,
    file_type: str,
    file_size: int,
) -> ViewFile:

    # Create or update ViewFile record safely even inside sync_playwright

    def _db_op() -> ViewFile:
        view_file, _ = ViewFile.objects.update_or_create(
            view=project,
            relative_path=rel_path,
            defaults={
                "name": name,
                "file_type": file_type,
                "file_size": file_size,
            },
        )
        return view_file

    return run_in_clean_sync_thread(_db_op)


def save_project_bytes(
    project: Analysis,
    filename: str,
    content: bytes,
    file_type: str = "other",
    subdir: str = "",
) -> ViewFile:
    clean_name = safe_filename(filename)
    clean_subdir = subdir.strip("/\\") if subdir else ""
    rel_path = f"{clean_subdir}/{clean_name}" if clean_subdir else clean_name
    project_dir = get_project_dir(project)
    dest_path = safe_file_path(project_dir, rel_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_bytes(content)
    return upsert_view_file(
        project=project,
        rel_path=rel_path,
        name=clean_name,
        file_type=file_type,
        file_size=len(content),
    )


def save_project_text(
    project: Analysis,
    filename: str,
    content: str,
    file_type: str = "html",
    subdir: str = "",
    encoding: str = "utf-8",
) -> ViewFile:
    return save_project_bytes(
        project,
        filename,
        content.encode(encoding),
        file_type=file_type,
        subdir=subdir,
    )


def build_zip_archive(project: Analysis, file_type: str | None = None) -> Path:
    qs = project.files.all()
    if file_type:
        qs = qs.filter(file_type=file_type)
    tmp = tempfile.NamedTemporaryFile(
        prefix=f"analysis_{project.id}_",
        suffix=".zip",
        delete=False,
    )
    tmp_path = Path(tmp.name)
    tmp.close()
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for vf in qs:
                file_path = resolve_project_file(project, vf)
                if file_path.is_file():
                    zf.write(file_path, arcname=vf.relative_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return tmp_path


def download_url_with_meta(
    url: str,
    dest_path: Path,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    max_bytes: int | None = None,
    max_redirects: int = 5,
) -> tuple[int, str] | None:
    # Stream download via httpx with SSRF check on every redirect
    limit = max_bytes or getattr(settings, "SCRAPER_MAX_FILE_BYTES", 50 * 1024 * 1024)
    current_url = url

    try:
        with httpx.Client(
            timeout=20.0,
            follow_redirects=False,
            headers=headers,
            cookies=cookies,
        ) as client:
            for _ in range(max_redirects):
                try:
                    validate_target_url(current_url)
                except ValidationError:
                    logger.warning("SSRF-блокировка при скачивании: %s", current_url)
                    return None
                with client.stream("GET", current_url) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308) and "location" in resp.headers:
                        current_url = urljoin(current_url, resp.headers["location"])
                        continue
                    if resp.status_code != 200:
                        return None

                    # Check Content Length before reading response body
                    content_length = resp.headers.get("content-length")
                    if content_length and content_length.isdigit() and int(content_length) > limit:
                        logger.warning(
                            "Пропуск %s: Content-Length (%s) превышает лимит (%s)",
                            current_url,
                            content_length,
                            limit,
                        )
                        return None

                    content_type = resp.headers.get("content-type", "")
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    total = 0
                    with dest_path.open("wb") as f:
                        for chunk in resp.iter_bytes(chunk_size=65_536):
                            total += len(chunk)
                            if total > limit:
                                logger.warning(
                                    "Превышен лимит размера (%s байт) для %s",
                                    limit,
                                    current_url,
                                )
                                f.close()
                                dest_path.unlink(missing_ok=True)
                                return None
                            f.write(chunk)
                    return total, content_type
    except httpx.HTTPError as exc:
        logger.warning("Ошибка HTTP при скачивании %s: %s", current_url, exc)
        dest_path.unlink(missing_ok=True)
        return None
    return None


def download_url_to_file(
    url: str,
    dest_path: Path,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    max_bytes: int | None = None,
    max_redirects: int = 5,
) -> int | None:
    # Compatibility wrapper returning file size or None
    result = download_url_with_meta(
        url,
        dest_path,
        headers=headers,
        cookies=cookies,
        max_bytes=max_bytes,
        max_redirects=max_redirects,
    )
    return result[0] if result is not None else None


def download_hls_stream(m3u8_url: str, out_path: Path, referer: str | None = None) -> bool:
    # Reexport HLS downloader from media_processor for compatibility
    from .media_processor import download_hls_stream as _download_hls_stream

    return _download_hls_stream(m3u8_url, out_path, referer=referer)
