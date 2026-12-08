"""Profiles and gig searches, as the dashboard needs them.

The rest of the dashboard is built around `RunState`: upload a lead list, run
the LLM pipeline over it, review drafts. A gig search is a different shape —
no upload, no LLM, no per-lead drafts, and a twenty-minute network phase — so
it gets its own small registry rather than being bent into that one.

Two kinds of job live here:

- **search** — a LinkedIn run for one profile. Long, rate-limited, and the
  reason anything here is backgrounded at all.
- **profile** — one LLM call that turns an uploaded CV into a profile. Short,
  but long enough that holding a request open for it would time out on a slow
  provider.

Both are serialised through a single worker thread. That is deliberate: two
concurrent searches would share one IP and race each other into LinkedIn's
rate limiter, so the second would make the first worse rather than finishing
sooner.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any

import yaml
from loguru import logger

from src.gigs import (
    DEFAULT_CACHE,
    LINKEDIN,
    GigError,
    GigSpec,
    Posting,
    Profile,
    filename_for,
    find,
    load_profile,
    parse_locations,
    parse_terms,
    previous_runs,
    spec_from_profile,
)
from src.jobs import parse_proxies
from src.settings import Settings

# Where generated and hand-written profiles both live.
PROFILE_DIR = Path("config")
# A profile file is any YAML in config/ that `load_profile` accepts. That is a
# looser rule than a naming convention, and a better one: it means a file
# someone wrote by hand with any name still shows up in the picker.
PROFILE_GLOB = "*.yaml"


@dataclass(frozen=True)
class ProfileEntry:
    """One profile file, as the picker and the editor both need it."""

    name: str  # the file stem, used as the id in URLs
    path: Path
    headline: str = ""
    person: str = ""
    terms: int = 0
    skills: int = 0
    error: str = ""

    @property
    def usable(self) -> bool:
        return not self.error

    @property
    def label(self) -> str:
        who = self.person or self.name
        return f"{who} — {self.headline}" if self.headline else who

    def describe(self) -> str:
        if self.error:
            return self.error
        return f"{self.terms} search terms, {self.skills} skills"


def list_profiles(base: Path) -> list[ProfileEntry]:
    """Every profile in config/, loadable or not.

    A broken one is listed rather than hidden: the whole point of showing it
    is that someone can open the editor and fix it.
    """
    entries: list[ProfileEntry] = []
    for path in sorted(base.glob(PROFILE_GLOB)):
        try:
            profile = load_profile(path)
        except GigError as exc:
            # icp.yaml lives here too and is not a profile. Only surface a
            # file that was *trying* to be one.
            if "search_terms" in path.read_text(encoding="utf-8", errors="replace"):
                entries.append(ProfileEntry(path.stem, path, error=str(exc)))
            continue
        entries.append(
            ProfileEntry(
                name=path.stem,
                path=path,
                headline=profile.headline,
                person=profile.name,
                terms=len(profile.search_terms),
                skills=len(profile.skills),
            )
        )
    return entries


def find_profile(base: Path, name: str) -> ProfileEntry | None:
    """One profile by its file stem, with the path never leaving config/."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "", name or "")
    if not safe or safe != name:
        return None
    path = (base / f"{safe}.yaml").resolve()
    if not path.is_file() or path.parent != base.resolve():
        return None
    return next((e for e in list_profiles(base) if e.path.resolve() == path), None)


def validate_yaml(text: str, destination: Path) -> Profile:
    """Parse edited YAML as a profile, without writing a broken file.

    The editor saves through here so a typo is rejected while someone is
    looking at it, rather than twenty minutes into the run it would break.
    """
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise GigError(f"not valid YAML: {exc}") from None
    if not isinstance(parsed, dict):
        raise GigError("a profile must be a mapping of settings, not a list or a bare value.")

    scratch = destination.with_suffix(".yaml.check")
    try:
        scratch.write_text(text, encoding="utf-8")
        return load_profile(scratch)
    finally:
        scratch.unlink(missing_ok=True)


# --------------------------------------------------------------------------
# Jobs
# --------------------------------------------------------------------------


@dataclass
class GigJob:
    """One backgrounded search or profile build, and where it has got to."""

    id: str
    kind: str  # "search" | "profile"
    label: str
    status: str = "queued"  # queued | running | complete | error
    stage: str = ""
    note: str = ""
    done: int = 0
    total: int = 0
    error: str = ""
    started: datetime = field(default_factory=datetime.now)
    finished: datetime | None = None

    # Filled in by a finished search.
    summary: str = ""
    problems: list[str] = field(default_factory=list)
    leads: list[dict[str, Any]] = field(default_factory=list)
    already_seen: int = 0
    compared_against: int = 0
    csv_name: str = ""
    report_name: str = ""
    # Filled in by a finished profile build.
    profile_name: str = ""

    @property
    def percent(self) -> int:
        if self.status == "complete":
            return 100
        return int(self.done * 100 / self.total) if self.total else 0

    @property
    def running(self) -> bool:
        return self.status in {"queued", "running"}

    @property
    def elapsed(self) -> str:
        end = self.finished or datetime.now()
        seconds = int((end - self.started).total_seconds())
        return f"{seconds // 60}m {seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"

    @property
    def strong(self) -> int:
        return sum(1 for lead in self.leads if lead["verdict"] == "strong")


def _lead_row(posting: Posting) -> dict[str, Any]:
    """A posting flattened for the template. Jinja should not call methods."""
    return {
        "score": posting.score,
        "verdict": posting.verdict,
        "title": posting.title,
        "company": posting.company,
        "location": posting.location,
        "url": posting.job_url,
        "months": posting.duration_months,
        "employment_type": posting.employment_type,
        "skills": list(posting.matched_skills),
        "evidence": list(posting.evidence),
        "concerns": list(posting.penalties),
        "posted": posting.date_posted,
    }


class GigJobs:
    """Every gig job this process has run, newest first.

    In memory only. A search writes its CSV and report to output/, which is
    the durable artefact; this registry is the live view while it runs and a
    convenience afterwards.
    """

    def __init__(self, keep: int = 20) -> None:
        self._jobs: dict[str, GigJob] = {}
        self._order: list[str] = []
        self._keep = keep
        self._lock = Lock()
        # One at a time, on purpose — see the module docstring.
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gigjob")

    def get(self, job_id: str) -> GigJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def recent(self, limit: int = 10) -> list[GigJob]:
        with self._lock:
            return [self._jobs[i] for i in self._order[:limit]]

    def active(self) -> GigJob | None:
        """The job currently holding the worker, if any."""
        return next((job for job in self.recent(self._keep) if job.running), None)

    def _add(self, job: GigJob) -> GigJob:
        with self._lock:
            self._jobs[job.id] = job
            self._order.insert(0, job.id)
            for stale in self._order[self._keep :]:
                self._jobs.pop(stale, None)
            del self._order[self._keep :]
        return job

    def submit(self, kind: str, label: str, work: Callable[[GigJob], None]) -> GigJob:
        job = self._add(GigJob(id=uuid.uuid4().hex[:12], kind=kind, label=label))

        def run() -> None:
            job.status = "running"
            try:
                work(job)
                job.status = "complete"
            except GigError as exc:
                job.status, job.error = "error", str(exc)
                logger.warning("Gig job {} failed — {}", job.id, exc)
            except Exception as exc:  # noqa: BLE001 - a dead worker must not kill the pool
                job.status, job.error = "error", f"{type(exc).__name__}: {exc}"
                logger.exception("Gig job {} crashed", job.id)
            finally:
                job.finished = datetime.now()

        self._pool.submit(run)
        return job

    def search(
        self,
        spec: GigSpec,
        profile: Profile,
        settings: Settings,
        new_only: bool = False,
    ) -> GigJob:
        """Queue a board run for one profile.

        `new_only` compares against every gig CSV already in output/, so the
        shortlist holds what this run added rather than what it re-found.
        """
        output_dir = settings.resolve(settings.output_dir)
        destination = output_dir / filename_for()
        cache = settings.resolve(DEFAULT_CACHE)
        seen = previous_runs(output_dir, exclude=destination) if new_only else []

        def work(job: GigJob) -> None:
            def progress(stage: str, done: int, total: int, note: str) -> None:
                job.stage, job.done, job.total, job.note = stage, done, total, note

            result, kept = find(spec, profile, destination, cache, progress, seen=seen)
            job.summary = result.summary()
            job.problems = result.problems()
            job.leads = [_lead_row(p) for p in kept]
            job.already_seen = result.already_seen
            job.compared_against = result.compared_against
            job.csv_name = destination.name
            job.report_name = result.report_path.name

        label = f"{profile.name or 'profile'} — {spec.describe()}"
        job = self.submit("search", label, work)
        logger.info("Queued gig search {} — {}", job.id, spec.describe())
        return job

    def build_profile(
        self,
        source: str,
        destination: Path,
        template: Path,
        settings: Settings,
    ) -> GigJob:
        """Queue a CV -> profile build. One LLM call, inside the same worker."""

        def work(job: GigJob) -> None:
            # Imported here so the dashboard starts without paying for pypdf,
            # python-docx and the LLM clients on a page that may never use them.
            from src.llm import create_client
            from src.resume import (
                PROFILE_PROMPT,
                ResumeError,
                build_profile,
                read_source,
                write_profile,
            )

            job.stage, job.note, job.total, job.done = "reading", f"reading {source}", 3, 0
            try:
                text = read_source(source, settings.request_timeout, settings.user_agent)
            except ResumeError as exc:
                raise GigError(str(exc)) from None

            job.done, job.stage = 1, "drafting"
            job.note = f"asking {settings.describe_llm()} for a search profile"
            llm = create_client(
                settings.llm_provider,
                settings.llm_api_key or "",
                settings.llm_model,
                settings.llm_base_url,
                settings.request_timeout,
            )
            try:
                draft = build_profile(llm, settings.resolve(PROFILE_PROMPT), text)
            finally:
                llm.close()

            job.done, job.stage, job.note = 2, "writing", f"writing {destination.name}"
            try:
                built = write_profile(draft, source, destination, template)
            except ResumeError as exc:
                raise GigError(str(exc)) from None

            job.done = 3
            job.profile_name = destination.stem
            job.summary = (
                f"{built.name or destination.stem}: {len(built.search_terms)} search terms, "
                f"{len(built.skills)} skills"
            )

        job = self.submit("profile", f"Profile from {source}", work)
        logger.info("Queued profile build {} from {}", job.id, source)
        return job

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


# --------------------------------------------------------------------------
# Form handling
# --------------------------------------------------------------------------


def spec_from_form(
    profile: Profile, values: dict[str, Any], fallback_proxies: list[str]
) -> GigSpec:
    """Build a search spec from the dashboard form, clamping anything wild.

    Blank fields mean "use the profile's own", which is why every override is
    conditional rather than defaulted — a defaulted empty string would wipe
    the profile's twelve search terms and search for nothing.
    """

    def text(key: str) -> str:
        return str(values.get(key, "") or "").strip()

    def number(key: str, low: int, high: int, default: int) -> int:
        try:
            return max(low, min(int(values[key]), high))
        except (KeyError, TypeError, ValueError):
            return default

    def flag(key: str) -> bool:
        return str(values.get(key, "")).lower() in {"1", "true", "on", "yes"}

    terms = parse_terms(text("terms"))
    # An empty locations box is ambiguous — "use the profile's" or "search
    # everywhere"? A checkbox settles it, so neither reading is a silent one.
    if flag("anywhere"):
        locations: tuple[str, ...] | None = ("",)
    elif raw := text("locations"):
        locations = parse_locations(raw)
    else:
        locations = None

    return spec_from_profile(
        profile,
        terms=terms or None,
        locations=locations,
        results_per_term=number("results_per_term", 10, 200, 50),
        hours_old=number("hours_old", 0, 24 * 365, 0) or None,
        max_details=number("max_details", 0, 400, 60),
        detail_workers=number("detail_workers", 1, 8, 4),
        refresh_cache=flag("refresh_cache"),
        proxies=parse_proxies(text("proxies")) or tuple(fallback_proxies) or None,
    )


def estimate_requests(spec: GigSpec) -> int:
    """Roughly what this search will cost, before running it.

    Shown next to the button. A run is twenty minutes and a rate-limit risk;
    seeing "≈ 300 requests" before clicking is the difference between an
    informed choice and a surprise.

    The detail budget is counted once, not once per board: only LinkedIn
    postings are ever fetched one at a time, so adding Indeed and Google
    costs their searches and nothing else.
    """
    per_term = max(1, -(-spec.results_per_term // 10))
    searches = len(spec.searches()) * per_term
    return searches + (spec.max_details if LINKEDIN in spec.boards else 0)
