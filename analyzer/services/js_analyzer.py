import json
import logging
import re
from typing import Any
from urllib.parse import urlparse

from django.conf import settings

from analyzer.models import Analysis, ViewFile
from .storage_service import resolve_project_file, save_project_text

logger = logging.getLogger(__name__)

DEFAULT_MAX_JS_SCAN_BYTES = 10 * 1024 * 1024  # 10 MB per JS file

NOISE_HOSTS = frozenset(
    {
        "www.w3.org",
        "w3.org",
        "schemas.microsoft.com",
        "schema.org",
        "reactjs.org",
        "react.dev",
        "developer.mozilla.org",
        "mozilla.org",
        "opensource.org",
        "github.com",
        "npmjs.com",
        "www.npmjs.com",
        "webpack.js.org",
        "babeljs.io",
        "tc39.es",
        "localhost",
        "127.0.0.1",
    }
)

STATIC_ASSET_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".css",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".map",
)

FULL_URL_RE = re.compile(
    r"""(?P<quote>['"`])(?P<url>https?://[A-Za-z0-9._~:/?#\[\]@!$&()*+,;=%${}\-]{4,300})(?P=quote)"""
)
WS_URL_RE = re.compile(
    r"""(?P<quote>['"`])(?P<url>wss?://[A-Za-z0-9._~:/?#\[\]@!$&()*+,;=%${}\-]{4,300})(?P=quote)"""
)
RELATIVE_API_PATH_RE = re.compile(
    r"""(?P<quote>['"`])(?P<path>/(?:api|v[1-9]\d*|graphql|gql|rest|oauth2?|auth|rpc|trpc|internal|public)(?:/[A-Za-z0-9._~:@!$&()*+,;=%${}\[\]\-]*)+)(?P=quote)""",
    re.IGNORECASE,
)
FETCH_CALL_RE = re.compile(
    r"""\bfetch\s*\(\s*(?P<quote>['"`])(?P<target>[^'"`\s]{2,260})(?P=quote)(?:\s*,\s*\{(?P<opts>[^{}]{0,300})\})?""",
    re.IGNORECASE,
)
AXIOS_CALL_RE = re.compile(
    r"""\baxios\s*\.\s*(?P<method>get|post|put|patch|delete|head|options|request)\s*\(\s*(?P<quote>['"`])(?P<target>[^'"`\s]{2,260})(?P=quote)""",
    re.IGNORECASE,
)
XHR_OPEN_RE = re.compile(
    r"""\.open\s*\(\s*['"](?P<method>GET|POST|PUT|PATCH|DELETE|OPTIONS|HEAD)['"]\s*,\s*(?P<quote>['"`])(?P<target>[^'"`\s]{2,260})(?P=quote)""",
    re.IGNORECASE,
)
GRAPHQL_OP_RE = re.compile(
    r"""\b(?P<kind>query|mutation|subscription)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]{2,80})\s*[({]"""
)
CONFIG_HINT_RE = re.compile(
    r"""(?:['"]?(?P<key>client_id|clientId|apiKey|api_key|appId|app_id|baseURL|baseUrl|apiBase|graphqlEndpoint|NEXT_PUBLIC_[A-Z0-9_]+|VITE_[A-Z0-9_]+|REACT_APP_[A-Z0-9_]+)['"]?\s*[:=]\s*['"](?P<val>[^'"\r\n]{3,160})['"])"""
)
TEMPLATE_EXPR_RE = re.compile(r"\$\{[^}]{1,80}\}")


def _clean_template_interpolations(raw: str) -> str:
    return TEMPLATE_EXPR_RE.sub("{param}", raw.strip())


def _is_interesting_api_url(url: str) -> bool:
    cleaned = _clean_template_interpolations(url)
    parsed = urlparse(cleaned)
    host = parsed.netloc.lower()
    if not host or host in NOISE_HOSTS:
        return False
    path_lower = parsed.path.lower()
    if path_lower.endswith(STATIC_ASSET_EXTENSIONS):
        return False
    if host.startswith(("api.", "api-", "gateway.", "graphql.")):
        return True
    api_markers = (
        "/api/",
        "/api-",
        "/v1/",
        "/v2/",
        "/v3/",
        "/v4/",
        "/graphql",
        "/gql",
        "/oauth",
        "/auth/",
        "/token",
        "/rest/",
        "/rpc",
        "/trpc",
        "/stream",
        ".json",
        ".m3u8",
    )
    return any(marker in path_lower or marker in parsed.query.lower() for marker in api_markers)


def _mask_hint_value(key: str, val: str) -> str:
    lower_key = key.lower()
    if any(tok in lower_key for tok in ("key", "secret", "token")) and not val.startswith(("http://", "https://", "/")):
        if len(val) <= 8:
            return "***"
        return f"{val[:4]}...{val[-3:]}"
    return val


def scan_js_source(source: str) -> dict[str, Any]:
    # Extract API URLs, paths, HTTP calls, WebSockets, and GraphQL from JS source
    api_urls: set[str] = set()
    ws_urls: set[str] = set()
    relative_endpoints: set[str] = set()
    http_calls: list[dict[str, str]] = []
    seen_calls: set[tuple[str, str]] = set()
    graphql_ops: set[str] = set()
    config_hints: dict[str, str] = {}

    for match in FULL_URL_RE.finditer(source):
        raw_url = match.group("url")
        if _is_interesting_api_url(raw_url):
            api_urls.add(_clean_template_interpolations(raw_url))

    for match in WS_URL_RE.finditer(source):
        ws_urls.add(_clean_template_interpolations(match.group("url")))

    for match in RELATIVE_API_PATH_RE.finditer(source):
        path = _clean_template_interpolations(match.group("path"))
        if not path.lower().endswith(STATIC_ASSET_EXTENSIONS):
            relative_endpoints.add(path)

    for match in FETCH_CALL_RE.finditer(source):
        target = _clean_template_interpolations(match.group("target"))
        opts = match.group("opts") or ""
        method_match = re.search(r"""method\s*:\s*['"]([A-Za-z]+)['"]""", opts, re.IGNORECASE)
        method = method_match.group(1).upper() if method_match else "GET"
        key = (method, target)
        if key not in seen_calls:
            seen_calls.add(key)
            http_calls.append({"client": "fetch", "method": method, "target": target})

    for match in AXIOS_CALL_RE.finditer(source):
        method = match.group("method").upper()
        target = _clean_template_interpolations(match.group("target"))
        key = (method, target)
        if key not in seen_calls:
            seen_calls.add(key)
            http_calls.append({"client": "axios", "method": method, "target": target})

    for match in XHR_OPEN_RE.finditer(source):
        method = match.group("method").upper()
        target = _clean_template_interpolations(match.group("target"))
        key = (method, target)
        if key not in seen_calls:
            seen_calls.add(key)
            http_calls.append({"client": "xhr", "method": method, "target": target})

    for match in GRAPHQL_OP_RE.finditer(source):
        graphql_ops.add(f"{match.group('kind')} {match.group('name')}")

    for match in CONFIG_HINT_RE.finditer(source):
        key = match.group("key")
        val = match.group("val").strip()
        if key not in config_hints and len(config_hints) < 100:
            config_hints[key] = _mask_hint_value(key, val)

    return {
        "api_urls": sorted(api_urls),
        "websocket_urls": sorted(ws_urls),
        "relative_endpoints": sorted(relative_endpoints),
        "http_client_calls": http_calls[:200],
        "graphql_operations": sorted(graphql_ops)[:100],
        "config_hints": config_hints,
    }


def analyze_project_js_files(project: Analysis) -> ViewFile:
    # Scan all project JS files and save json/js_endpoints_report.json
    max_bytes = getattr(settings, "JS_ANALYZER_MAX_FILE_BYTES", DEFAULT_MAX_JS_SCAN_BYTES)
    js_files = list(project.files.filter(file_type="js").order_by("created_at", "id"))

    all_api_urls: dict[str, list[str]] = {}
    all_ws_urls: dict[str, list[str]] = {}
    all_relative: dict[str, list[str]] = {}
    all_calls: list[dict[str, str]] = []
    seen_global_calls: set[tuple[str, str, str]] = set()
    all_graphql: set[str] = set()
    all_hints: dict[str, Any] = {}
    scanned_files: list[str] = []

    for vf in js_files:
        try:
            file_path = resolve_project_file(project, vf)
        except Exception:
            continue
        if not file_path.is_file():
            continue
        if file_path.stat().st_size > max_bytes:
            logger.info("Пропуск слишком большого JS при статическом анализе: %s", vf.name)
            continue

        source = file_path.read_text(encoding="utf-8", errors="ignore")
        scanned_files.append(vf.name)
        extracted = scan_js_source(source)

        for u in extracted["api_urls"]:
            all_api_urls.setdefault(u, []).append(vf.name)
        for ws in extracted["websocket_urls"]:
            all_ws_urls.setdefault(ws, []).append(vf.name)
        for rel in extracted["relative_endpoints"]:
            all_relative.setdefault(rel, []).append(vf.name)
        for call in extracted["http_client_calls"]:
            gkey = (call["client"], call["method"], call["target"])
            if gkey not in seen_global_calls and len(all_calls) < 300:
                seen_global_calls.add(gkey)
                all_calls.append({**call, "source_file": vf.name})
        all_graphql.update(extracted["graphql_operations"])
        for k, v in extracted["config_hints"].items():
            all_hints.setdefault(k, {"value": v, "source_file": vf.name})

    report = {
        "target_url": project.target_url,
        "scanned_js_files_count": len(scanned_files),
        "scanned_js_files": scanned_files,
        "summary": {
            "api_urls_count": len(all_api_urls),
            "relative_endpoints_count": len(all_relative),
            "websocket_urls_count": len(all_ws_urls),
            "http_client_calls_count": len(all_calls),
            "graphql_operations_count": len(all_graphql),
            "config_hints_count": len(all_hints),
        },
        "api_urls": [{"url": k, "sources": v} for k, v in sorted(all_api_urls.items())],
        "relative_endpoints": [{"endpoint": k, "sources": v} for k, v in sorted(all_relative.items())],
        "websocket_urls": [{"url": k, "sources": v} for k, v in sorted(all_ws_urls.items())],
        "http_client_calls": all_calls,
        "graphql_operations": sorted(all_graphql),
        "config_hints": all_hints,
    }
    return save_project_text(
        project,
        "js_endpoints_report.json",
        json.dumps(report, ensure_ascii=False, indent=2),
        file_type="json",
        subdir="json",
    )
