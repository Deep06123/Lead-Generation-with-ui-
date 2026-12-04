"""Job-board scraping, as a source of leads.

A company advertising a role it cannot fill is a lead: the work exists, it is
funded, and nobody is doing it yet. JobSpy fetches those postings; this module
turns a search into a CSV that the rest of the pipeline already knows how to
read — `src.loader` detects a `{company, title, job_url}` table as a job-board
export and folds several postings by one company into a single lead.

Nothing here scores or contacts anybody. It fetches, writes a file, and
reports what each board did.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from src.loader import _is_profile_url

if TYPE_CHECKING:  # pragma: no cover - import cost is why it is deferred
    import pandas as pd

# Boards worth asking by default. Google is excluded for the same reason JobSpy
# excludes it: its results are a search page, not a board, and the company
# fields come back thin.
DEFAULT_BOARDS = ("indeed", "linkedin")

ALL_BOARDS = (
    "indeed",
    "linkedin",
    "zip_recruiter",
    "glassdoor",
    "google",
    "bayt",
    "naukri",
    "bdjobs",
    "hellowork",
    "seek",
)

# Columns src.loader reads, plus the ones worth keeping for a human reading the
# raw scrape. Writing the full 35-column JobPost row would bury them.
KEPT_COLUMNS = (
    "id",
    "site",
    "company",
    "title",
    "job_url",
    "company_url",
    "company_url_direct",
    "emails",
    "location",
    "date_posted",
    "job_type",
    "is_remote",
    "company_industry",
    "company_num_employees",
    "description",
)

MAX_RESULTS_PER_BOARD = 200

# Boards that link only their own profile pages *and* publish no address in
# the ad text either. Measured 30 Nov 2026 over 8 postings each, with and
# without --descriptions: these three yield zero leads both ways, so pointing
# someone at --descriptions would cost a request per posting for nothing.
#
# bdjobs is deliberately NOT here: it looks identical without descriptions
# (0 leads) and yields 3 of 8 with them.
NO_CONTACT_BOARDS = frozenset({"naukri", "bayt", "hellowork"})

# Boards measured to yield scoreable leads, best first. indeed is the only one
# that returns descriptions with the search; the rest need --descriptions.
RECOMMENDED_BOARDS = ("indeed", "glassdoor", "seek", "bdjobs", "linkedin")


class ScrapeError(RuntimeError):
    """Every board failed, or the search itself was rejected."""


@dataclass(frozen=True)
class ScrapeSpec:
    """One job-board search, as the CLI and the dashboard both describe it."""

    search_term: str
    location: str = ""
    boards: tuple[str, ...] = DEFAULT_BOARDS
    results_wanted: int = 25
    hours_old: int | None = None
    country: str = "usa"
    is_remote: bool = False
    job_type: str = ""
    distance: int = 50
    fetch_description: bool = False
    proxies: tuple[str, ...] = ()

    def falling_back_to(self, proxies: Sequence[str]) -> ScrapeSpec:
        """This search, using `proxies` only if none were given explicitly.

        A proxy typed on the form or passed with --proxy beats the configured
        default: the point of naming one is to use that one.
        """
        if self.proxies or not proxies:
            return self
        return replace(self, proxies=tuple(proxies))

    def describe(self) -> str:
        parts = [f'"{self.search_term}"' if self.search_term else "any role"]
        if self.location:
            parts.append(f"in {self.location}")
        parts.append(f"on {', '.join(self.boards)}")
        if self.hours_old:
            parts.append(f"posted in the last {self.hours_old}h")
        if self.is_remote:
            parts.append("remote only")
        if self.proxies:
            # Count only. This string is logged and written to run.json, and a
            # proxy URL usually carries a username and password.
            parts.append(f"via {len(self.proxies)} prox{'y' if len(self.proxies) == 1 else 'ies'}")
        return " ".join(parts)


@dataclass
class ScrapeResult:
    """What a search produced, and what went wrong on the way."""

    path: Path
    spec: ScrapeSpec
    postings: int = 0
    companies: int = 0
    per_board: dict[str, int] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    warnings: dict[str, list[str]] = field(default_factory=dict)
    # Boards whose postings carry no company website — see _unusable_boards().
    unusable: list[str] = field(default_factory=list)

    @property
    def partial(self) -> bool:
        """Some boards answered and some did not."""
        return bool(self.errors) and self.postings > 0

    def summary(self) -> str:
        boards = ", ".join(f"{site} {n}" for site, n in sorted(self.per_board.items()))
        return (
            f"{self.postings} postings from {self.companies} companies"
            + (f" ({boards})" if boards else "")
        )

    def problems(self) -> list[str]:
        """One readable line per board that failed, changed, or gave nothing usable."""
        lines = [f"{site}: {reason}" for site, reason in sorted(self.errors.items())]
        lines += [
            f"{site}: {note}"
            for site, notes in sorted(self.warnings.items())
            for note in notes
        ]
        return lines + self.unusable


def _slug(text: str, limit: int = 28) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return cleaned[:limit].strip("-")


def filename_for(spec: ScrapeSpec, now: datetime | None = None) -> str:
    """A name that says what the file holds and when it was fetched."""
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M")
    parts = [p for p in ("jobs", _slug(spec.search_term), _slug(spec.location, 16)) if p]
    return f"{'-'.join(parts)}-{stamp}.csv"


def _trim(frame: pd.DataFrame) -> pd.DataFrame:
    """Keep the useful columns, in a stable order, dropping ones no board filled."""
    present = [c for c in KEPT_COLUMNS if c in frame.columns]
    trimmed = frame[present]
    return trimmed.loc[:, [c for c in present if trimmed[c].astype(str).str.strip().any()]]


def supported_countries() -> list[str]:
    """The countries JobSpy accepts, plus the aliases it understands."""
    from jobspy.model import Country, country_aliases

    return sorted({c.value for c in Country} | set(country_aliases))


def _check_country(country: str) -> None:
    """Refuse an unknown country before it takes the whole scrape down with it.

    `country` only reaches Indeed, Glassdoor and SEEK, but JobSpy validates it
    up front, so an unsupported value fails every board in the run — including
    ones that never needed it. Bangladesh is the trap: bdjobs is a Bangladeshi
    board, and "bangladesh" is not a country JobSpy knows.
    """
    from jobspy.model import Country

    name = (country or "usa").strip().lower()
    try:
        Country(name)
    except ValueError:
        close = [c for c in supported_countries() if name[:4] and c.startswith(name[:4])]
        hint = f" Did you mean {', '.join(close)}?" if close else ""
        raise ScrapeError(
            f"country {country!r} is not one JobSpy supports.{hint} It only affects "
            "indeed, glassdoor and seek — leave it at the default for other boards. "
            "Run `lead-pipeline countries` for the full list."
        ) from None


def cell(value: object) -> str:
    """A DataFrame cell as text, with pandas' empties treated as empty.

    A missing cell arrives as float("nan"), which is *truthy*: `str(nan or "")`
    is the string "nan", and that read as a real URL. One such row was enough
    to convince _unusable_boards that a board had websites when it had none.
    """
    if value is None:
        return ""
    if isinstance(value, float) and value != value:  # NaN is the only x != x
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"nan", "none", "<na>", "nat"} else text


def _usable_website(row: Mapping[str, object]) -> bool:
    """Whether src.loader would get a company website out of this posting.

    Deliberately the same two rules as loader._load_jobs: the direct URL if the
    board gave one, otherwise the listed URL unless it is the board's own
    profile page.
    """
    direct = cell(row.get("company_url_direct"))
    listed = cell(row.get("company_url"))
    return bool(direct) or bool(listed and not _is_profile_url(listed))


def _unusable_boards(frame: pd.DataFrame) -> list[str]:
    """Boards that returned postings but no company websites at all.

    Some boards (Naukri, Bayt) only ever link their own profile pages, which
    are not company sites. Those rows cannot be scored — scoring reads a
    homepage — so every one is dropped at validation. Saying so here beats
    letting someone wait for a run that was never going to produce a lead.
    """
    if frame.empty or "site" not in frame.columns:
        return []
    notes = []
    for site, rows in frame.groupby("site"):
        if any(_usable_website(row) for row in rows.to_dict("records")):
            continue
        advice = (
            "This board publishes no address either, so there is nothing to work "
            "with — use indeed or glassdoor."
            if str(site) in NO_CONTACT_BOARDS
            else "Try --descriptions to look for an address in the ad text, or use "
            "indeed or glassdoor."
        )
        notes.append(
            f"{site}: {len(rows)} postings, none with a company website — "
            f"none of them can be scored. {advice}"
        )
    return notes


def scrape(spec: ScrapeSpec, destination: Path) -> ScrapeResult:
    """Run one search and write the postings to `destination`.

    Raises ScrapeError when every board asked for failed — a file of nothing
    caused by a block is worse than no file, because it reads like "no demand".
    A partial failure is not an error: the boards that answered are written,
    and the ones that did not are reported in `result.errors`.
    """
    from jobspy import scrape_jobs  # heavy (pandas, curl_cffi); keep it off CLI startup

    boards = list(spec.boards) or list(DEFAULT_BOARDS)
    if unknown := [b for b in boards if b not in ALL_BOARDS]:
        raise ScrapeError(
            f"unknown board(s): {', '.join(unknown)}. Known: {', '.join(ALL_BOARDS)}"
        )

    _check_country(spec.country)

    logger.info("Scraping {}", spec.describe())
    try:
        frame = scrape_jobs(
            site_name=boards,
            search_term=spec.search_term or None,
            location=spec.location or None,
            distance=spec.distance,
            is_remote=spec.is_remote,
            job_type=spec.job_type or None,
            results_wanted=min(spec.results_wanted, MAX_RESULTS_PER_BOARD),
            hours_old=spec.hours_old,
            country_indeed=spec.country or "usa",
            fetch_description=spec.fetch_description,
            description_format="plain",
            proxies=list(spec.proxies) or None,
            verbose=0,
        )
    except ValueError as exc:
        # scrape_jobs folds every bad argument into one ValueError.
        raise ScrapeError(str(exc)) from None

    errors: dict[str, str] = dict(frame.attrs.get("errors", {}))
    warnings: dict[str, list[str]] = dict(frame.attrs.get("warnings", {}))

    if frame.empty and errors:
        # Every board we asked either failed or returned nothing after failing.
        raise ScrapeError(
            "no board answered — " + "; ".join(f"{s}: {e}" for s, e in sorted(errors.items()))
        )

    trimmed = _trim(frame)
    destination.parent.mkdir(parents=True, exist_ok=True)
    trimmed.to_csv(destination, index=False)

    companies = (
        frame["company"].astype(str).str.strip().str.casefold().replace("", None).nunique()
        if not frame.empty
        else 0
    )
    result = ScrapeResult(
        path=destination,
        spec=spec,
        postings=len(frame),
        companies=int(companies),
        per_board={str(k): int(v) for k, v in frame["site"].value_counts().items()}
        if not frame.empty
        else {},
        errors=errors,
        warnings=warnings,
        unusable=_unusable_boards(frame),
    )
    logger.info("Scrape wrote {} — {}", destination.name, result.summary())
    for line in result.problems():
        logger.warning("Scrape problem — {}", line)
    return result


def parse_proxies(text: str) -> tuple[str, ...]:
    """Split proxies given one per line, or comma-separated, or both.

    Order is kept and repeats dropped: JobSpy rotates through the list one
    request at a time, so a duplicate would just be used twice as often.
    """
    parts = (piece for line in text.splitlines() for piece in line.split(","))
    return tuple(dict.fromkeys(p for raw in parts if (p := raw.strip()) and not p.startswith("#")))


def redact(proxy: str) -> str:
    """A proxy with its credentials removed, safe to log or write to run.json."""
    scheme, _, rest = proxy.rpartition("://")
    host = rest.rpartition("@")[2]
    return f"{scheme}://{host}" if scheme else host


def parse_boards(text: str) -> tuple[str, ...]:
    """Split a comma list of board names, validating each."""
    names = tuple(dict.fromkeys(part.strip().lower() for part in text.split(",") if part.strip()))
    if not names:
        return DEFAULT_BOARDS
    if unknown := [n for n in names if n not in ALL_BOARDS]:
        raise ValueError(
            f"unknown board(s): {', '.join(unknown)}. Known: {', '.join(ALL_BOARDS)}"
        )
    return names


def spec_from_form(values: dict[str, Any]) -> ScrapeSpec:
    """Build a spec from dashboard form fields, clamping anything out of range."""

    def text(key: str) -> str:
        return str(values.get(key, "") or "").strip()

    def number(key: str, low: int, high: int, default: int) -> int:
        try:
            return max(low, min(int(values[key]), high))
        except (KeyError, TypeError, ValueError):
            return default

    search_term = text("search_term")
    if not search_term:
        raise ScrapeError("Enter what role to search for, e.g. 'react developer'.")

    hours = number("hours_old", 0, 24 * 365, 0)
    return ScrapeSpec(
        search_term=search_term,
        location=text("location"),
        boards=parse_boards(text("boards")),
        results_wanted=number("results_wanted", 1, MAX_RESULTS_PER_BOARD, 25),
        hours_old=hours or None,
        country=text("country") or "usa",
        is_remote=str(values.get("is_remote", "")).lower() in {"1", "true", "on", "yes"},
        job_type=text("job_type"),
        distance=number("distance", 0, 500, 50),
        fetch_description=str(values.get("fetch_description", "")).lower()
        in {"1", "true", "on", "yes"},
        proxies=parse_proxies(str(values.get("proxies", "") or "")),
    )
