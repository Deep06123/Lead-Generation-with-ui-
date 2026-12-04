import time
from urllib.parse import urlsplit, urlunsplit

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from src import sitecheck
from src.extractor import _clean_html_with_beautifulsoup, extract_homepage_text
from src.models import HomepageContent

_RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TimeoutException | httpx.NetworkError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _RETRYABLE_STATUS
    return False


def url_candidates(url: str) -> list[str]:
    """Build the fallback ladder for one homepage.

    Apollo exports are inconsistent about scheme and the www prefix, and plenty of
    hosts serve only one of the four combinations. Trying them in order recovers
    leads that a single attempt drops as 404 or ConnectError.
    """
    parts = urlsplit(url if "://" in url else f"https://{url}")
    host = parts.netloc
    if not host:
        return [url]

    hosts = [host]
    bare = host[4:] if host.startswith("www.") else host
    alt = bare if host.startswith("www.") else f"www.{host}"
    for option in (alt, bare):
        if option not in hosts:
            hosts.append(option)

    schemes = [parts.scheme or "https"]
    if "http" not in schemes:
        schemes.append("http")
    schemes.append("http" if schemes[0] == "https" else "https")

    seen: list[str] = []
    for scheme in dict.fromkeys(schemes):
        for candidate_host in hosts:
            candidate = urlunsplit((scheme, candidate_host, parts.path, parts.query, ""))
            if candidate not in seen:
                seen.append(candidate)
    return seen


class WebsiteClient:
    def __init__(self, timeout: float, user_agent: str) -> None:
        self.client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": user_agent},
        )

    def close(self) -> None:
        self.client.close()

    @retry(
        retry=retry_if_exception(_is_retryable),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=4),
        reraise=True,
    )
    def _fetch_one(self, url: str) -> HomepageContent:
        started = time.monotonic()
        response = self.client.get(url)
        # Timed around the request alone. Parsing and extraction are our cost,
        # not theirs, and counting them would call a fast site slow.
        elapsed = time.monotonic() - started
        response.raise_for_status()
        content_type = response.headers.get("content-type", "")
        if "html" not in content_type.lower():
            raise ValueError(f"Homepage returned unsupported content type: {content_type}")

        signals = sitecheck.check(response.text, str(response.url), elapsed)

        text = extract_homepage_text(response.text)
        if not text:
            text = _clean_html_with_beautifulsoup(response.text)
        if not text:
            raise ValueError("Homepage contained no meaningful text")
        return HomepageContent(url=str(response.url), text=text, signals=signals)

    def fetch(self, url: str) -> HomepageContent:
        failures: list[str] = []
        for candidate in url_candidates(url):
            try:
                return self._fetch_one(candidate)
            except Exception as exc:
                failures.append(f"{candidate}: {type(exc).__name__}: {exc}")
        raise RuntimeError("Could not fetch homepage. Tried " + " | ".join(failures))

    def __enter__(self) -> "WebsiteClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
