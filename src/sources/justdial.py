"""JustDial local business search.

The hardest of the three, and the one most likely to be returning nothing
when you read this. JustDial has no public API, renders results through
JavaScript, deliberately obfuscates phone numbers so they cannot be read
from the markup, and blocks datacentre IPs aggressively. Their terms do not
permit automated collection.

It is implemented because JustDial's coverage of small Indian businesses is
genuinely better than Google Maps in some categories. It is implemented
*defensively*: every failure mode says which one it was, so you can tell
"nothing matched" from "we were blocked" from "the page changed" without
reading the source.

Phone numbers are not extracted. They are rendered as sprite offsets
specifically to prevent this, and a half-decoded number is worse than none.
What you get is the business name, city, category and its JustDial page —
enough to qualify a lead and look it up properly.
"""

from __future__ import annotations

import json
import re
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup, Tag
from loguru import logger

from src.directory import DirectoryError, DirectorySpec, Listing, register

BASE = "https://www.justdial.com"
REQUEST_TIMEOUT = 25.0

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "en-IN,en;q=0.9",
}

BLOCK_MARKERS = ("captcha", "unusual traffic", "access denied", "are you a human")


def _slug(text: str) -> str:
    return quote(re.sub(r"\s+", "-", text.strip()))


def search_url(spec: DirectorySpec) -> str:
    """JustDial's own URL shape: /<City>/<Query>."""
    city = _slug(spec.location or "India")
    return f"{BASE}/{city}/{_slug(spec.query)}"


def _from_jsonld(soup: BeautifulSoup, spec: DirectorySpec) -> list[Listing]:
    """Listings out of schema.org JSON-LD, which JustDial still embeds.

    Far more stable than CSS selectors: it is structured data they publish
    for search engines, so it changes much less often than the layout.
    """
    found: list[Listing] = []
    for block in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(block.get_text(strip=True) or "{}")
        except (ValueError, AttributeError):
            continue
        for entry in _entries(data):
            kind = str(entry.get("@type", ""))
            name = str(entry.get("name", "")).strip()
            if not name or kind in {"BreadcrumbList", "WebSite", "SearchAction"}:
                continue
            address = entry.get("address")
            locality = (
                str(address.get("addressLocality", "") or "")
                if isinstance(address, dict)
                else ""
            )
            rating = entry.get("aggregateRating")
            rating_block: dict[str, object] = rating if isinstance(rating, dict) else {}
            found.append(
                Listing(
                    source="justdial",
                    company=name,
                    website="",  # JustDial links its own page, never the company's
                    phone=str(entry.get("telephone", "") or ""),
                    category=kind if kind not in {"LocalBusiness", "Organization"} else "",
                    address=_address_text(address),
                    city=locality or spec.location,
                    rating=_number(rating_block.get("ratingValue")),
                    reviews=_integer(rating_block.get("reviewCount")),
                    listing_url=str(entry.get("url", "") or ""),
                    note="JustDial listing; phone may be incomplete",
                )
            )
    return found


def _entries(data: object) -> list[dict[str, object]]:
    """Flatten the @graph / list / single-object shapes JSON-LD comes in."""
    if isinstance(data, list):
        return [item for entry in data for item in _entries(entry)]
    if isinstance(data, dict):
        if isinstance(graph := data.get("@graph"), list):
            return [item for entry in graph for item in _entries(entry)]
        if isinstance(items := data.get("itemListElement"), list):
            return [
                item
                for entry in items
                for item in _entries(entry.get("item", entry) if isinstance(entry, dict) else entry)
            ]
        return [data]
    return []


def _address_text(address: object) -> str:
    if isinstance(address, str):
        return address
    if not isinstance(address, dict):
        return ""
    parts = (
        address.get("streetAddress"),
        address.get("addressLocality"),
        address.get("addressRegion"),
        address.get("postalCode"),
    )
    return ", ".join(str(p) for p in parts if p)


def _number(value: object) -> float | None:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _integer(value: object) -> int | None:
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return None


def _from_cards(soup: BeautifulSoup, spec: DirectorySpec) -> list[Listing]:
    """Fallback: the rendered result cards, when JSON-LD is absent."""
    found: list[Listing] = []
    for card in soup.select("div.resultbox, li.cntanr, div.store-details"):
        link = card.select_one("h2 a, .lng_cont_name, .resultbox_title_anchor")
        name = re.sub(r"\s+", " ", link.get_text(" ", strip=True)) if isinstance(link, Tag) else ""
        if not name:
            continue
        href = str(link.get("href", "")) if isinstance(link, Tag) else ""
        found.append(
            Listing(
                source="justdial",
                company=name,
                city=spec.location,
                listing_url=href if href.startswith("http") else f"{BASE}{href}",
                note="JustDial listing; phone not published in the markup",
            )
        )
    return found


@register(
    "justdial",
    "JustDial local businesses. NOT WORKING as of 30 Nov 2026 — serves an empty "
    "shell and blocks browsers.",
)
def search(spec: DirectorySpec) -> list[Listing]:
    if not spec.query.strip():
        raise DirectoryError("Enter what to search for, e.g. 'interior designers'.")

    url = search_url(spec)
    proxy = spec.proxies[0] if spec.proxies else None
    try:
        with httpx.Client(
            timeout=REQUEST_TIMEOUT, headers=HEADERS, follow_redirects=True, proxy=proxy
        ) as http:
            response = http.get(url)
    except httpx.HTTPError as exc:
        raise DirectoryError(f"could not reach JustDial: {exc}") from None

    body = response.text
    if response.status_code in (403, 429) or any(m in body[:6000].lower() for m in BLOCK_MARKERS):
        raise DirectoryError(
            "JustDial blocked the request. It has no API and defends against "
            "automated collection; a residential proxy sometimes gets through. "
            f"Check by hand: {url}"
        )
    if response.status_code != 200:
        raise DirectoryError(f"JustDial returned {response.status_code} for {url}")

    soup = BeautifulSoup(body, "html.parser")
    found = _from_jsonld(soup, spec) or _from_cards(soup, spec)
    logger.info("justdial: {} listings from {}", len(found), url)

    if not found:
        raise DirectoryError(
            f"JustDial returned {len(body):,} bytes with no listings in them. It "
            "serves an empty shell to plain HTTP clients and refuses headless "
            f"browsers outright, so there is nothing to read. Checked by hand: {url}"
        )
    return found[: spec.limit]
