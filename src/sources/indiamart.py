"""IndiaMART supplier search.

Measured on 30 Nov 2026, this does not work, and the reason is not a stale
selector. IndiaMART caps its response to non-browser clients at exactly
30,000 bytes and ships a Next.js shell whose `searchResponse` is null: it
parses the query (the page echoes back the right keyword and city) and then
returns no results. A headless browser fares no better — the page loads
GoKwik bot fingerprinting and never requests the listings at all.

Worse, the shell is padded with hardcoded placeholder cards. A search for
"dentists in Mohali" comes back decorated with "cotton t-shirts supplier,
Noida". Those carry class names beginning `static`, and `_is_placeholder()`
refuses them explicitly, because a source that invents plausible leads is far
more dangerous than one that returns none.

The code is kept because IndiaMART is the only B2B supplier directory here
and this may change. It is written to fail loudly and never to guess. There
is no public search API — IndiaMART's API is for sellers pulling their own
enquiries — and their terms do not permit automated collection.
"""

from __future__ import annotations

import re
import time
from urllib.parse import quote_plus

import httpx
from bs4 import BeautifulSoup, Tag
from loguru import logger

from src.directory import DirectoryError, DirectorySpec, Listing, register

SEARCH_URL = "https://dir.indiamart.com/search.mp"
PER_PAGE = 20
MAX_PAGES = 6
REQUEST_TIMEOUT = 25.0
PAUSE_SECONDS = 1.5

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-IN,en;q=0.9",
}

# Company cards have carried these class names for a while. Several are tried
# because IndiaMART serves more than one layout.
CARD_SELECTORS = ("div.card", "div.prd-card", "li.lst")

# The size the server truncates a non-browser response to. Seeing exactly
# this is the signature of the shell, not of a page that merely matched little.
TRUNCATED_BYTES = 30000

# Placeholder cards baked into the shell. They are not search results and
# must never be read as leads — see the module docstring.
PLACEHOLDER_PREFIX = "static"
NAME_SELECTORS = ("div.companyname a", ".cmp-name", "h2 a", ".prd-name")
CITY_SELECTORS = ("span.highlight", ".clg", ".cityname")


def _text(node: Tag | None) -> str:
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)) if node else ""


def _first(card: Tag, selectors: tuple[str, ...]) -> str:
    for selector in selectors:
        if found := card.select_one(selector):
            if text := _text(found):
                return text
    return ""


def _is_placeholder(card: Tag) -> bool:
    """Whether this card is shell decoration rather than a search result."""
    classes: list[str] = [str(c) for c in (card.get("class") or [])]
    if any(c.startswith(PLACEHOLDER_PREFIX) for c in classes):
        return True
    return any(
        str(c).startswith(PLACEHOLDER_PREFIX)
        for node in card.find_all(True)
        for c in (node.get("class") or [])
    )


def _card_listing(card: Tag, fallback_city: str) -> Listing | None:
    if _is_placeholder(card):
        return None
    name = _first(card, NAME_SELECTORS)
    if not name or len(name) < 2:
        return None
    link = card.select_one("div.companyname a, .cmp-name a, h2 a")
    href = str(link.get("href", "")) if isinstance(link, Tag) else ""
    # A tel: link is the only place a number appears without clicking through.
    phone = ""
    if tel := card.select_one('a[href^="tel:"]'):
        phone = str(tel.get("href", "")).removeprefix("tel:").strip()
    return Listing(
        source="indiamart",
        company=name,
        # The href is the supplier's IndiaMART page, not their own site, so it
        # is recorded as the listing, never as `website`.
        listing_url=href if href.startswith("http") else "",
        phone=phone,
        city=_first(card, CITY_SELECTORS) or fallback_city,
        note="IndiaMART supplier listing; no company website published",
    )


@register(
    "indiamart",
    "IndiaMART B2B suppliers. NOT WORKING as of 30 Nov 2026 — results are "
    "withheld from non-browser clients.",
)
def search(spec: DirectorySpec) -> list[Listing]:
    if not spec.query.strip():
        raise DirectoryError("Enter what to search for, e.g. 'furniture manufacturer'.")

    found: list[Listing] = []
    blocked = 0
    proxy = spec.proxies[0] if spec.proxies else None

    with httpx.Client(
        timeout=REQUEST_TIMEOUT, headers=HEADERS, follow_redirects=True, proxy=proxy
    ) as http:
        for page in range(1, MAX_PAGES + 1):
            if len(found) >= spec.limit:
                break
            params = {"ss": spec.query, "page": str(page)}
            if spec.location:
                params["cq"] = spec.location
            try:
                response = http.get(SEARCH_URL, params=params)
            except httpx.HTTPError as exc:
                raise DirectoryError(f"could not reach IndiaMART: {exc}") from None

            if response.status_code in (403, 429) or "captcha" in response.text[:4000].lower():
                blocked += 1
                break
            if response.status_code != 200:
                raise DirectoryError(f"IndiaMART returned {response.status_code}")

            if len(response.content) == TRUNCATED_BYTES:
                raise DirectoryError(
                    "IndiaMART served its truncated shell (exactly "
                    f"{TRUNCATED_BYTES:,} bytes) with no results in it. It withholds "
                    "listings from non-browser clients and renders them in JavaScript, "
                    "so there is nothing here to read. Use google_maps instead."
                )

            cards: list[Tag] = []
            soup = BeautifulSoup(response.text, "html.parser")
            for selector in CARD_SELECTORS:
                if cards := soup.select(selector):
                    break
            if not cards:
                break

            before = len(found)
            found.extend(
                item
                for card in cards
                if (item := _card_listing(card, spec.location)) is not None
            )
            logger.info("indiamart page {}: {} listings", page, len(found) - before)
            if len(found) == before:
                break
            time.sleep(PAUSE_SECONDS)

    if blocked and not found:
        raise DirectoryError(
            "IndiaMART blocked the request (captcha or 403). It has no API and does "
            "not permit automated collection; a proxy may get through, or use "
            "google_maps instead."
        )
    if not found:
        raise DirectoryError(
            "IndiaMART returned no readable listings. Its search results are rendered "
            "in JavaScript and withheld from plain HTTP clients, so this is expected "
            "rather than a stale selector. Use google_maps or mca instead."
        )
    return found[: spec.limit]


def search_url(spec: DirectorySpec) -> str:
    """The same search as a URL, for checking by hand what the scraper saw."""
    url = f"{SEARCH_URL}?ss={quote_plus(spec.query)}"
    return f"{url}&cq={quote_plus(spec.location)}" if spec.location else url
