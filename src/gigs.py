"""Find long-term freelance contracts across job boards, for one profile.

`src.jobs` asks "who is hiring?" so we can sell to them. This module asks the
opposite question — "who would hire *me*, for months rather than days?" — and
answers it against a profile file (`config/freelance-profile.yaml`) rather
than an ICP.

The expensive thing is not the search, it is LinkedIn's detail page: one
request per posting, rate-limited, and the first thing to get you blocked.
Everything here is arranged so that almost none of them happen:

  1. Search     — one request per (board, term, location). LinkedIn is asked
                  with descriptions off; every other board carries the
                  description inside the search response, so those postings
                  arrive complete and cost nothing extra.
  2. Dedupe     — overlapping terms return the same postings, and so do
                  overlapping boards. Collapsing on title-plus-company rather
                  than board id is what stops "three boards" turning into
                  three copies of one contract.
  3. Prefilter  — the title alone kills recruiters, interns and frontend work.
                  A posting that cannot match the profile never costs a fetch.
                  Matched as whole words: "intern" must not eat "Internal".
  4. Budget     — only LinkedIn postings that still lack a description are
                  ranked on title-only evidence, and only the best
                  `max_details` of those get fetched.
  5. Cache      — a description, once fetched, is kept on disk by job id, so
                  tomorrow's run re-reads today's postings for free.
  6. Score      — pure text rules over the description. No LLM, no API cost.

Adding a board therefore adds its searches and, unless it is LinkedIn,
nothing else.

One LinkedIn quirk shapes the scoring: JobSpy's LinkedIn scraper *ignores*
`is_remote` and `job_type` (it warns and carries on). Asking the board for
"contract, remote" does nothing, so contract-ness and remote-ness are decided
here, from the posting's own words — and are decided the same way for every
board, so the boards stay comparable.
"""

from __future__ import annotations

import json
import random
import re
import time
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from threading import Lock, local
from typing import TYPE_CHECKING, Any, Protocol

import yaml
from loguru import logger

if TYPE_CHECKING:  # pragma: no cover - import cost is why these are deferred
    import pandas as pd

DEFAULT_PROFILE = Path("config/freelance-profile.yaml")
DEFAULT_CACHE = Path(".cache/linkedin-descriptions.json")

# Boards worth asking. LinkedIn has the best contract postings and the worst
# manners; the rest hand back the description inside the search response,
# which makes them free in the only currency that matters here — detail
# requests. Naukri is India-only and Bayt is Gulf-only, so each earns its
# place through one market rather than all of them.
#
# Two of JobSpy's boards are listed but kept out of the default: Google
# returns "no job data returned" for every query including a bare
# "software engineer", and zip_recruiter answers 307. Both are broken
# upstream rather than misconfigured here — re-check before adding them,
# because a dead board costs a request per search and returns nothing.
LINKEDIN = "linkedin"
DEFAULT_BOARDS = (LINKEDIN, "indeed", "glassdoor", "naukri")
ALL_BOARDS = (
    LINKEDIN,
    "indeed",
    "glassdoor",
    "naukri",
    "bayt",
    "google",
    "zip_recruiter",
)
# Indeed's country parameter, picked from the location when the caller does not
# say. Glassdoor and Naukri read the same setting.
COUNTRY_BY_LOCATION = {
    "india": "india",
    "united kingdom": "uk",
    "uk": "uk",
    "canada": "canada",
    "australia": "australia",
    "germany": "germany",
    "netherlands": "netherlands",
    "singapore": "singapore",
    "united arab emirates": "united arab emirates",
}

# LinkedIn hands out ~10 postings per search request, so anything that is not
# a multiple of 10 just rounds up. 50 is five requests per term.
DEFAULT_RESULTS_PER_TERM = 50
# Detail fetches are the rate-limited ones. This is a budget, not a target.
# Only LinkedIn postings ever spend it — the other boards arrive described.
DEFAULT_MAX_DETAILS = 150
DEFAULT_DETAIL_WORKERS = 4
# How long a fetched description stays usable. A posting's text does not
# change; this exists so a closed posting eventually falls out of the cache.
CACHE_DAYS = 14

LINKEDIN_VIEW = "https://www.linkedin.com/jobs/view/{id}"

# Score budget, by evidence type. They sum to 100 before penalties.
SKILL_POINTS = 45
DURATION_POINTS = 30
CONTRACT_POINTS = 15
REMOTE_POINTS = 10
# Matched skill weight at which the skill score saturates. Roughly "four or
# five of the profile's strong skills" — past that, more keywords in an advert
# say more about the advert than about the fit.
SKILL_SATURATION = 40.0

# Words that make a posting a contract rather than a job. Employment type from
# the detail page is better evidence, but plenty of postings only say it in
# the body.
CONTRACT_WORDS = (
    "freelance",
    "freelancer",
    "contract",
    "contractor",
    "contracting",
    "consultant",
    "consulting",
    "fractional",
    "b2b",
    "c2c",
    "corp to corp",
    "statement of work",
    "independent contractor",
    "1099",
    "retainer",
)

REMOTE_WORDS = ("remote", "work from home", "wfh", "distributed team", "anywhere")

# "6 months", "6+ months", "6-12 months", "two years". Captures the largest
# number mentioned so "6-12 months" reads as a twelve-month engagement.
DURATION_RE = re.compile(
    r"(\d{1,2})\s*(?:\+|plus)?\s*(?:[-–—]\s*(\d{1,2})\s*)?(month|months|mos?|year|years|yr|yrs)\b",
    re.IGNORECASE,
)
WORD_NUMBERS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "twelve": 12,
    "eighteen": 18,
}
WORD_DURATION_RE = re.compile(
    rf"\b({'|'.join(WORD_NUMBERS)})\s+(month|months|year|years)\b", re.IGNORECASE
)

# Every posting says "5+ years of experience", and read naively that is a
# sixty-month engagement — which is exactly how a senior requirement became
# the best "long-term" evidence in the file. A duration only counts when the
# words around it are not talking about the candidate's background.
NOT_A_TERM = re.compile(
    r"experience|exp\b|background|track record|working with|worked with|"
    r"industry|professional|hands-on|expertise|proven|minimum of|at least|"
    r"founded|established|since|ago|history|veteran",
    re.IGNORECASE,
)
# How far either side of a match to look for those words, and what ends the
# clause before it gets there.
TERM_CONTEXT = 45
CLAUSE_BREAK = re.compile(r"[.;|•\n]|\s-\s")
# Longest plausible contract. Past this it is a company's age, not an offer.
MAX_TERM_MONTHS = 36


class GigError(RuntimeError):
    """The search could not be run, or every board request failed."""


class Progress(Protocol):
    """How a long run tells a caller where it has got to.

    A run is twenty minutes of network, so the dashboard needs a heartbeat;
    the CLI, which has a log, passes nothing and gets `_silent`.
    """

    def __call__(self, stage: str, done: int, total: int, note: str) -> None: ...


def _silent(stage: str, done: int, total: int, note: str) -> None:
    """The default: a run nobody is watching reports to nobody."""


# --------------------------------------------------------------------------
# Profile
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Skill:
    """One capability from the profile, and the words that evidence it."""

    key: str
    weight: float
    pattern: re.Pattern[str]

    def found_in(self, text: str) -> bool:
        return bool(self.pattern.search(text))


def _alias_pattern(aliases: Sequence[str]) -> re.Pattern[str]:
    """Whole-word alternation over the aliases, tolerating `c++` and `ci/cd`.

    `\\b` is useless at the end of "c++" — the boundary is already there, and
    `\\bc\\+\\+\\b` never matches. The lookarounds below treat `+` and `#` as
    part of a word so "c++" does not match inside "c++11" but does match in
    "strong c++ background".
    """
    body = "|".join(re.escape(a.strip().lower()) for a in aliases if a.strip())
    # The alternation must be grouped. Without the (?:...), the lookarounds
    # bind to the first and last branch only, so "c++11" matched a "c++" alias
    # sitting in the middle of the list and nothing else was bounded at all.
    return re.compile(rf"(?<![\w+#])(?:{body})(?![\w+#])", re.IGNORECASE)


@dataclass(frozen=True)
class Profile:
    """Who is looking, and what a good contract looks like for them."""

    name: str = ""
    headline: str = ""
    location: str = ""
    search_terms: tuple[str, ...] = ()
    locations: tuple[str, ...] = ("",)
    skills: tuple[Skill, ...] = ()
    must_match_any: frozenset[str] = frozenset()
    long_term_signals: Mapping[str, float] = field(default_factory=dict)
    negative_signals: Mapping[str, float] = field(default_factory=dict)
    title_blocklist: tuple[str, ...] = ()
    min_score: int = 45

    def skill(self, key: str) -> Skill | None:
        return next((s for s in self.skills if s.key == key), None)


def _signals(raw: object) -> dict[str, float]:
    """A signal table, lowercased so it can be matched against the haystack."""
    if not isinstance(raw, dict):
        return {}
    return {str(k).lower(): float(v) for k, v in raw.items()}


def load_profile(path: Path) -> Profile:
    """Read a profile file, failing loudly on the parts that must be there."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        raise GigError(
            f"no profile at {path}. Copy {DEFAULT_PROFILE} and edit it, or pass --profile."
        ) from None
    except yaml.YAMLError as exc:
        raise GigError(f"{path} is not valid YAML: {exc}") from None

    if not isinstance(raw, dict):
        raise GigError(f"{path} should hold a mapping, not {type(raw).__name__}.")

    terms = tuple(
        dict.fromkeys(str(t).strip() for t in raw.get("search_terms", []) if str(t).strip())
    )
    if not terms:
        raise GigError(f"{path} lists no search_terms — there is nothing to search for.")

    skills: list[Skill] = []
    for key, spec in (raw.get("skills") or {}).items():
        aliases = spec.get("aliases") if isinstance(spec, dict) else None
        weight = float(spec.get("weight", 1)) if isinstance(spec, dict) else 1.0
        skills.append(Skill(str(key), weight, _alias_pattern(aliases or [str(key)])))
    if not skills:
        raise GigError(f"{path} lists no skills — every posting would score the same.")

    known = {s.key for s in skills}
    must = frozenset(str(k) for k in raw.get("must_match_any", []) if str(k) in known)

    # `locations: [""]` is the common case and means "no location filter".
    locations = tuple(dict.fromkeys(str(x).strip() for x in raw.get("locations", [""])))

    return Profile(
        name=str(raw.get("name", "")),
        headline=str(raw.get("headline", "")),
        location=str(raw.get("location", "")),
        search_terms=terms,
        locations=locations or ("",),
        skills=tuple(skills),
        must_match_any=must,
        long_term_signals=_signals(raw.get("long_term_signals")),
        negative_signals=_signals(raw.get("negative_signals")),
        title_blocklist=tuple(str(t).lower() for t in raw.get("title_blocklist", [])),
        min_score=int(raw.get("min_score", 45)),
    )


# --------------------------------------------------------------------------
# The search
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class GigSpec:
    """One run: which slice of the profile to search, and how hard to try."""

    terms: tuple[str, ...] = ()
    locations: tuple[str, ...] = ()
    boards: tuple[str, ...] = DEFAULT_BOARDS
    results_per_term: int = DEFAULT_RESULTS_PER_TERM
    hours_old: int | None = None
    max_details: int = DEFAULT_MAX_DETAILS
    detail_workers: int = DEFAULT_DETAIL_WORKERS
    proxies: tuple[str, ...] = ()
    refresh_cache: bool = False

    def falling_back_to(self, proxies: Sequence[str]) -> GigSpec:
        """This run, using configured proxies only if none were named."""
        if self.proxies or not proxies:
            return self
        return replace(self, proxies=tuple(proxies))

    def searches(self) -> tuple[tuple[str, str, str], ...]:
        """Every (board, term, location) triple, deduped. One batch each."""
        triples = (
            (b, t, loc)
            for b in (self.boards or DEFAULT_BOARDS)
            for t in self.terms
            for loc in (self.locations or ("",))
        )
        return tuple(dict.fromkeys(triples))

    def describe(self) -> str:
        boards = self.boards or DEFAULT_BOARDS
        parts = [f"{len(boards)} boards ({', '.join(boards)})"]
        parts.append(f"{len(self.terms)} terms x {len(self.locations or ('',))} locations")
        parts.append(f"{self.results_per_term} results each")
        if self.hours_old:
            parts.append(f"posted in the last {self.hours_old}h")
        parts.append(f"up to {self.max_details} detail fetches")
        if self.proxies:
            # Count only — a proxy URL usually carries a username and password.
            parts.append(f"via {len(self.proxies)} prox{'y' if len(self.proxies) == 1 else 'ies'}")
        return ", ".join(parts)


# Legal-entity suffixes, dropped before a company name becomes a key. Boards
# disagree about them constantly — Indeed's "RevenueBase" and Glassdoor's
# "RevenueBase Inc" are one contract listed twice. Matched as whole tokens,
# never as trailing letters: squashing the name first would turn "Cisco" into
# "cis" by eating a "co" that was never a suffix.
LEGAL_SUFFIXES = frozenset(
    {
        "inc", "llc", "ltd", "limited", "corp", "corporation", "plc", "co",
        "company", "gmbh", "pvt", "pte", "llp", "sa", "ag", "bv", "nv", "srl",
        "oy", "ab", "as", "spa", "sas",
    }
)


def _company_token(company: str) -> str:
    """A company name reduced to what identifies it, suffixes removed."""
    words = re.findall(r"[a-z0-9]+", company.lower())
    while words and words[-1] in LEGAL_SUFFIXES:
        words.pop()
    return "".join(words)


def posting_key(company: str, title: str, fallback: str) -> str:
    """The identity two postings share when they are the same contract.

    Board ids do not agree — the same contract is `li-4490750720` on LinkedIn
    and something else entirely on Indeed — so the id cannot be the key once
    more than one board is searched, and it cannot be the key at all when the
    comparison is against yesterday's CSV. Title plus company can be both.

    `fallback` carries the run when there is no company to anchor to:
    without it every anonymous "Python Developer" collapses into one lead.
    """
    squashed = _company_token(company)
    if not squashed or squashed == "unknown":
        return f"?{fallback.strip().lower()}"
    return f"{squashed}|{re.sub(r'[^a-z0-9]+', '', title.lower())}"


def seen_keys(paths: Iterable[Path]) -> tuple[set[str], list[Path]]:
    """Every posting already written to a previous run's CSV.

    This is what makes a second run readable: the point of running again is
    the postings that were not there last time, and a report that re-lists
    last week's fifty is one nobody scrolls to the bottom of. Matching is by
    `posting_key`, so a contract first seen on LinkedIn is still recognised
    when Indeed turns it up the next day.

    Unreadable or irrelevant files are skipped rather than fatal — a stray
    CSV in output/ should not end a twenty-minute run.
    """
    import csv

    keys: set[str] = set()
    read: list[Path] = []
    for path in paths:
        try:
            with path.open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
        except (OSError, UnicodeDecodeError, csv.Error) as exc:
            logger.warning("Could not read {} as a previous run — {}", path, exc)
            continue
        if not rows or "title" not in rows[0]:
            continue
        for row in rows:
            keys.add(
                posting_key(
                    row.get("company") or "",
                    row.get("title") or "",
                    row.get("job_url") or "",
                )
            )
        read.append(path)
    return keys, read


def previous_runs(output_dir: Path, exclude: Path | None = None) -> list[Path]:
    """Every gig CSV already in the output directory, oldest first."""
    found = sorted(output_dir.glob("gigs-*.csv"))
    resolved = exclude.resolve() if exclude else None
    return [p for p in found if resolved is None or p.resolve() != resolved]


@dataclass
class Posting:
    """One posting, as found and then as judged."""

    id: str
    title: str
    company: str
    job_url: str
    board: str = LINKEDIN
    location: str = ""
    date_posted: str = ""
    company_url: str = ""
    found_by: tuple[str, ...] = ()
    description: str = ""
    employment_type: str = ""
    seniority: str = ""
    detail_fetched: bool = False

    # Filled by score().
    score: int = 0
    duration_months: int | None = None
    matched_skills: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    penalties: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        """The identity used to dedupe: across boards, terms, and past runs.

        The URL is the fallback rather than the id so that this matches what
        `seen_keys` can reconstruct from a CSV, which has no id column.
        """
        return posting_key(self.company, self.title, self.job_url)

    @property
    def haystack(self) -> str:
        """Everything known about the posting as one lowercase blob.

        `seniority` belongs here: LinkedIn's "Entry level" is often the only
        place a posting admits who it is for, and the body never repeats it.
        """
        return " ".join(
            (
                self.title,
                self.company,
                self.location,
                self.employment_type,
                self.seniority,
                self.description,
            )
        ).lower()

    @property
    def verdict(self) -> str:
        if self.score >= 70:
            return "strong"
        return "worth a look" if self.score >= 50 else "weak"

    def row(self) -> dict[str, Any]:
        """The CSV shape. `company`/`title`/`job_url` keep src.loader happy."""
        return {
            "company": self.company,
            "title": self.title,
            "job_url": self.job_url,
            "board": self.board,
            "score": self.score,
            "verdict": self.verdict,
            "duration_months": self.duration_months if self.duration_months else "",
            "matched_skills": ", ".join(self.matched_skills),
            "evidence": "; ".join(self.evidence),
            "concerns": "; ".join(self.penalties),
            "employment_type": self.employment_type,
            "seniority": self.seniority,
            "location": self.location,
            "date_posted": self.date_posted,
            "company_url": self.company_url,
            "found_by": ", ".join(self.found_by),
            "description": self.description[:4000],
        }


def _cell(value: object) -> str:
    """A DataFrame cell as text, with pandas' empties treated as empty.

    Same trap as src.jobs.cell: a missing cell is float("nan"), which is
    truthy, and `str(nan)` is the perfectly plausible-looking string "nan".
    """
    if value is None:
        return ""
    if isinstance(value, float) and value != value:  # NaN is the only x != x
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"nan", "none", "<na>", "nat"} else text


def _country_for(location: str) -> str:
    """Indeed's country setting, inferred from the location we are searching.

    Indeed is a different site per country and silently returns nothing when
    the country and the location disagree — "Bengaluru" against `usa` is an
    empty page, not an error, which is the kind of failure that reads like
    "no work exists".
    """
    return COUNTRY_BY_LOCATION.get(location.strip().lower(), "usa")


def search(
    spec: GigSpec, on_progress: Progress | None = None
) -> tuple[list[Posting], dict[str, str]]:
    """Run the cheap pass: every (board, term, location).

    Descriptions are asked for everywhere except LinkedIn, where they cost one
    rate-limited request each and are handled later by the staged budget. On
    Indeed and Google the description rides along in the search response, so
    those postings arrive complete and never touch `fetch_details`.

    Returns the deduped postings and one error line per search that failed. A
    failed search is not fatal — one board refusing still leaves the others.
    """
    from jobspy import scrape_jobs  # heavy (pandas, curl_cffi); keep off CLI startup

    report = on_progress or _silent
    found: dict[str, Posting] = {}
    errors: dict[str, str] = {}
    searches = spec.searches()

    for index, (board, term, location) in enumerate(searches):
        label = f"{board}: {term}" + (f" in {location}" if location else "")
        report("search", index, len(searches), f"searching {label}")
        try:
            frame = scrape_jobs(
                site_name=[board],
                search_term=term,
                # Google reads this instead of `search_term`, and appends
                # " jobs" and " near <location>" to it itself — so pass the
                # bare term. Spelling out "... jobs" here produces the query
                # "<term> jobs jobs", which matches nothing.
                google_search_term=term if board == "google" else None,
                location=location or None,
                country_indeed=_country_for(location),
                results_wanted=spec.results_per_term,
                hours_old=spec.hours_old,
                # LinkedIn's scraper ignores both of these and warns. The
                # filtering happens in score() instead. The other boards do
                # honour them, but asking narrows the pool rather than widening
                # it, so the rules stay in one place for every board.
                is_remote=False,
                job_type=None,
                fetch_description=board != LINKEDIN,
                description_format="plain",
                proxies=list(spec.proxies) or None,
                verbose=0,
            )
        except Exception as exc:  # noqa: BLE001 - one bad search must not end the run
            errors[label] = str(exc)
            logger.warning("Gig search failed for {} — {}", label, exc)
            continue

        for board_error in frame.attrs.get("errors", {}).values():
            errors[label] = str(board_error)

        before = len(found)
        for record in _records(frame):
            posting = _posting_from(record, term, board)
            if not posting:
                continue
            if existing := found.get(posting.key):
                # Same posting, another search. Remember which terms found it:
                # a posting three searches agree on is usually a better fit.
                existing.found_by = tuple(dict.fromkeys(existing.found_by + (term,)))
                # Boards disagree about how much they tell you. Keep the
                # fullest description we have been offered.
                if len(posting.description) > len(existing.description):
                    existing.description = posting.description
                    existing.detail_fetched = True
                existing.employment_type = existing.employment_type or posting.employment_type
            else:
                found[posting.key] = posting
        logger.info("Gig search {} — {} postings, {} new", label, len(frame), len(found) - before)
        report(
            "search",
            index + 1,
            len(searches),
            f"{len(found)} postings after {index + 1} of {len(searches)} searches",
        )

    return list(found.values()), errors


def _records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    return [] if frame.empty else frame.to_dict(orient="records")


def _posting_from(record: Mapping[str, Any], term: str, board: str = LINKEDIN) -> Posting | None:
    url = _cell(record.get("job_url"))
    company = _cell(record.get("company"))
    title = _cell(record.get("title"))
    if not (url and title):
        return None
    # JobSpy ids look like "li-4123456789"; the numeric part is the job id the
    # LinkedIn view URL uses, and it is what a detail fetch needs.
    job_id = _cell(record.get("id")).removeprefix("li-") or url.rstrip("/").rpartition("/")[2]
    description = _cell(record.get("description"))
    return Posting(
        id=job_id,
        title=title,
        company=company or "Unknown",
        job_url=url,
        board=board,
        location=_cell(record.get("location")),
        date_posted=_cell(record.get("date_posted")),
        company_url=_cell(record.get("company_url_direct")) or _cell(record.get("company_url")),
        found_by=(term,),
        description=description,
        employment_type=_cell(record.get("job_type")),
        # Boards other than LinkedIn describe the job in the search response,
        # so these arrive complete: no detail budget, no title-only cap.
        detail_fetched=bool(description),
    )


# --------------------------------------------------------------------------
# Prefilter — deciding which postings deserve a request
# --------------------------------------------------------------------------


@lru_cache(maxsize=512)
def _blocklist_pattern(word: str) -> re.Pattern[str]:
    """A blocklist entry as a whole-word pattern.

    Substring matching is what this replaces, and it was expensive: "intern"
    sat inside "International" and "Internal Platform", "sales" inside
    "Salesforce", and each of those is a posting thrown away before it ever
    cost a request. The boundaries are lookarounds rather than `\\b` so an
    entry ending in punctuation keeps working.

    The gap between words matches spaces, hyphens and underscores alike, so
    one entry covers the three spellings a job title uses interchangeably:
    "full stack", "Full-Stack" and "full_stack".
    """
    body = r"[\s_-]+".join(re.escape(part) for part in word.split())
    return re.compile(rf"(?<!\w){body}(?!\w)", re.IGNORECASE)


def blocked_title(title: str, profile: Profile) -> str | None:
    """The blocklist entry this title trips, if any."""
    return next(
        (word for word in profile.title_blocklist if _blocklist_pattern(word).search(title)),
        None,
    )


def title_promise(posting: Posting, profile: Profile) -> float:
    """How much a title alone suggests this is worth a detail fetch.

    Used only to spend the fetch budget in the right order. It is deliberately
    generous: a title is three words, and plenty of good contracts hide behind
    "Senior Engineer".
    """
    title = posting.title.lower()
    score = sum(s.weight for s in profile.skills if s.found_in(title))
    if any(word in title for word in CONTRACT_WORDS):
        score += 12
    if any(word in title for word in REMOTE_WORDS) or "remote" in posting.location.lower():
        score += 4
    # Three searches agreeing is weak but free evidence.
    score += 2 * (len(posting.found_by) - 1)
    return score


def prefilter(
    postings: Sequence[Posting], profile: Profile
) -> tuple[list[Posting], dict[str, int]]:
    """Drop what the title already rules out, best-first for the fetch budget."""
    kept: list[Posting] = []
    dropped: dict[str, int] = {}
    for posting in postings:
        if word := blocked_title(posting.title, profile):
            dropped[word] = dropped.get(word, 0) + 1
            continue
        kept.append(posting)
    kept.sort(key=lambda p: title_promise(p, profile), reverse=True)
    return kept, dropped


# --------------------------------------------------------------------------
# Detail fetching, with a disk cache
# --------------------------------------------------------------------------


class DescriptionCache:
    """Job descriptions kept on disk by job id.

    The point is repeat runs. Searching the same twelve terms daily returns
    mostly the same postings, and a description does not change once posted —
    so the second run should cost searches only.
    """

    def __init__(self, path: Path, days: int = CACHE_DAYS) -> None:
        self.path = path
        self.days = days
        self._lock = Lock()
        self._dirty = False
        self._entries: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return  # A missing or corrupt cache is a cold cache, not an error.
        if not isinstance(data, dict):
            return
        cutoff = datetime.now() - timedelta(days=self.days)
        for job_id, entry in data.items():
            if not isinstance(entry, dict):
                continue
            try:
                if datetime.fromisoformat(str(entry.get("fetched"))) >= cutoff:
                    self._entries[str(job_id)] = entry
            except ValueError:
                continue

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._entries.get(job_id)

    def put(self, job_id: str, entry: dict[str, Any]) -> None:
        with self._lock:
            self._entries[job_id] = {**entry, "fetched": datetime.now().isoformat()}
            self._dirty = True

    def save(self) -> None:
        if not self._dirty:
            return
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self._entries), encoding="utf-8")
            self._dirty = False

    def __len__(self) -> int:
        return len(self._entries)


_sessions = local()


def _session(proxies: Sequence[str]) -> Any:
    """One LinkedIn session per thread, with JobSpy's headers and proxy rotation.

    Returns `Any` because JobSpy's RequestsRotating is only importable once
    pandas and curl_cffi have loaded, and this module stays importable without
    them.
    """
    existing = getattr(_sessions, "session", None)
    if existing is None:
        from jobspy.linkedin.constant import headers
        from jobspy.util import RequestsRotating

        existing = RequestsRotating(proxies=list(proxies) or None, clear_cookies=True)
        existing.headers.update(headers)
        _sessions.session = existing
    return existing


def _criteria(soup: Any, label: str) -> str:  # noqa: ANN401 - BeautifulSoup is untyped
    """One value from the posting's "Seniority level / Employment type" list."""
    header = soup.find("h3", string=re.compile(rf"\s*{re.escape(label)}\s*"))
    value = header.find_next_sibling("span") if header else None
    return value.get_text(strip=True) if value else ""


def parse_detail(html: str) -> dict[str, str]:
    """Pull the description and the posting criteria out of a job page."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    body = soup.find("div", class_="show-more-less-html__markup")
    text = re.sub(r"\s+", " ", body.get_text(separator=" ")).strip() if body else ""
    return {
        "description": text,
        "employment_type": _criteria(soup, "Employment type"),
        "seniority": _criteria(soup, "Seniority level"),
    }


@dataclass
class FetchStats:
    requested: int = 0
    from_cache: int = 0
    fetched: int = 0
    failed: int = 0
    blocked: bool = False


def fetch_details(
    postings: Sequence[Posting],
    spec: GigSpec,
    cache: DescriptionCache,
    on_progress: Progress | None = None,
) -> FetchStats:
    """Fill in descriptions for `postings`, from cache where possible.

    Mutates the postings in place. Failures are logged, not raised: a posting
    without a description still scores on its title, it just scores worse.
    """
    report = on_progress or _silent
    stats = FetchStats(requested=len(postings))
    pending = []
    for posting in postings:
        entry = None if spec.refresh_cache else cache.get(posting.id)
        if entry:
            posting.description = str(entry.get("description", "")) or posting.description
            posting.employment_type = (
                str(entry.get("employment_type", "")) or posting.employment_type
            )
            posting.seniority = str(entry.get("seniority", ""))
            posting.detail_fetched = True
            stats.from_cache += 1
        else:
            pending.append(posting)

    if not pending:
        logger.info("Gig details — all {} from cache", stats.from_cache)
        report("details", stats.from_cache, stats.from_cache, "every description was cached")
        return stats

    cooldown = _Cooldown()
    workers = max(1, min(spec.detail_workers, len(pending)))
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for posting, entry in zip(
            pending, pool.map(lambda p: _fetch_one(p, spec, cooldown), pending), strict=True
        ):
            done += 1
            report(
                "details",
                done,
                len(pending),
                f"read {done} of {len(pending)} descriptions"
                + (" — LinkedIn is throttling" if cooldown.tripped else ""),
            )
            if entry is None:
                stats.failed += 1
                continue
            posting.description = entry["description"]
            posting.employment_type = entry["employment_type"] or posting.employment_type
            posting.seniority = entry["seniority"]
            posting.detail_fetched = True
            cache.put(posting.id, entry)
            stats.fetched += 1

    cache.save()
    stats.blocked = cooldown.tripped and stats.fetched == 0
    logger.info(
        "Gig details — {} cached, {} fetched, {} failed",
        stats.from_cache,
        stats.fetched,
        stats.failed,
    )
    return stats


class _Cooldown:
    """Shared back-off, so one 429 slows every worker rather than one.

    LinkedIn rate-limits by IP, not by connection: a worker that keeps going
    after a 429 is what turns a slow run into a blocked one.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._until = 0.0
        self.tripped = False

    def wait(self) -> None:
        with self._lock:
            remaining = self._until - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)

    def trip(self, seconds: float) -> None:
        with self._lock:
            self._until = max(self._until, time.monotonic() + seconds)
            self.tripped = True


def _fetch_one(posting: Posting, spec: GigSpec, cooldown: _Cooldown) -> dict[str, str] | None:
    """One detail page, with jittered pacing and a retry after a rate limit."""
    session = _session(spec.proxies)
    url = LINKEDIN_VIEW.format(id=posting.id)
    for attempt in range(2):
        cooldown.wait()
        # JobSpy paces LinkedIn at 3-7s for a reason. Spread across N workers
        # this still comes out well under the rate limit.
        time.sleep(random.uniform(1.0, 2.5) * max(1, spec.detail_workers) / 2)
        try:
            response = session.get(url, timeout=20)
        except Exception as exc:  # noqa: BLE001 - every transport error is the same here
            logger.debug("Gig detail {} failed — {}", posting.id, exc)
            return None
        if response.status_code in (429, 403):
            cooldown.trip(30 if attempt == 0 else 0)
            logger.warning("Gig detail {} rate-limited ({})", posting.id, response.status_code)
            continue
        if response.status_code != 200:
            return None
        detail = parse_detail(response.text)
        return detail if detail["description"] else None
    return None


# --------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------


def duration_months(text: str) -> int | None:
    """The longest engagement length the text commits to, in months.

    "6-12 months" is twelve, not six: the range's top is what you can plan
    around. Two things are deliberately not durations — anything over three
    years, which is a company's history rather than a contract, and any number
    sitting next to the word "experience", which is what the posting wants
    *from you* rather than what it offers.
    """
    best: int | None = None

    def consider(months: int, start: int, end: int) -> None:
        nonlocal best
        if not 1 <= months <= MAX_TERM_MONTHS:
            return
        # Clipped at the nearest punctuation, so "12 month contract. 5+ years
        # of experience" keeps its twelve months — the experience sentence is
        # a different claim, and a flat character window would swallow it.
        left = CLAUSE_BREAK.split(text[max(0, start - TERM_CONTEXT) : start])[-1]
        right = CLAUSE_BREAK.split(text[end : end + TERM_CONTEXT])[0]
        if NOT_A_TERM.search(left + text[start:end] + right):
            return
        best = months if best is None else max(best, months)

    for match in DURATION_RE.finditer(text):
        low, high, unit = match.group(1), match.group(2), match.group(3).lower()
        value = int(high or low)
        months = value * 12 if unit.startswith(("year", "yr")) else value
        consider(months, match.start(), match.end())
    for match in WORD_DURATION_RE.finditer(text):
        value = WORD_NUMBERS[match.group(1).lower()]
        months = value * 12 if match.group(2).lower().startswith("year") else value
        consider(months, match.start(), match.end())
    return best


def _duration_score(posting: Posting, profile: Profile) -> tuple[float, list[str], list[str]]:
    """Points for how long the engagement is, from phrases and from numbers."""
    text = posting.haystack
    evidence: list[str] = []
    penalties: list[str] = []

    phrase_points, best_phrase = 0.0, ""
    for phrase, points in profile.long_term_signals.items():
        if phrase in text and points > phrase_points:
            phrase_points, best_phrase = points, phrase
    if phrase_points:
        evidence.append(f'says "{best_phrase}"')

    months = duration_months(text)
    posting.duration_months = months
    number_points = 0.0
    if months is not None:
        if months >= 12:
            number_points = DURATION_POINTS
        elif months >= 6:
            number_points = DURATION_POINTS * 0.85
        elif months >= 3:
            number_points = DURATION_POINTS * 0.4
        else:
            # An explicit "1 month" is the posting telling us it is not this.
            penalties.append(f"states {months} month engagement")
            number_points = -DURATION_POINTS * 0.5
        if number_points > 0:
            evidence.append(f"{months}-month term stated")

    points = max(phrase_points, number_points) if number_points >= 0 else number_points
    if not evidence and not penalties:
        evidence.append("no duration stated")
    return min(points, DURATION_POINTS), evidence, penalties


def score(posting: Posting, profile: Profile) -> Posting:
    """Judge one posting against the profile. Pure text rules, no API calls."""
    text = posting.haystack
    evidence: list[str] = []
    penalties: list[str] = []

    matched = [s for s in profile.skills if s.found_in(text)]
    posting.matched_skills = tuple(s.key for s in matched)
    weight = sum(s.weight for s in matched)
    skill_score = min(SKILL_POINTS, SKILL_POINTS * weight / SKILL_SATURATION)
    if matched:
        evidence.append("matches " + ", ".join(s.key for s in matched[:5]))

    duration_score, duration_evidence, duration_penalties = _duration_score(posting, profile)
    evidence += duration_evidence
    penalties += duration_penalties

    employment = posting.employment_type.lower()
    contract_words = [w for w in CONTRACT_WORDS if w in text]
    contract_score = 0.0
    if any(w in employment for w in ("contract", "temporary", "freelance")):
        contract_score = CONTRACT_POINTS
        evidence.append(f"employment type: {posting.employment_type}")
    elif "full-time" in employment or "full time" in employment:
        # Staffing firms list year-long contracts as full-time all the time,
        # so a contract word in the body still counts — but the disagreement
        # is worth seeing before you spend an hour on the application.
        if contract_words:
            contract_score = CONTRACT_POINTS * 0.4
            penalties.append(f'listed full-time but says "{contract_words[0]}"')
        else:
            contract_score = -CONTRACT_POINTS
            penalties.append("listed as full-time employment")
    elif contract_words:
        contract_score = CONTRACT_POINTS * 0.8
        evidence.append(f'says "{contract_words[0]}"')

    remote_score = 0.0
    if any(w in text for w in REMOTE_WORDS):
        remote_score = REMOTE_POINTS
        evidence.append("remote")
    elif profile.location and profile.location.split(",")[0].lower() in posting.location.lower():
        remote_score = REMOTE_POINTS * 0.6
        evidence.append("local to you")

    penalty_points = 0.0
    for phrase, points in profile.negative_signals.items():
        if phrase in text:
            penalty_points += points
            penalties.append(f'says "{phrase.strip()}"')

    # A posting nobody read the body of has thinner evidence than one we did.
    # Scoring it as if the silence were a "no" would bury perfectly good
    # contracts whose fetch happened to fail.
    total = skill_score + duration_score + contract_score + remote_score - penalty_points
    if not posting.detail_fetched:
        total = min(total, 55.0)
        evidence.append("title only — description not fetched")

    posting.score = max(0, min(100, round(total)))
    posting.evidence = tuple(evidence)
    posting.penalties = tuple(penalties)
    return posting


def meets_floor(posting: Posting, profile: Profile) -> bool:
    """Whether a posting clears the profile's bar on score and on relevance."""
    if posting.score < profile.min_score:
        return False
    if not profile.must_match_any:
        return True
    return bool(profile.must_match_any & set(posting.matched_skills))


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------


@dataclass
class GigResult:
    """What a run produced, and what it cost."""

    path: Path
    report_path: Path
    spec: GigSpec
    found: int = 0
    already_seen: int = 0
    compared_against: int = 0
    after_prefilter: int = 0
    kept: int = 0
    strong: int = 0
    searches: int = 0
    fetches: FetchStats = field(default_factory=FetchStats)
    dropped_by_title: dict[str, int] = field(default_factory=dict)
    kept_by_board: dict[str, int] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)

    @property
    def requests_made(self) -> int:
        """Roughly how many LinkedIn requests this cost.

        Searches return ~10 postings each, so a 50-result term is five.
        """
        per_term = max(1, -(-self.spec.results_per_term // 10))
        return self.searches * per_term + self.fetches.fetched

    def summary(self) -> str:
        seen = f", {self.already_seen} already seen" if self.already_seen else ""
        return (
            f"{self.kept} gigs kept ({self.strong} strong) from {self.found} postings"
            f"{seen}, ~{self.requests_made} requests"
        )

    def problems(self) -> list[str]:
        lines = [f"{label}: {reason}" for label, reason in sorted(self.errors.items())]
        if self.fetches.blocked:
            lines.append(
                "every detail fetch was rate-limited — scores are title-only. "
                "Use --proxy, or lower --detail-workers."
            )
        elif self.fetches.failed:
            lines.append(
                f"{self.fetches.failed} detail pages could not be read; those "
                "postings were scored on their titles."
            )
        return lines


def filename_for(now: datetime | None = None) -> str:
    return f"gigs-linkedin-{(now or datetime.now()).strftime('%Y%m%d-%H%M')}.csv"


def write_csv(postings: Sequence[Posting], destination: Path) -> None:
    """Write the ranked gigs. Column order is what a human reads first."""
    import pandas as pd

    destination.parent.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame([p.row() for p in postings])
    frame.to_csv(destination, index=False)


def write_report(
    postings: Sequence[Posting], result: GigResult, destination: Path, profile: Profile
) -> None:
    """A readable shortlist — the thing you actually act on."""
    lines = [
        f"# Freelance gigs for {profile.name or 'you'}",
        "",
        f"_{datetime.now().strftime('%d %b %Y, %H:%M')} — {result.summary()}_",
        "",
        f"- Searched: {result.searches} (board, term, location) searches",
        f"- Postings found: {result.found}, kept after title filter: {result.after_prefilter}",
    ]
    if result.compared_against:
        lines.append(
            f"- New since last time: {result.found - result.already_seen} "
            f"({result.already_seen} already reported across "
            f"{result.compared_against} earlier run(s), not listed below)"
        )
    lines += [
        f"- Descriptions: {result.fetches.from_cache} cached, {result.fetches.fetched} fetched",
        f"- Above the {profile.min_score}-point floor: {result.kept}",
    ]
    if result.kept_by_board:
        mix = ", ".join(
            f"{n} from {board}"
            for board, n in sorted(result.kept_by_board.items(), key=lambda kv: -kv[1])
        )
        lines.append(f"- Where they came from: {mix}")
    # The title filter is the single biggest reduction in the run, and until
    # now it reported nothing — a blocklist entry quietly eating 200 postings
    # looked exactly like a quiet day on the board.
    if result.dropped_by_title:
        worst = sorted(result.dropped_by_title.items(), key=lambda kv: -kv[1])[:6]
        total = sum(result.dropped_by_title.values())
        lines.append(
            f"- Title filter dropped {total}: " + ", ".join(f'{n} x "{word}"' for word, n in worst)
        )
    lines.append("")
    if problems := result.problems():
        lines += ["## Problems", ""] + [f"- {line}" for line in problems] + [""]

    for group in ("strong", "worth a look"):
        chosen = [p for p in postings if p.verdict == group]
        if not chosen:
            continue
        lines += [f"## {group.title()} ({len(chosen)})", ""]
        for posting in chosen:
            months = posting.duration_months
            term = f"{months} months" if months else "term unstated"
            lines += [
                f"### {posting.score} — {posting.title}",
                f"**{posting.company}** · {posting.location or 'location unstated'} · {term}"
                + (f" · {posting.employment_type}" if posting.employment_type else ""),
                "",
                f"- Why: {'; '.join(posting.evidence) or 'no evidence recorded'}",
            ]
            if posting.penalties:
                lines.append(f"- Watch out: {'; '.join(posting.penalties)}")
            lines += [f"- {posting.job_url}", ""]

    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text("\n".join(lines), encoding="utf-8")


# --------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------


def find(
    spec: GigSpec,
    profile: Profile,
    destination: Path,
    cache_path: Path,
    on_progress: Progress | None = None,
    seen: Sequence[Path] = (),
) -> tuple[GigResult, list[Posting]]:
    """Search, drop what a previous run already reported, score, write.

    `seen` is the CSVs of earlier runs. Postings matching one are dropped
    straight after the search — before the detail budget, not after — so a
    contract already on last week's shortlist costs nothing to rediscover
    and does not take a fetch slot from something genuinely new.

    Raises GigError only when nothing at all came back — a file of zero gigs
    caused by a block reads like "there is no work", which is the one wrong
    conclusion to leave someone with. Finding only postings you have already
    been shown is a different outcome and is not an error: it writes an empty
    file and says so.
    """
    report = on_progress or _silent
    logger.info("Gig run — {}", spec.describe())
    postings, errors = search(spec, report)
    if not postings:
        raise GigError(
            "the boards returned no postings — "
            + ("; ".join(f"{k}: {v}" for k, v in sorted(errors.items())) or "every search failed")
        )

    total_found = len(postings)
    known, compared = seen_keys(seen)
    if known:
        postings = [p for p in postings if p.key not in known]
        logger.info(
            "Gig run — {} of {} postings already seen in {} earlier run(s)",
            total_found - len(postings),
            total_found,
            len(compared),
        )
        report(
            "search",
            total_found,
            total_found,
            f"{len(postings)} new, {total_found - len(postings)} seen before",
        )

    candidates, dropped = prefilter(postings, profile)
    # Only LinkedIn postings can cost a request — everything else came back
    # described. Spending the budget on the undescribed ones, best-first, is
    # what lets the board count grow without the request count following it.
    needs_detail = [p for p in candidates if p.board == LINKEDIN and not p.detail_fetched]
    budget = needs_detail[: spec.max_details]
    report(
        "details",
        0,
        len(budget),
        f"{len(candidates)} of {len(postings)} postings worth reading; "
        f"{len(candidates) - len(needs_detail)} already described",
    )
    cache = DescriptionCache(cache_path)
    fetches = fetch_details(budget, spec, cache, report)

    report("scoring", 0, len(candidates), f"scoring {len(candidates)} postings")
    scored = sorted((score(p, profile) for p in candidates), key=lambda p: p.score, reverse=True)
    kept = [p for p in scored if meets_floor(p, profile)]

    result = GigResult(
        path=destination,
        report_path=destination.with_suffix(".md"),
        spec=spec,
        found=total_found,
        already_seen=total_found - len(postings),
        compared_against=len(compared),
        after_prefilter=len(candidates),
        kept=len(kept),
        strong=sum(1 for p in kept if p.verdict == "strong"),
        searches=len(spec.searches()),
        fetches=fetches,
        dropped_by_title=dropped,
        kept_by_board=Counter(p.board for p in kept),
        errors=errors,
    )
    write_csv(kept, destination)
    write_report(kept, result, result.report_path, profile)
    logger.info("Gig run wrote {} — {}", destination.name, result.summary())
    report("done", len(kept), len(kept), result.summary())
    return result, kept


def spec_from_profile(profile: Profile, **overrides: Any) -> GigSpec:
    """The run the profile describes, before any command-line overrides."""
    base = GigSpec(terms=profile.search_terms, locations=profile.locations)
    return replace(base, **{k: v for k, v in overrides.items() if v is not None})


def parse_terms(text: str) -> tuple[str, ...]:
    """A comma list of search terms, deduped, order kept."""
    return tuple(dict.fromkeys(part.strip() for part in text.split(",") if part.strip()))


def parse_locations(text: str) -> tuple[str, ...]:
    """A comma list of locations. `--locations ""` means no location filter."""
    parsed = tuple(dict.fromkeys(part.strip() for part in text.split(",")))
    return parsed or ("",)


def iter_terms(profile: Profile, chosen: Iterable[str]) -> tuple[str, ...]:
    """Chosen terms if any were given, otherwise the profile's own."""
    return tuple(chosen) or profile.search_terms
