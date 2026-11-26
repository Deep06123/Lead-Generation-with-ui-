import asyncio
from typing import Final

from bs4 import BeautifulSoup, Tag

try:
    from crawl4ai import AsyncWebCrawler, CrawlerRunConfig
except ImportError:  # pragma: no cover - optional dependency
    AsyncWebCrawler = None
    CrawlerRunConfig = None


_NOISE_TAGS: Final[list[str]] = ["script", "style", "nav", "footer", "noscript", "svg"]
_CONTENT_SELECTOR: Final[str] = "h1, h2, h3, main p, article p, section p"
_MIN_USEFUL_LEN: Final[int] = 40


def _clean_html_with_beautifulsoup(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(_NOISE_TAGS):
        if isinstance(tag, Tag):
            tag.decompose()

    parts: list[str] = []
    if soup.title and soup.title.string:
        title = soup.title.string.strip()
        if title:
            parts.append(title)
    for element in soup.select(_CONTENT_SELECTOR):
        if not isinstance(element, Tag):
            continue
        text = " ".join(element.get_text(" ", strip=True).split())
        if text and text not in parts:
            parts.append(text)
    return "\n".join(parts)


def _truncate(text: str, max_characters: int) -> str:
    return text[:max_characters] if len(text) > max_characters else text


async def _crawl_with_crawl4ai(url: str, max_characters: int) -> str | None:
    if AsyncWebCrawler is None or CrawlerRunConfig is None:
        return None
    config = CrawlerRunConfig(
        word_count_threshold=10,
        exclude_external_links=True,
        exclude_social_media_links=True,
        remove_overlay_elements=True,
        process_iframes=False,
    )
    async with AsyncWebCrawler() as crawler:
        result = await crawler.arun(url=url, config=config)
    markdown = getattr(result, "markdown", None)
    if markdown is None:
        return None
    raw = getattr(markdown, "raw_markdown", None) or str(markdown)
    cleaned = raw.strip()
    if len(cleaned) < _MIN_USEFUL_LEN:
        return None
    return _truncate(cleaned, max_characters)


def extract_homepage_text(html_or_url: str, max_characters: int = 12_000) -> str:
    """Extract clean text from a homepage.

    Tries Crawl4AI first when it looks like a URL. Falls back to BeautifulSoup
    parsing of the supplied HTML string.
    """
    if html_or_url.startswith(("http://", "https://")):
        try:
            crawled = asyncio.run(_crawl_with_crawl4ai(html_or_url, max_characters))
        except Exception:
            crawled = None
        if crawled:
            return crawled
    return _truncate(_clean_html_with_beautifulsoup(html_or_url), max_characters)