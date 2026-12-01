from collections.abc import Callable
import json
import logging
from pathlib import Path
import re
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse

from django.conf import settings
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from analyzer.models import Analysis, ViewFile
from .browser import extract_browser_request_auth, open_browser_page
from .js_analyzer import analyze_project_js_files
from .media_processor import M3U8_URL_RE, _download_hls_set, _resolve_soundcloud_transcodings
from .security import safe_file_path, validate_target_url
from .storage_service import (
    build_unique_filename,
    download_url_to_file,
    get_project_dir,
    save_project_bytes,
    save_project_text,
    upsert_view_file,
)

logger = logging.getLogger(__name__)

SENSITIVE_HEADER_NAMES = frozenset(
    {
        "authorization",
        "cookie",
        "proxy-authorization",
        "x-api-key",
        "api-key",
        "x-auth-token",
        "x-access-token",
        "x-csrf-token",
        "x-xsrf-token",
    }
)
SAFE_REQUEST_HEADER_NAMES = frozenset({"content-type", "accept", "origin", "referer"})
UUID_SEGMENT_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
NUMERIC_SEGMENT_RE = re.compile(r"^\d+$")
HEX_TOKEN_SEGMENT_RE = re.compile(r"^[0-9a-f]{24,}$", re.IGNORECASE)
MAX_POST_DATA_PREVIEW = 2_000
MAX_API_REPORT_ENTRIES = 500

# Skip binary and media file links when crawling HTML pages
NON_HTML_EXTENSIONS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".bmp",
    ".avif",
    ".mp4",
    ".webm",
    ".mkv",
    ".mov",
    ".avi",
    ".mp3",
    ".wav",
    ".ogg",
    ".aac",
    ".flac",
    ".pdf",
    ".zip",
    ".rar",
    ".7z",
    ".tar",
    ".gz",
    ".exe",
    ".dmg",
    ".apk",
)


def _normalize_url_for_compare(url: str) -> str:
    # Normalize URL by removing fragment and trailing slash for comparison
    parsed = urlparse(url)
    clean_path = parsed.path.rstrip("/") or "/"
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), clean_path, "", parsed.query, ""))


def _normalize_endpoint_template(path: str) -> str:
    # Group REST paths by replacing numeric IDs, UUIDs, and long hex hashes
    if not path or path == "/":
        return "/"
    normalized_parts: list[str] = []
    for segment in path.split("/"):
        if not segment:
            continue
        if UUID_SEGMENT_RE.match(segment):
            normalized_parts.append("{uuid}")
        elif NUMERIC_SEGMENT_RE.match(segment):
            normalized_parts.append("{id}")
        elif HEX_TOKEN_SEGMENT_RE.match(segment):
            normalized_parts.append("{hash}")
        else:
            normalized_parts.append(segment)
    return "/" + "/".join(normalized_parts)


def _is_json_payload(content_type: str, body: bytes) -> bool:
    # Detect application/json, +json types, and plain text containing valid JSON
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime == "application/json" or mime.endswith("+json") or "json" in mime:
        return True
    if mime in ("", "text/plain"):
        stripped = body.lstrip()
        if stripped.startswith((b"{", b"[")):
            try:
                json.loads(stripped.decode("utf-8"))
                return True
            except Exception:
                return False
    return False


def _shell_single_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _build_curl_example(
    method: str,
    url: str,
    safe_headers: dict[str, str],
    auth_headers: list[str],
    post_data_preview: str | None,
) -> str:
    parts = ["curl", "-X", method.upper(), _shell_single_quote(url)]
    for header_name, header_val in sorted(safe_headers.items()):
        parts.extend(["-H", _shell_single_quote(f"{header_name}: {header_val}")])
    for auth_name in auth_headers:
        parts.extend(["-H", _shell_single_quote(f"{auth_name}: <REDACTED>")])
    if post_data_preview:
        parts.extend(["--data-raw", _shell_single_quote(post_data_preview)])
    return " ".join(parts)


class SiteScraper:
    def __init__(
        self,
        project: Analysis,
        on_progress: Callable[[str], None] | None = None,
    ):
        self.project = project
        self.project_dir = get_project_dir(project)
        self.on_progress = on_progress
        self.found_m3u8: set[str] = set()
        self.seen_scripts: set[str] = set()
        self.used_script_names: dict[str, str] = {}
        self.used_json_names: dict[str, str] = {}
        self.api_entries: list[dict[str, Any]] = []

    def _notify(self, message: str) -> None:
        if self.on_progress is None:
            return
        try:
            self.on_progress(message)
        except Exception:
            logger.debug("Ошибка callback прогресса для проекта %s", self.project.id, exc_info=True)

    def _extract_request_metadata(
        self,
        response,
        url: str,
        content_type: str,
        body_size: int,
        saved_rel_path: str,
    ) -> dict[str, Any]:
        parsed = urlparse(url)
        query_raw = parse_qs(parsed.query, keep_blank_values=True)
        query_params = {k: (v[0] if len(v) == 1 else v) for k, v in query_raw.items()}

        req = getattr(response, "request", None)
        method = "GET"
        resource_type = ""
        safe_headers: dict[str, str] = {}
        auth_headers: list[str] = []
        post_data_preview: str | None = None

        if req is not None:
            raw_method = getattr(req, "method", None)
            if isinstance(raw_method, str) and raw_method:
                method = raw_method.upper()
            raw_res_type = getattr(req, "resource_type", None)
            if isinstance(raw_res_type, str):
                resource_type = raw_res_type

            try:
                raw_headers = getattr(req, "headers", None)
                if isinstance(raw_headers, dict):
                    lower_headers = {str(k).lower(): str(v) for k, v in raw_headers.items()}
                    auth_headers = sorted(k for k in lower_headers if k in SENSITIVE_HEADER_NAMES)
                    safe_headers = {
                        k: v for k, v in lower_headers.items() if k in SAFE_REQUEST_HEADER_NAMES
                    }
            except Exception:
                pass

            try:
                raw_post_data = getattr(req, "post_data", None)
                if isinstance(raw_post_data, bytes):
                    raw_post_data = raw_post_data.decode("utf-8", errors="replace")
                if isinstance(raw_post_data, str) and raw_post_data:
                    if len(raw_post_data) > MAX_POST_DATA_PREVIEW:
                        post_data_preview = raw_post_data[:MAX_POST_DATA_PREVIEW] + "...[truncated]"
                    else:
                        post_data_preview = raw_post_data
            except Exception:
                pass

        raw_status = getattr(response, "status", None)
        status_code = raw_status if isinstance(raw_status, int) else None
        endpoint_template = _normalize_endpoint_template(parsed.path)

        return {
            "method": method,
            "url": url,
            "host": parsed.netloc.lower(),
            "path": parsed.path or "/",
            "endpoint_template": endpoint_template,
            "query_params": query_params,
            "status": status_code,
            "content_type": content_type.split(";", 1)[0].strip().lower(),
            "resource_type": resource_type,
            "auth_headers_present": auth_headers,
            "request_headers": safe_headers,
            "request_body_preview": post_data_preview,
            "response_size": body_size,
            "saved_file": saved_rel_path,
            "curl_example": _build_curl_example(
                method,
                url,
                safe_headers,
                auth_headers,
                post_data_preview,
            ),
        }

    def _on_response(self, response) -> None:
        content_type = (response.headers.get("content-type") or "").lower()
        url = response.url
        if ".m3u8" in url.lower() or "mpegurl" in content_type:
            self.found_m3u8.add(url)
            return

        mime_base = content_type.split(";", 1)[0].strip().lower()
        might_be_json = (
            mime_base == "application/json"
            or mime_base.endswith("+json")
            or "json" in mime_base
            or mime_base in ("", "text/plain")
        )
        if not might_be_json:
            return

        max_bytes = getattr(settings, "SCRAPER_MAX_FILE_BYTES", 50 * 1024 * 1024)
        content_length = response.headers.get("content-length")
        if content_length and content_length.isdigit() and int(content_length) > max_bytes:
            return

        try:
            body = response.body()
        except Exception:
            return
        if not body or len(body) > max_bytes:
            return
        if not _is_json_payload(content_type, body):
            return

        # Extract m3u8 URLs embedded in JSON API responses
        text_preview = body.decode("utf-8", errors="ignore")
        for match in M3U8_URL_RE.findall(text_preview):
            self.found_m3u8.add(match)

        raw_name = Path(urlparse(url).path).name or "response.json"
        if raw_name.lower() == "api_report.json":
            raw_name = "site_api_report.json"
        clean_name = build_unique_filename(
            raw_name,
            source_key=url,
            used_names=self.used_json_names,
            default="response.json",
            expected_ext="json",
        )
        save_project_bytes(self.project, clean_name, body, file_type="json", subdir="json")

        if len(self.api_entries) < MAX_API_REPORT_ENTRIES:
            self.api_entries.append(
                self._extract_request_metadata(
                    response=response,
                    url=url,
                    content_type=content_type,
                    body_size=len(body),
                    saved_rel_path=f"json/{clean_name}",
                )
            )

    def _save_api_report(self) -> ViewFile:
        # Save summary map of captured API requests to json/api_report.json
        grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
        for entry in self.api_entries:
            key = (entry["method"], entry["host"], entry["endpoint_template"])
            bucket = grouped.get(key)
            if bucket is None:
                bucket = {
                    "method": entry["method"],
                    "host": entry["host"],
                    "endpoint_template": entry["endpoint_template"],
                    "count": 0,
                    "statuses": set(),
                    "auth_headers_present": set(),
                    "query_param_keys": set(),
                    "sample_url": entry["url"],
                    "saved_files": [],
                    "curl_example": entry["curl_example"],
                }
                grouped[key] = bucket

            bucket["count"] += 1
            if entry["status"] is not None:
                bucket["statuses"].add(entry["status"])
            bucket["auth_headers_present"].update(entry["auth_headers_present"])
            bucket["query_param_keys"].update(entry["query_params"].keys())
            if entry["saved_file"] not in bucket["saved_files"]:
                bucket["saved_files"].append(entry["saved_file"])

        unique_endpoints = [
            {
                "method": b["method"],
                "host": b["host"],
                "endpoint_template": b["endpoint_template"],
                "count": b["count"],
                "statuses": sorted(b["statuses"]),
                "auth_headers_present": sorted(b["auth_headers_present"]),
                "query_param_keys": sorted(b["query_param_keys"]),
                "sample_url": b["sample_url"],
                "saved_files": b["saved_files"],
                "curl_example": b["curl_example"],
            }
            for b in sorted(grouped.values(), key=lambda x: (-x["count"], x["host"], x["endpoint_template"]))
        ]

        report = {
            "target_url": self.project.target_url,
            "total_api_responses": len(self.api_entries),
            "unique_endpoints_count": len(unique_endpoints),
            "hls_streams_found": sorted(self.found_m3u8),
            "unique_endpoints": unique_endpoints,
            "requests": self.api_entries,
        }
        return save_project_text(
            self.project,
            "api_report.json",
            json.dumps(report, ensure_ascii=False, indent=2),
            file_type="json",
            subdir="json",
        )

    def run(self) -> int:
        # Run core site analysis: HTML, internal pages, JS, JSON, API map, and HLS
        target_url = validate_target_url(self.project.target_url)
        timeout_ms = getattr(settings, "SCRAPER_NAV_TIMEOUT_MS", 60_000)
        page_wait_ms = getattr(settings, "SCRAPER_PAGE_WAIT_MS", 3_000)

        self._notify("Открываю страницу в headless-браузере...")
        with open_browser_page() as (context, page):
            page.on("response", self._on_response)
            try:
                page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
                try:
                    page.wait_for_load_state("networkidle", timeout=min(page_wait_ms + 3_000, 8_000))
                except PlaywrightTimeoutError:
                    pass
                page.wait_for_timeout(page_wait_ms)

                # Scroll slightly to trigger lazy SPA API requests
                try:
                    page.evaluate("() => window.scrollTo(0, Math.min(document.body.scrollHeight, 2000))")
                    page.wait_for_timeout(1_000)
                except Exception:
                    pass

                self._notify("Главная страница загружена, сохраняю HTML и JS-скрипты...")
                # Save main HTML page
                main_html = page.content()
                save_project_text(self.project, "index.html", main_html, file_type="html", subdir="html")

                # Extract browser cookies and headers for httpx
                headers, cookies = extract_browser_request_auth(context, page.url)

                # Download external JS scripts with deduplicated names
                self._collect_scripts(page, headers, cookies)

                # Crawl unique internal links up to SCRAPER_MAX_PAGES
                self._crawl_internal_links(page, timeout_ms, headers, cookies)
            except PlaywrightTimeoutError:
                logger.warning("Таймаут загрузки %s", target_url)
                raise

        # Resolve two step transcodings (e.g. SoundCloud) if no direct m3u8 found
        if not self.found_m3u8 and isinstance(main_html, str) and "transcodings" in main_html:
            detected_cid = next(
                (
                    str(e["query_params"]["client_id"])
                    for e in self.api_entries
                    if isinstance(e.get("query_params"), dict) and e["query_params"].get("client_id")
                ),
                None,
            )
            extra_m3u8, _ = _resolve_soundcloud_transcodings(
                [main_html],
                client_id=detected_cid,
                headers=headers,
            )
            self.found_m3u8.update(extra_m3u8)

        # Download discovered HLS streams via ffmpeg after closing browser
        if self.found_m3u8:
            self._notify(f"Скачиваю найденные HLS-потоки ({len(self.found_m3u8)})...")
            _download_hls_set(self.project, self.found_m3u8, referer=target_url)

        # Save aggregated API endpoints report
        self._notify(f"Формирую карту API-запросов (перехвачено {len(self.api_entries)})...")
        self._save_api_report()

        # Statically scan downloaded JS bundles for hidden API endpoints
        self._notify("Анализирую JS-скрипты на скрытые API-эндпоинты...")
        analyze_project_js_files(self.project)

        return self.project.files.count()

    def collect_all_links(self) -> ViewFile:
        # Crawl unique site sections and save all links to links/links.txt
        target_url = validate_target_url(self.project.target_url)
        timeout_ms = getattr(settings, "SCRAPER_NAV_TIMEOUT_MS", 60_000)
        page_wait_ms = getattr(settings, "SCRAPER_PAGE_WAIT_MS", 2_000)

        collected_links: list[str] = []

        def extract_page_hrefs(current_page) -> list[str]:
            result: list[str] = []
            for tag in current_page.query_selector_all("a[href], link[href]"):
                href = (tag.get_attribute("href") or "").strip()
                if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                    continue
                full_url = urljoin(current_page.url, href)
                if urlparse(full_url).scheme in ("http", "https"):
                    result.append(full_url)
            return result

        with open_browser_page() as (_, page):
            try:
                page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
                page.wait_for_timeout(page_wait_ms)
            except PlaywrightTimeoutError:
                logger.warning("Таймаут загрузки при сборе ссылок %s", target_url)
                raise

            collected_links.extend(extract_page_hrefs(page))
            urls_to_visit = self._select_internal_urls(page)

            for url in urls_to_visit:
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                    page.wait_for_timeout(min(page_wait_ms, 2_000))
                    collected_links.extend(extract_page_hrefs(page))
                except PlaywrightTimeoutError:
                    logger.info("Пропуск по таймауту при сборе ссылок: %s", url)
                    continue

        unique_links = list(dict.fromkeys(collected_links))
        content = ("\n".join(unique_links) + "\n") if unique_links else ""
        return save_project_text(
            self.project,
            "links.txt",
            content,
            file_type="other",
            subdir="links",
        )

    def _collect_scripts(self, page, headers: dict[str, str], cookies: dict[str, str]) -> None:
        for script_el in page.query_selector_all("script[src]"):
            src = (script_el.get_attribute("src") or "").strip()
            if not src:
                continue
            script_url = urljoin(page.url, src)
            if urlparse(script_url).scheme not in ("http", "https"):
                continue
            if script_url in self.seen_scripts:
                continue
            self.seen_scripts.add(script_url)

            raw_script_name = Path(urlparse(script_url).path).name or "script.js"
            clean_name = build_unique_filename(
                raw_script_name,
                source_key=script_url,
                used_names=self.used_script_names,
                default="script.js",
                expected_ext="js",
            )
            rel_path = f"js/{clean_name}"
            dest = safe_file_path(self.project_dir, rel_path)
            size = download_url_to_file(script_url, dest, headers=headers, cookies=cookies)
            if size is None:
                continue

            upsert_view_file(
                project=self.project,
                rel_path=rel_path,
                name=clean_name,
                file_type="js",
                file_size=size,
            )

    def _select_internal_urls(self, page) -> list[str]:
        # Select unique internal HTML pages grouped by first path segment
        start_normalized = _normalize_url_for_compare(page.url)
        base_host = urlparse(page.url).netloc.lower()
        max_pages = getattr(settings, "SCRAPER_MAX_PAGES", 15)

        seen_templates: set[str] = set()
        seen_urls: set[str] = {start_normalized}
        urls_to_visit: list[str] = []

        for link in page.query_selector_all("a[href]"):
            href = (link.get_attribute("href") or "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue

            full_url = urljoin(page.url, href)
            parsed = urlparse(full_url)
            if parsed.scheme not in ("http", "https") or parsed.netloc.lower() != base_host:
                continue
            if parsed.path.lower().endswith(NON_HTML_EXTENSIONS):
                continue

            normalized = _normalize_url_for_compare(full_url)
            if normalized in seen_urls:
                continue

            parts = [part for part in parsed.path.strip("/").split("/") if part]
            template = f"{parsed.netloc.lower()}/{parts[0]}" if parts else f"{parsed.netloc.lower()}/"
            if template in seen_templates:
                continue

            seen_templates.add(template)
            seen_urls.add(normalized)
            urls_to_visit.append(full_url)
            if len(urls_to_visit) >= max_pages:
                break

        return urls_to_visit

    def _crawl_internal_links(
        self,
        page,
        timeout_ms: int,
        headers: dict[str, str],
        cookies: dict[str, str],
    ) -> None:
        urls_to_visit = self._select_internal_urls(page)
        if urls_to_visit:
            self._notify(f"Обход внутренних страниц ({len(urls_to_visit)})...")
        for idx, url in enumerate(urls_to_visit, start=1):
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                page.wait_for_timeout(1500)
                save_project_text(
                    self.project,
                    f"page_{idx}.html",
                    page.content(),
                    file_type="html",
                    subdir="html",
                )
                self._collect_scripts(page, headers, cookies)
            except PlaywrightTimeoutError:
                logger.info("Пропуск по таймауту: %s", url)
                continue
