"""Turn a CV into a search profile, so `gigs` can be pointed at anyone.

`config/freelance-profile.yaml` was written by hand from one Toptal page. That
does not scale past one person, and it is the step most likely to be done
badly: the skills a CV *leads with* are rarely the ones a job board indexes,
and the search terms are a different vocabulary again ("LangGraph" on the CV,
"contract AI engineer" on LinkedIn).

So this module reads a CV — a PDF, a Word file, plain text, or a public
profile URL — and asks a model to translate it into the profile `src.gigs`
consumes. This is the one place in the gig pipeline where an LLM earns its
cost: it is a single call, and translation across vocabularies is exactly what
rules are bad at.

What the model is *not* asked for are the long-term and negative signal
tables. Those describe what a good freelance contract looks like, not who the
candidate is, so they are the same for everybody and are copied from the
shipped defaults instead of being regenerated (and quietly degraded) per CV.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml
from loguru import logger
from pydantic import BaseModel, Field, field_validator

from src.gigs import DEFAULT_PROFILE, GigError, Profile, load_profile
from src.llm import LLMClient, render_prompt

PROFILE_PROMPT = Path("config/prompts/freelance-profile.md")

# Enough of a CV to characterise someone. Past this it is publication lists
# and referees, and every extra token is paid for on a call that is already
# the only paid call in the pipeline.
MAX_SOURCE_CHARS = 24_000

TEXT_SUFFIXES = frozenset({".txt", ".md", ".markdown", ".rst", ".json", ".yaml", ".yml"})


class ResumeError(RuntimeError):
    """The CV could not be read, or the model did not return a usable profile."""


# --------------------------------------------------------------------------
# Reading the source
# --------------------------------------------------------------------------


def _from_pdf(path: Path) -> str:
    from pypdf import PdfReader

    try:
        pages = PdfReader(str(path)).pages
    except Exception as exc:  # noqa: BLE001 - pypdf raises a zoo of exception types
        raise ResumeError(f"could not read {path.name} as a PDF: {exc}") from None
    text = "\n".join(page.extract_text() or "" for page in pages)
    if not text.strip():
        raise ResumeError(
            f"{path.name} has no extractable text — it is probably a scan. "
            "Export a text-based PDF, or paste the text into a .txt file."
        )
    return text


def _from_docx(path: Path) -> str:
    from docx import Document

    try:
        document = Document(str(path))
    except Exception as exc:  # noqa: BLE001 - python-docx wraps several failures
        raise ResumeError(f"could not read {path.name} as a Word file: {exc}") from None
    # Tables matter here: plenty of CV templates put the whole skills section
    # in one, and paragraph text alone would miss it entirely.
    parts = [p.text for p in document.paragraphs]
    parts += [cell.text for table in document.tables for row in table.rows for cell in row.cells]
    return "\n".join(parts)


def _from_url(url: str, timeout: float, user_agent: str) -> str:
    import httpx
    from bs4 import BeautifulSoup

    try:
        response = httpx.get(
            url, timeout=timeout, follow_redirects=True, headers={"user-agent": user_agent}
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise ResumeError(f"could not fetch {url}: {exc}") from None

    soup = BeautifulSoup(response.text, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header"]):
        tag.decompose()
    text = re.sub(r"\n{3,}", "\n\n", soup.get_text(separator="\n")).strip()
    if len(text) < 200:
        raise ResumeError(
            f"{url} returned almost no text. A login-walled profile (LinkedIn's own "
            "pages, for instance) cannot be read this way — save it as a PDF instead."
        )
    return text


def read_source(source: str, timeout: float = 30.0, user_agent: str = "LeadPipeline/0.1") -> str:
    """The text of a CV, from whatever form it arrives in.

    Truncation is deliberate and silent at the tail: a CV's first pages carry
    the headline and the skills, which is all this needs.
    """
    if source.startswith(("http://", "https://")):
        text = _from_url(source, timeout, user_agent)
    else:
        path = Path(source).expanduser()
        if not path.is_file():
            raise ResumeError(f"no file at {path}. Pass a CV file or a public profile URL.")
        suffix = path.suffix.lower()
        if suffix == ".pdf":
            text = _from_pdf(path)
        elif suffix in {".docx", ".doc"}:
            if suffix == ".doc":
                raise ResumeError(
                    ".doc is the old binary Word format and cannot be read. "
                    "Save it as .docx or export a PDF."
                )
            text = _from_docx(path)
        elif suffix in TEXT_SUFFIXES or not suffix:
            text = path.read_text(encoding="utf-8", errors="replace")
        else:
            raise ResumeError(
                f"{suffix or 'that file'} is not a format this reads. "
                f"Supported: .pdf, .docx, {', '.join(sorted(TEXT_SUFFIXES))}, or a URL."
            )

    cleaned = re.sub(r"[ \t]+", " ", text).strip()
    if len(cleaned) < 120:
        raise ResumeError(
            "there is barely any text in that source — check it is the right file."
        )
    if len(cleaned) > MAX_SOURCE_CHARS:
        logger.info("Resume truncated from {} to {} chars", len(cleaned), MAX_SOURCE_CHARS)
        cleaned = cleaned[:MAX_SOURCE_CHARS]
    return cleaned


# --------------------------------------------------------------------------
# What the model returns
# --------------------------------------------------------------------------


class DraftSkill(BaseModel):
    """One capability, with the words a job advert would use for it."""

    key: str = Field(min_length=1, max_length=40)
    weight: int = Field(ge=1, le=10)
    aliases: list[str] = Field(min_length=1)

    @field_validator("key")
    @classmethod
    def snake_case(cls, value: str) -> str:
        return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_") or "skill"

    @field_validator("aliases")
    @classmethod
    def clean_aliases(cls, values: list[str]) -> list[str]:
        cleaned = [a.strip().lower() for a in values if a and a.strip()]
        if not cleaned:
            raise ValueError("a skill needs at least one alias to match on")
        return list(dict.fromkeys(cleaned))


class DraftProfile(BaseModel):
    """A search profile, as the model drafts it from a CV."""

    name: str = ""
    headline: str = ""
    location: str = ""
    search_terms: list[str] = Field(min_length=3)
    skills: list[DraftSkill] = Field(min_length=3)
    must_match_any: list[str] = Field(default_factory=list)
    title_blocklist: list[str] = Field(default_factory=list)

    @field_validator("search_terms", "title_blocklist")
    @classmethod
    def clean_list(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(v.strip() for v in values if v and v.strip()))

    def resolved_must_match(self) -> list[str]:
        """must_match_any, limited to skills that actually exist.

        A model that invents a gate key here would make `meets_floor` reject
        every posting, and the run would look like "no work exists".
        """
        known = {s.key for s in self.skills}
        kept = [k for k in dict.fromkeys(self.must_match_any) if k in known]
        if kept:
            return kept
        # Nothing usable: gate on the heaviest skills rather than on nothing,
        # which would let any contract through regardless of relevance.
        return [s.key for s in sorted(self.skills, key=lambda s: -s.weight)[:4]]


# --------------------------------------------------------------------------
# Building the profile
# --------------------------------------------------------------------------


def build_profile(client: LLMClient, prompt_file: Path, resume_text: str) -> DraftProfile:
    """One model call: a CV in, a search profile out."""
    prompt = render_prompt(prompt_file, resume_text=resume_text)
    draft = client.structured(prompt, DraftProfile)
    logger.info(
        "Drafted profile — {} terms, {} skills", len(draft.search_terms), len(draft.skills)
    )
    return draft


def _inherited_signals(template: Path) -> dict[str, Any]:
    """The parts of a profile that are about freelancing, not about a person.

    Long-term phrases, disqualifiers, locations and the score floor describe
    what a good contract looks like. Asking a model to regenerate them per CV
    would just produce a worse copy of a table that is already tuned.
    """
    try:
        raw = yaml.safe_load(template.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        raw = {}
    return {
        "long_term_signals": raw.get("long_term_signals", {}),
        "negative_signals": raw.get("negative_signals", {}),
        "locations": raw.get("locations", [""]),
        "min_score": raw.get("min_score", 45),
    }


HEADER = """\
# Search profile for {name}, generated by `lead-pipeline profile`.
#
# Source: {source}
#
# `src.gigs` reads this file. Edit it freely — it is the only thing that
# decides what scores well, and a human who knows the market will beat the
# first draft. The signal tables below are shared defaults about freelance
# contracts generally, not about this person.
"""


def to_yaml(draft: DraftProfile, source: str, template: Path = DEFAULT_PROFILE) -> str:
    """Render a drafted profile as the YAML `src.gigs` loads."""
    inherited = _inherited_signals(template)
    body: dict[str, Any] = {
        "name": draft.name,
        "headline": draft.headline,
        "location": draft.location,
        "search_terms": draft.search_terms,
        "skills": {
            s.key: {"weight": s.weight, "aliases": s.aliases} for s in draft.skills
        },
        "must_match_any": draft.resolved_must_match(),
        "long_term_signals": inherited["long_term_signals"],
        "negative_signals": inherited["negative_signals"],
        "title_blocklist": draft.title_blocklist,
        "locations": inherited["locations"],
        "min_score": inherited["min_score"],
    }
    rendered: str = yaml.safe_dump(body, sort_keys=False, allow_unicode=True, width=88)
    header = HEADER.format(name=draft.name or "an unnamed candidate", source=source)
    return f"{header}\n{rendered}"


def write_profile(draft: DraftProfile, source: str, destination: Path, template: Path) -> Profile:
    """Write the profile and load it straight back.

    Loading it back is the point: a file that `src.gigs` cannot parse is worse
    than no file, because the failure would surface later, inside a run that
    had already spent its requests.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(to_yaml(draft, source, template), encoding="utf-8")
    try:
        return load_profile(destination)
    except GigError as exc:
        raise ResumeError(
            f"the drafted profile was written to {destination} but does not load: {exc}"
        ) from None


def describe(profile: Profile) -> str:
    """A one-line sanity check for the human about to spend 300 requests."""
    top = ", ".join(s.key for s in sorted(profile.skills, key=lambda s: -s.weight)[:5])
    return (
        f"{profile.name or 'unnamed'} — {profile.headline or 'no headline'}; "
        f"{len(profile.search_terms)} search terms, {len(profile.skills)} skills (top: {top})"
    )


def preview(draft: DraftProfile) -> str:
    """The draft as compact JSON, for a log line or a --dry-run."""
    return json.dumps(draft.model_dump(), indent=2, ensure_ascii=False)
