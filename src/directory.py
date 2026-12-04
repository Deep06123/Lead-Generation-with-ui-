"""Business directories as a lead source.

The other half of `src.jobs`. A job ad says a company has work it cannot
staff; a directory listing says a company exists, how busy it looks, and
whether it has a website at all. For selling web development the second
signal is the stronger one: a restaurant with four hundred reviews and no
site is a better prospect than one with a site already.

Each source returns the same `Listing`, and this module writes them to a
CSV that `src.loader` reads back. Nothing here contacts anybody.

Two of the sources are the same directory by different means:
`google_maps` goes through the paid official Places API, and
`google_maps_scrape` through a scraper you host yourself. They find the
same businesses and merge into one row, so asking for both is wasteful
rather than wrong.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pandas as pd
from loguru import logger

# Written in this order; `source`, `company` and `website` are what the
# loader keys on, the rest is evidence for the prompt and for a human.
COLUMNS = (
    "source",
    "company",
    "website",
    "email",
    "phone",
    "category",
    "address",
    "city",
    "rating",
    "reviews",
    "listing_url",
    "note",
)

MAX_RESULTS = 500

# Asked when no source is named: Google Maps, by whichever road is open.
# The official API is the one to prefer and the one to point a client at,
# so a key decides it — without one it would only fail, and falling back to
# the scraper beats refusing to search at all.
DEFAULT_SOURCES = ("google_maps",)
FALLBACK_SOURCES = ("google_maps_scrape",)


def default_sources() -> tuple[str, ...]:
    """Which source to search when the caller named none.

    Resolved per call rather than at import, because it depends on the
    environment and `.env` is not read until a command starts.
    """
    from src.sources.places import api_key

    return DEFAULT_SOURCES if api_key() else FALLBACK_SOURCES


class DirectoryError(RuntimeError):
    """A search that could not be run, or a source that returned nothing usable.

    `reasons` keeps one line per source when several failed, so the caller can
    show them as a list instead of a paragraph of semicolons.
    """

    def __init__(self, message: str, reasons: list[str] | None = None) -> None:
        super().__init__(message)
        self.reasons = reasons or [message]


@dataclass(frozen=True)
class Listing:
    """One business, as a directory describes it."""

    source: str
    company: str
    website: str = ""
    # Most directories never publish one. The MCA register does.
    email: str = ""
    phone: str = ""
    category: str = ""
    address: str = ""
    city: str = ""
    rating: float | None = None
    reviews: int | None = None
    listing_url: str = ""
    note: str = ""

    @property
    def has_website(self) -> bool:
        return bool(self.website.strip())

    def evidence(self) -> str:
        """The listing as plain text, for a prompt to read instead of a homepage.

        Written as facts with their provenance, so a model summarising it
        cannot mistake a directory entry for the company's own words.
        """
        lines = [f"Business name: {self.company}"]
        if self.category:
            lines.append(f"Category: {self.category}")
        if self.address:
            lines.append(f"Address: {self.address}")
        if self.rating is not None:
            count = f" from {self.reviews} reviews" if self.reviews else ""
            lines.append(f"Customer rating: {self.rating}/5{count}")
        elif self.reviews:
            lines.append(f"Reviews: {self.reviews}")
        if self.phone:
            lines.append(f"Phone: {self.phone}")
        if self.email:
            lines.append(f"Email: {self.email}")
        lines.append(
            f"Website: {self.website}" if self.has_website else "Website: none listed"
        )
        if self.note:
            lines.append(f"Note: {self.note}")
        return "\n".join(lines)

    def row(self) -> dict[str, object]:
        return {name: getattr(self, name) for name in COLUMNS}


@dataclass(frozen=True)
class DirectorySpec:
    """One directory search, as the CLI and the dashboard both describe it."""

    query: str
    location: str = ""
    sources: tuple[str, ...] = ()
    limit: int = 60
    country: str = "in"
    # Keep only businesses that have no website — the web-development pitch.
    without_website: bool = False
    # Only used by file-backed sources (mca): the register file to read.
    # Blank means "find one in `folder`".
    path: str = ""
    # Where a file-backed source looks when `path` is blank. The dashboard and
    # the CLI resolve this against the project root; the default suits a CLI
    # run from there.
    folder: str = "input"
    # Ignore entries older than this. The MCA master file lists every company
    # ever registered, and a firm incorporated in 2011 is not a new-business
    # lead. None keeps everything.
    since_days: int | None = 180
    proxies: tuple[str, ...] = ()

    def describe(self) -> str:
        parts = [f'"{self.query}"' if self.query else "any business"]
        if self.location:
            parts.append(f"in {self.location}")
        parts.append(f"on {', '.join(self.sources) or 'no source'}")
        if self.without_website:
            parts.append("without a website only")
        if self.since_days:
            parts.append(f"registered in the last {self.since_days} days")
        if self.proxies:
            parts.append(f"via {len(self.proxies)} prox{'y' if len(self.proxies) == 1 else 'ies'}")
        return " ".join(parts)


@dataclass
class DirectoryResult:
    """What a search produced, and what each source made of it."""

    path: Path
    spec: DirectorySpec
    listings: list[Listing] = field(default_factory=list)
    per_source: dict[str, int] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def found(self) -> int:
        return len(self.listings)

    @property
    def no_website(self) -> int:
        return sum(not item.has_website for item in self.listings)

    def summary(self) -> str:
        where = ", ".join(f"{name} {n}" for name, n in sorted(self.per_source.items()))
        return (
            f"{self.found} businesses, {self.no_website} with no website"
            + (f" ({where})" if where else "")
        )

    def problems(self) -> list[str]:
        return [f"{name}: {why}" for name, why in sorted(self.errors.items())] + self.notes


# --------------------------------------------------------------------------
# Source registry
# --------------------------------------------------------------------------

# A source is a callable taking the search and returning what it found. It
# raises DirectoryError when it cannot run at all (no API key, blocked); a
# source that simply found nothing returns an empty list.
Source = Callable[[DirectorySpec], list[Listing]]

_SOURCES: dict[str, Source] = {}
_ABOUT: dict[str, str] = {}
# Sources that cannot run without a search term. The MCA register is the
# exception: "every new company in Punjab" is a complete search, and the
# query is only an optional filter on business activity.
_NEEDS_QUERY: set[str] = set()


def register(name: str, about: str, needs_query: bool = True) -> Callable[[Source], Source]:
    def keep(fetch: Source) -> Source:
        _SOURCES[name] = fetch
        _ABOUT[name] = about
        if needs_query:
            _NEEDS_QUERY.add(name)
        return fetch

    return keep


def needs_query(names: Iterable[str]) -> list[str]:
    """Which of these sources cannot run without a search term."""
    return [name for name in names if name in _NEEDS_QUERY]


def available() -> list[tuple[str, str]]:
    """Every registered source and its one-line description."""
    return [(name, _ABOUT[name]) for name in sorted(_SOURCES)]


def source_names() -> tuple[str, ...]:
    return tuple(sorted(_SOURCES))


def parse_sources(text: str) -> tuple[str, ...]:
    names = tuple(dict.fromkeys(p.strip().lower() for p in text.split(",") if p.strip()))
    if not names:
        return default_sources()
    if unknown := [n for n in names if n not in _SOURCES]:
        raise ValueError(
            f"unknown source(s): {', '.join(unknown)}. "
            f"Known: {', '.join(source_names())}"
        )
    return names


# --------------------------------------------------------------------------
# Running a search
# --------------------------------------------------------------------------


def _key(listing: Listing) -> str:
    """What makes two listings the same business.

    The same shop is on Maps and on JustDial under slightly different names,
    so the phone number decides when there is one, and the name plus city
    otherwise.
    """
    digits = re.sub(r"\D", "", listing.phone)[-10:]
    if digits:
        return f"tel:{digits}"
    name = re.sub(r"[^a-z0-9]+", "", listing.company.lower())
    return f"name:{name}|{listing.city.lower()}"


def dedupe(listings: Iterable[Listing]) -> list[Listing]:
    """One row per business, keeping the first and richest mention of each."""
    best: dict[str, Listing] = {}
    for item in listings:
        key = _key(item)
        kept = best.get(key)
        # A later source may know the website when the first one did not.
        if kept is None:
            best[key] = item
        elif not kept.has_website and item.has_website:
            best[key] = item
    return list(best.values())


def filename_for(spec: DirectorySpec, now: datetime | None = None) -> str:
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M")

    def slug(text: str, limit: int = 24) -> str:
        return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit].strip("-")

    parts = [p for p in ("biz", slug(spec.query), slug(spec.location, 16)) if p]
    return f"{'-'.join(parts)}-{stamp}.csv"


def find(spec: DirectorySpec, destination: Path) -> DirectoryResult:
    """Search every chosen source, merge the results, and write them to a CSV.

    A source that fails is recorded and the others still run. Only an
    all-sources failure raises: an empty file written after a block reads
    like "no such businesses", which is a different and much worse answer.
    """
    names = spec.sources or default_sources()
    if unknown := [n for n in names if n not in _SOURCES]:
        raise DirectoryError(
            f"unknown source(s): {', '.join(unknown)}. Known: {', '.join(source_names())}"
        )

    logger.info("Searching directories: {}", spec.describe())
    found: list[Listing] = []
    errors: dict[str, str] = {}
    per_source: dict[str, int] = {}

    for name in names:
        try:
            got = _SOURCES[name](spec)
        except DirectoryError as exc:
            errors[name] = str(exc)
            logger.warning("{} failed: {}", name, exc)
            continue
        except Exception as exc:  # a broken source must not sink the others
            errors[name] = f"{type(exc).__name__}: {exc}"
            logger.exception("{} failed", name)
            continue
        per_source[name] = len(got)
        found.extend(got)
        logger.info("{} returned {} listings", name, len(got))

    if not found and errors:
        reasons = [f"{name}: {why}" for name, why in sorted(errors.items())]
        # With one source its reason *is* the message; with several, summarise
        # and let the caller list them, rather than run them into a paragraph.
        message = (
            reasons[0] if len(reasons) == 1 else f"no source answered ({len(errors)} tried)"
        )
        raise DirectoryError(message, reasons=reasons)

    merged = dedupe(found)
    notes = []
    if (collapsed := len(found) - len(merged)) > 0:
        notes.append(f"{collapsed} duplicate listing(s) merged across sources")

    if spec.without_website:
        kept = [item for item in merged if not item.has_website]
        if dropped := len(merged) - len(kept):
            notes.append(f"{dropped} business(es) dropped for already having a website")
        merged = kept

    merged = merged[: min(spec.limit, MAX_RESULTS)]

    destination.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([item.row() for item in merged], columns=list(COLUMNS)).to_csv(
        destination, index=False
    )

    result = DirectoryResult(
        path=destination,
        spec=spec,
        listings=merged,
        per_source=per_source,
        errors=errors,
        notes=notes,
    )
    logger.info("Directory search wrote {} — {}", destination.name, result.summary())
    return result


# Imported for their @register side effect, after everything they import from
# this module is defined.
from src.sources import indiamart, justdial, mapscrape, mca, places  # noqa: E402,F401
