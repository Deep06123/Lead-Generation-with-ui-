"""Google Maps, scraped — gosom/google-maps-scraper run as a subprocess.

The unofficial twin of `src.sources.places`. Same businesses, different
bargain: no API key and no bill, but it drives a headless browser against
maps.google.com, which Google's terms do not permit and which breaks
whenever the page changes. `places` is the one to point a client at; this
one is for volume, and for the column `places` will never sell you —
**email**, which the scraper collects by visiting the business's own site.

Nothing here scrapes anything itself, and nothing here needs a service
running somewhere else. `src.scraperbin` keeps the scraper binary in
`vendor/`; a search writes the query to a file, runs the binary once, and
reads the CSV it leaves behind:

    google_maps_scraper -input queries.txt -results out.csv -depth 3 -email

So this module is a subprocess call with a CSV parser attached, and the
failures it can have are "the binary is not installed yet", "it exited
badly" and "it ran too long" — all three say which.

A search takes tens of seconds, not the fraction of a second `places`
takes, because somewhere a browser is scrolling a map. `estimate_seconds()`
exists so a caller can say that out loud before starting.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import subprocess
import tempfile
from pathlib import Path

from loguru import logger

from src.directory import DirectoryError, DirectorySpec, Listing, register
from src.scraperbin import BIN_ENV, ScraperBinaryError, installed
from src.scraperbin import path as binary_path
from src.sources.places import city_from_address

SOURCE = "google_maps_scrape"

# One "depth" is one scroll of the results panel. Measured at 20 businesses
# a scroll on 1 Dec 2026. Asking for more than the map holds is harmless —
# the scrape finishes early — but it is time spent, so it tracks the limit.
RESULTS_PER_DEPTH = 20
MAX_DEPTH = 20

# Each worker is a browser tab, and the scraper's own default is one. Four
# is a good deal faster without needing the ~1 GB a browser context wants.
DEFAULT_WORKERS = 4

DEFAULT_MAX_MINUTES = 10.0

# Fitted to live searches on 1 Dec 2026: 20 businesses with no email in
# 57s, 20 with email in 84s. Most of it is fixed — a browser has to start
# before anything is scrolled — and email is the expensive part, because
# each one is a second site fetched and read. Used only to say how long the
# wait will be, so being roughly right beats being precisely wrong.
STARTUP_SECONDS = 50.0
SECONDS_PER_BUSINESS = 0.5
EMAIL_SECONDS_PER_BUSINESS = 2.5

# stderr is a JSON log line per job and runs to megabytes. Only the tail is
# ever shown, and only when the scrape failed.
STDERR_TAIL = 800


def depth_for(limit: int) -> int:
    override = _int(os.getenv("MAPS_SCRAPER_DEPTH", "")) or 0
    if override > 0:
        return min(override, MAX_DEPTH)
    return max(1, min(math.ceil(limit / RESULTS_PER_DEPTH), MAX_DEPTH))


def max_minutes() -> float:
    value = _float(os.getenv("MAPS_SCRAPER_MAX_MINUTES", "")) or 0.0
    return value if value > 0 else DEFAULT_MAX_MINUTES


def workers() -> int:
    return max(1, _int(os.getenv("MAPS_SCRAPER_WORKERS", "")) or DEFAULT_WORKERS)


def estimate_seconds(spec: DirectorySpec) -> int:
    """Roughly how long this search will take, in seconds.

    An upper bound more than an estimate: a search that runs out of
    businesses stops early, and most of them do.

    Costed on what the scrape will fetch, not on `limit`. A scroll is all
    or nothing, so asking for 10 businesses still scrapes 20 and still
    fetches 20 websites looking for an email — we just throw half away.
    """
    each = SECONDS_PER_BUSINESS + (EMAIL_SECONDS_PER_BUSINESS if wants_email(spec) else 0.0)
    return int(STARTUP_SECONDS + depth_for(spec.limit) * RESULTS_PER_DEPTH * each)


def wants_email(spec: DirectorySpec) -> bool:
    """Whether to ask the scraper to collect email addresses.

    It finds them by opening the business's own website and following its
    contact links, so it can only ever find one for a business that *has* a
    site — exactly the ones `--without-website` is about to throw away.
    Off by default in that mode, on otherwise, and `MAPS_SCRAPER_EMAIL`
    overrides either way.
    """
    setting = os.getenv("MAPS_SCRAPER_EMAIL", "").strip().lower()
    if setting in {"1", "true", "yes", "on"}:
        return True
    if setting in {"0", "false", "no", "off"}:
        return False
    return not spec.without_website


def query_for(spec: DirectorySpec) -> str:
    """The one line written to the scraper's input file."""
    return " in ".join(part for part in (spec.query, spec.location) if part.strip())


def command(spec: DirectorySpec, binary: Path, queries: Path, results: Path) -> list[str]:
    """The scraper invocation for this search. Separated out to be testable."""
    argv = [
        str(binary),
        "-input", str(queries),
        "-results", str(results),
        "-depth", str(depth_for(spec.limit)),
        "-c", str(workers()),
        "-lang", (os.getenv("MAPS_SCRAPER_LANG", "").strip() or "en")[:2].lower(),
    ]
    if wants_email(spec):
        argv.append("-email")
    if spec.proxies:
        argv += ["-proxies", ",".join(spec.proxies)]
    return argv


# --------------------------------------------------------------------------
# Reading what came back
# --------------------------------------------------------------------------


def _float(value: object) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _int(value: object) -> int | None:
    number = _float(value)
    return int(number) if number is not None else None


def _first_email(cell: str) -> str:
    """The scraper joins every address it found with ", ". One will do."""
    for part in cell.split(","):
        if "@" in (candidate := part.strip()):
            return candidate
    return ""


def _city(row: dict[str, str]) -> str:
    """`complete_address` is a JSON object with the town already split out.

    Preferred over parsing `address`, which unlike the Places API's
    formattedAddress has no country on the end, so the positional guess
    `places` makes would return the sector rather than the town.

    It is the town Google files the business under, which is not always the
    one you searched for: Mohali comes back as "Sahibzada Ajit Singh Nagar".
    That only matters for a business with no phone number, where `dedupe`
    has to fall back to name-and-city to match it against `google_maps`.
    """
    try:
        parsed = json.loads(row.get("complete_address") or "{}")
    except ValueError:
        parsed = {}
    if isinstance(parsed, dict) and (city := str(parsed.get("city", "") or "").strip()):
        return city
    return city_from_address(row.get("address", ""))


def _is_closed(row: dict[str, str]) -> bool:
    """Maps says this in prose ("Permanently closed") or as an enum ("CLOSED").

    Best-effort only: the column is empty for every open business and the
    scraper reads it out of a position in Google's payload that has moved
    before. An empty `status` is read as open, which is the safe way round
    — a closed business that slips through is a wasted call, a whole result
    set dropped is a wasted search.
    """
    return "closed" in (row.get("status") or "").strip().lower()


def listing_from(row: dict[str, str]) -> Listing | None:
    name = (row.get("title") or "").strip()
    if not name or _is_closed(row):
        return None
    return Listing(
        source=SOURCE,
        company=name,
        website=(row.get("website") or "").strip(),
        email=_first_email(row.get("emails") or ""),
        phone=(row.get("phone") or "").strip(),
        category=(row.get("category") or "").strip(),
        address=(row.get("address") or "").strip(),
        city=_city(row),
        rating=_float(row.get("review_rating")),
        reviews=_int(row.get("review_count")),
        listing_url=(row.get("link") or "").strip(),
        note="scraped from Google Maps, not the Places API",
    )


def parse_csv(text: str) -> list[Listing]:
    """The scraper's 37-column CSV, down to the dozen fields a Listing holds."""
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or "title" not in reader.fieldnames:
        raise DirectoryError(
            "the scraper wrote a file with no `title` column — its CSV format "
            "has changed, or that run produced something other than results."
        )
    return [item for row in reader if (item := listing_from(row))]


# --------------------------------------------------------------------------
# Running it
# --------------------------------------------------------------------------


def _not_installed() -> DirectoryError:
    where = os.getenv(BIN_ENV, "").strip()
    if where:
        return DirectoryError(
            f"{BIN_ENV} points at {where}, and there is no runnable binary "
            "there. Fix the path, or unset it to let this project fetch one."
        )
    return DirectoryError(
        "the Google Maps scraper is not installed yet. Fetch it with "
        "`lead-pipeline scraper install` (a 74 MB download into vendor/), or "
        "use the button on the dashboard. It needs no key and no account."
    )


def _explain_exit(code: int, stderr: str) -> str:
    tail = stderr.strip()[-STDERR_TAIL:]
    hints = {
        127: " — the binary will not load on this machine; reinstall it",
        126: " — the binary is not executable; reinstall it",
    }
    return f"the scraper exited with code {code}{hints.get(code, '')}.\n{tail}".strip()


@register(
    SOURCE,
    "Google Maps, scraped by a bundled binary. Free and finds emails, but "
    "against Google's terms and breaks when the page changes.",
)
def search(spec: DirectorySpec) -> list[Listing]:
    if not spec.query.strip():
        raise DirectoryError("Enter what to search for, e.g. 'dentists'.")
    if not installed():
        raise _not_installed()
    try:
        binary = binary_path()
    except ScraperBinaryError as exc:
        raise DirectoryError(str(exc)) from None

    with tempfile.TemporaryDirectory(prefix="mapscrape-") as workspace:
        queries = Path(workspace) / "queries.txt"
        results = Path(workspace) / "results.csv"
        queries.write_text(query_for(spec) + "\n", encoding="utf-8")

        argv = command(spec, binary, queries, results)
        logger.info("{}: running {}", SOURCE, " ".join(argv[1:]))
        try:
            finished = subprocess.run(  # noqa: S603 - argv is ours, no shell
                argv,
                capture_output=True,
                text=True,
                timeout=max_minutes() * 60,
                cwd=workspace,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise DirectoryError(
                f"the scrape was still running after {max_minutes():.0f} minutes "
                "and was stopped. Lower the number of businesses, or raise "
                "MAPS_SCRAPER_MAX_MINUTES."
            ) from None
        except OSError as exc:
            raise DirectoryError(f"could not run the scraper at {binary}: {exc}") from None

        if finished.returncode != 0:
            raise DirectoryError(_explain_exit(finished.returncode, finished.stderr))

        # No matches at all and the scraper writes nothing, not an empty file.
        body = results.read_text(encoding="utf-8") if results.is_file() else ""

    found = parse_csv(body) if body.strip() else []
    logger.info("{}: {} listings for {!r}", SOURCE, len(found), query_for(spec))
    return found[: spec.limit]
