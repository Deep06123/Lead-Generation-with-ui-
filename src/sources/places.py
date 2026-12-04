"""Google Maps, through the official Places API (New).

Text Search, not HTML scraping: scraping maps.google.com is against Google's
terms and breaks weekly, while this is a documented endpoint with a stable
contract.

Cost, because it is easy to get wrong: asking for `websiteUri` moves the
whole request to the Enterprise SKU — about $35 per 1,000 requests, with the
free monthly allowance dropping from 5,000 requests to 1,000. We need that
field (a missing website *is* the lead), so every search here bills at that
rate. One request returns up to 20 places, so a 100-business search is five
requests, and the free allowance covers roughly 20,000 businesses a month.
`estimate_requests()` exists so a caller can say this out loud first.

"Has no website" is not something the API can filter on, so we fetch
everything and filter here — you pay for the businesses that do have one.
"""

from __future__ import annotations

import os

import httpx
from loguru import logger

from src.directory import DirectoryError, DirectorySpec, Listing, register

ENDPOINT = "https://places.googleapis.com/v1/places:searchText"
API_KEY_ENV = "GOOGLE_MAPS_API_KEY"

# Only what we use. Every extra field costs money and `websiteUri` alone
# already sets the SKU, so there is nothing to gain from trimming further.
FIELDS = ",".join(
    (
        "places.displayName",
        "places.formattedAddress",
        "places.websiteUri",
        "places.nationalPhoneNumber",
        "places.internationalPhoneNumber",
        "places.rating",
        "places.userRatingCount",
        "places.primaryTypeDisplayName",
        "places.businessStatus",
        "places.googleMapsUri",
        "nextPageToken",
    )
)

PAGE_SIZE = 20  # the API's maximum
MAX_PAGES = 10  # the API stops paginating here anyway
REQUEST_TIMEOUT = 30.0
COST_PER_1000_REQUESTS_USD = 35.0


def api_key() -> str:
    return os.getenv(API_KEY_ENV, "").strip()


def estimate_requests(limit: int) -> int:
    """How many billable requests a search for `limit` businesses will take."""
    return max(1, min(-(-limit // PAGE_SIZE), MAX_PAGES))


def estimate_cost(limit: int) -> float:
    return estimate_requests(limit) * COST_PER_1000_REQUESTS_USD / 1000


def _text_query(spec: DirectorySpec) -> str:
    return " in ".join(part for part in (spec.query, spec.location) if part.strip())


def _nested_text(place: dict[str, object], key: str) -> str:
    """Pull `.text` out of a localized-string field, e.g. displayName."""
    value = place.get(key)
    return str(value.get("text", "") or "").strip() if isinstance(value, dict) else ""


def _listing(place: dict[str, object]) -> Listing | None:
    name = _nested_text(place, "displayName")
    if not name:
        return None
    if place.get("businessStatus") in {"CLOSED_PERMANENTLY", "CLOSED_TEMPORARILY"}:
        return None

    address = str(place.get("formattedAddress", "") or "")
    rating = place.get("rating")
    reviews = place.get("userRatingCount")
    return Listing(
        source="google_maps",
        company=name,
        website=str(place.get("websiteUri", "") or ""),
        phone=str(
            place.get("internationalPhoneNumber") or place.get("nationalPhoneNumber") or ""
        ),
        category=_nested_text(place, "primaryTypeDisplayName"),
        address=address,
        # "12, Phase 7, Mohali, Punjab 160055, India" — the town is the
        # third-from-last part often enough to be worth having for dedupe.
        city=city_from_address(address),
        rating=float(rating) if isinstance(rating, (int, float)) else None,
        reviews=int(reviews) if isinstance(reviews, (int, float)) else None,
        listing_url=str(place.get("googleMapsUri", "") or ""),
    )


def city_from_address(address: str) -> str:
    """The town out of a one-line postal address. Shared with mapscrape."""
    parts = [p.strip() for p in address.split(",") if p.strip()]
    # Last is the country, second-to-last is usually "State PIN".
    return parts[-3] if len(parts) >= 3 else (parts[0] if parts else "")


@register("google_maps", "Google Maps via the official Places API. Needs GOOGLE_MAPS_API_KEY.")
def search(spec: DirectorySpec) -> list[Listing]:
    key = api_key()
    if not key:
        raise DirectoryError(
            f"{API_KEY_ENV} is not set. Create a key in Google Cloud with the "
            "Places API (New) enabled and billing on, then put it in .env."
        )
    query = _text_query(spec)
    if not query:
        raise DirectoryError("Enter what to search for, e.g. 'dentists'.")

    found: list[Listing] = []
    token: str | None = None
    proxy = spec.proxies[0] if spec.proxies else None

    with httpx.Client(timeout=REQUEST_TIMEOUT, proxy=proxy) as http:
        for page in range(MAX_PAGES):
            body: dict[str, object] = {
                "textQuery": query,
                "pageSize": PAGE_SIZE,
                "regionCode": (spec.country or "in").upper()[:2],
            }
            if token:
                body["pageToken"] = token
            try:
                response = http.post(
                    ENDPOINT,
                    json=body,
                    headers={
                        "X-Goog-Api-Key": key,
                        "X-Goog-FieldMask": FIELDS,
                        "Content-Type": "application/json",
                    },
                )
            except httpx.HTTPError as exc:
                raise DirectoryError(f"could not reach the Places API: {exc}") from None

            if response.status_code != 200:
                raise DirectoryError(_explain(response))

            payload = response.json()
            places = payload.get("places") or []
            found.extend(item for place in places if (item := _listing(place)))
            logger.info("google_maps page {}: {} places", page + 1, len(places))

            token = payload.get("nextPageToken")
            if not token or len(found) >= spec.limit:
                break

    return found[: spec.limit]


def _explain(response: httpx.Response) -> str:
    """Turn a Places API error into something actionable."""
    try:
        message = str(((response.json() or {}).get("error") or {}).get("message", "")).strip()
    except ValueError:
        message = ""
    message = message or response.text[:200]
    hints = {
        403: " — check the key is allowed to call Places API (New) and has no referrer restriction",
        429: " — the project's quota is used up",
        400: " — the request was rejected; check the country code",
    }
    return f"Places API {response.status_code}: {message}{hints.get(response.status_code, '')}"
