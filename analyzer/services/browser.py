import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import logging
import sys
import warnings

from django.core.exceptions import ValidationError
from playwright.sync_api import BrowserContext, Page, Route, sync_playwright

from .security import validate_target_url

logger = logging.getLogger(__name__)


def _ensure_playwright_event_loop_policy() -> None:
    # Ensure ProactorEventLoop on Windows for Playwright subprocesses
    if sys.platform != "win32":
        return
    proactor_cls = getattr(asyncio, "WindowsProactorEventLoopPolicy", None)
    if proactor_cls is None:
        return
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        if not isinstance(asyncio.get_event_loop_policy(), proactor_cls):
            asyncio.set_event_loop_policy(proactor_cls())

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def ssrf_route_guard(route: Route) -> None:
    # Block SSRF redirects and private IP requests inside Chromium
    url = route.request.url
    if url.startswith(("data:", "blob:", "about:")):
        route.continue_()
        return
    try:
        validate_target_url(url)
    except ValidationError:
        logger.warning("Заблокирован SSRF-запрос в браузере: %s", url)
        route.abort("blockedbyclient")
        return
    route.continue_()


@contextmanager
def open_browser_page() -> Iterator[tuple[BrowserContext, Page]]:
    # Open isolated headless Chromium session with SSRF guard
    _ensure_playwright_event_loop_policy()
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--autoplay-policy=no-user-gesture-required",
                "--disable-dev-shm-usage",
                "--no-sandbox",
            ],
        )
        context = browser.new_context(user_agent=DEFAULT_USER_AGENT)
        page = context.new_page()
        page.route("**/*", ssrf_route_guard)
        try:
            yield context, page
        finally:
            context.close()
            browser.close()


def extract_browser_request_auth(
    context: BrowserContext,
    page_url: str,
) -> tuple[dict[str, str], dict[str, str]]:
    # Extract browser headers and cookies for httpx streaming downloads
    headers = {
        "Referer": page_url,
        "User-Agent": DEFAULT_USER_AGENT,
    }
    cookies = {cookie["name"]: cookie["value"] for cookie in context.cookies()}
    return headers, cookies
