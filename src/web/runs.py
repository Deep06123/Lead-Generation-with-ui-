"""Registry of dashboard runs.

Runs live in memory while the server is up and are mirrored to a `run.json`
beside each uploaded file, so restarting the dashboard does not lose the run
list, the scores or your email edits. That file is the whole persistence layer
— there is no database, matching the project's design (PROJECT_GUIDE.md §1).
"""

import json
import shutil
import threading
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from loguru import logger

from src.models import WORD_LIMIT, Lead, ProcessedLead, ValidationResult
from src.pipeline import TIMEOUT_MESSAGE

STATE_FILE = "run.json"
STATE_VERSION = 1

# A lead whose email address we invented from its domain rather than read from
# the export. Never let these look like confirmed contacts.
SYNTHESIZED_PREFIX = "contact@"


@dataclass
class LeadRow:
    """One lead as the dashboard shows it: a score button plus its detail panel."""

    company: str
    email: str
    website: str
    contact_name: str
    title: str
    # Often the only way to reach a directory lead, which has no address.
    phone: str = ""
    index: int = 0
    score: int | None = None
    priority: str | None = None
    reason: str = ""
    summary: str = ""
    industry: str = ""
    business_focus: str = ""
    opportunities: str = ""
    subject: str = ""
    body: str = ""
    word_count: int = 0
    over_limit: bool = False
    bucket: str = "pending"  # ready | review | skip | failed | skipped | pending
    error: str = ""
    unverified_email: bool = False
    edited: bool = False

    @property
    def has_email(self) -> bool:
        return bool(self.subject or self.body)


@dataclass
class RunState:
    id: str
    filename: str
    upload_path: Path
    created_at: str = ""
    status: str = "queued"  # queued | scraping | validating | processing | complete | error
    source_note: str = ""
    # Set when the run's file comes from a job-board scrape rather than an
    # upload. Shown on the run page so a list's provenance is never guesswork.
    scrape_note: str = ""
    # Which kind of fetch is running: "jobs" for job boards, "directory" for a
    # business search. Only drives the wording of the progress line.
    scrape_kind: str = "jobs"
    prompt_set_slug: str = "default"
    prompt_set_name: str = ""
    timeout_minutes: int = 30
    timed_out: bool = False
    queue_position: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    llm_calls: int = 0
    total_rows: int = 0
    valid: int = 0
    invalid: int = 0
    duplicates: int = 0
    processed: int = 0
    high_threshold: int = 75
    medium_threshold: int = 50
    error: str = ""
    # Why rows were dropped, commonest first: [(reason, count), ...]. Without
    # this the dashboard says "43 invalid" and you must open validation.csv to
    # learn that no row carried a website.
    skipped_reasons: list[tuple[str, int]] = field(default_factory=list)
    # One line per source that failed or changed the search, for the run page.
    source_problems: list[str] = field(default_factory=list)
    rows: list[LeadRow] = field(default_factory=list)
    # Parallel to `rows`, so a lead's detail panel and its ProcessedLead always
    # agree on index — edits made in the UI have to reach the written reports.
    slots: list[ProcessedLead | None] = field(default_factory=list)
    _index: dict[str, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def results(self) -> list[ProcessedLead]:
        return [item for item in self.slots if item is not None]

    # -- counters shown on the cards ------------------------------------

    @property
    def ready(self) -> int:
        return sum(row.bucket == "ready" for row in self.rows)

    @property
    def review(self) -> int:
        return sum(row.bucket == "review" for row in self.rows)

    @property
    def skip(self) -> int:
        return sum(row.bucket == "skip" for row in self.rows)

    @property
    def failed(self) -> int:
        return sum(row.bucket == "failed" for row in self.rows)

    @property
    def skipped(self) -> int:
        return sum(row.bucket == "skipped" for row in self.rows)

    @property
    def percent(self) -> int:
        if not self.valid:
            return 0
        return min(100, round(self.processed / self.valid * 100))

    @property
    def is_waiting(self) -> bool:
        """Busy, but with no count to show progress against yet.

        Scraping has no total until the fetch returns, so `percent` is stuck at
        0 and a plain bar looks like a stalled run. The UI animates instead.
        """
        if self.status in {"queued", "scraping", "validating"}:
            return True
        return self.status == "processing" and not self.valid

    @property
    def is_done(self) -> bool:
        return self.status in {"complete", "error"}

    @property
    def is_running(self) -> bool:
        return self.status in {"scraping", "validating", "processing"}

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    # -- mutation -------------------------------------------------------

    def seed(self, validation: ValidationResult, total_rows: int) -> None:
        with self._lock:
            self.total_rows = total_rows
            self.valid = len(validation.leads)
            self.invalid = len(validation.issues)
            self.duplicates = validation.duplicates_removed
            self.skipped_reasons = Counter(
                issue.reason for issue in validation.issues
            ).most_common()
            self.rows = [_blank_row(lead, i) for i, lead in enumerate(validation.leads)]
            self.slots = [None] * len(validation.leads)
            self._index = {
                _lead_key(lead.company, lead.email): i
                for i, lead in enumerate(validation.leads)
            }
            self.status = "processing"

    def record(self, lead: Lead, item: ProcessedLead) -> None:
        with self._lock:
            position = self._index.get(_lead_key(lead.company, lead.email))
            if position is None:
                return
            self.rows[position] = _row_from(
                item, position, self.high_threshold, self.medium_threshold
            )
            self.slots[position] = item
            self.processed += 1

    # -- persistence ----------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Everything needed to rebuild this run after a restart.

        Built field by field rather than with asdict(): the lock is not
        serialisable, and `results` are Pydantic models, not dataclasses.
        """
        with self._lock:
            return {
                "version": STATE_VERSION,
                "id": self.id,
                "filename": self.filename,
                "created_at": self.created_at,
                "source_note": self.source_note,
                "scrape_note": self.scrape_note,
                "scrape_kind": self.scrape_kind,
                "status": self.status,
                "prompt_set_slug": self.prompt_set_slug,
                "prompt_set_name": self.prompt_set_name,
                "timeout_minutes": self.timeout_minutes,
                "timed_out": self.timed_out,
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "llm_calls": self.llm_calls,
                "total_rows": self.total_rows,
                "valid": self.valid,
                "invalid": self.invalid,
                "duplicates": self.duplicates,
                "processed": self.processed,
                "high_threshold": self.high_threshold,
                "medium_threshold": self.medium_threshold,
                "error": self.error,
                "skipped_reasons": [list(pair) for pair in self.skipped_reasons],
                "source_problems": list(self.source_problems),
                "rows": [asdict(row) for row in self.rows],
                "slots": [
                    None if item is None else item.model_dump(mode="json")
                    for item in self.slots
                ],
            }

    @classmethod
    def from_dict(cls, data: dict[str, Any], upload_path: Path) -> "RunState":
        run = cls(
            id=str(data["id"]),
            filename=str(data.get("filename", "")),
            upload_path=upload_path,
            created_at=str(data.get("created_at", "")),
            source_note=str(data.get("source_note", "")),
            scrape_note=str(data.get("scrape_note", "")),
            scrape_kind=str(data.get("scrape_kind", "jobs")),
            prompt_set_slug=str(data.get("prompt_set_slug", "default")),
            prompt_set_name=str(data.get("prompt_set_name", "")),
            timeout_minutes=int(data.get("timeout_minutes", 30)),
            timed_out=bool(data.get("timed_out", False)),
            input_tokens=int(data.get("input_tokens", 0)),
            output_tokens=int(data.get("output_tokens", 0)),
            llm_calls=int(data.get("llm_calls", 0)),
            total_rows=int(data.get("total_rows", 0)),
            valid=int(data.get("valid", 0)),
            invalid=int(data.get("invalid", 0)),
            duplicates=int(data.get("duplicates", 0)),
            processed=int(data.get("processed", 0)),
            high_threshold=int(data.get("high_threshold", 75)),
            medium_threshold=int(data.get("medium_threshold", 50)),
            error=str(data.get("error", "")),
        )
        run.source_problems = [str(line) for line in data.get("source_problems", [])]
        run.skipped_reasons = [
            (str(reason), int(count)) for reason, count in data.get("skipped_reasons", [])
        ]
        run.rows = [LeadRow(**row) for row in data.get("rows", [])]
        run.slots = [
            None if item is None else ProcessedLead.model_validate(item)
            for item in data.get("slots", [])
        ]
        run._index = {_lead_key(row.company, row.email): i for i, row in enumerate(run.rows)}

        status = str(data.get("status", "complete"))
        if status in {"queued", "scraping", "validating", "processing"}:
            # The server died mid-run. Nothing is processing now, so saying
            # "running" would be a lie the UI never recovers from.
            run.status = "error"
            run.error = run.error or "Interrupted — the server stopped while this run was going."
        else:
            run.status = status
        return run

    def record_usage(self, input_tokens: int, output_tokens: int, calls: int) -> None:
        """Store the client's running totals (absolute, not a delta)."""
        with self._lock:
            self.input_tokens = input_tokens
            self.output_tokens = output_tokens
            self.llm_calls = calls

    def row(self, index: int) -> LeadRow | None:
        with self._lock:
            if 0 <= index < len(self.rows):
                return self.rows[index]
            return None

    def update_email(self, index: int, subject: str, body: str) -> LeadRow | None:
        """Apply a hand-edited email, to both the UI row and the written reports."""
        with self._lock:
            if not (0 <= index < len(self.rows)):
                return None
            row = self.rows[index]
            row.subject = subject.strip()
            row.body = body.strip()
            row.word_count = len(row.body.split())
            row.over_limit = row.word_count > WORD_LIMIT
            row.edited = True

            item = self.slots[index]
            if item is not None and item.email is not None:
                # Keep the whole body in `body`; opening/cta are a drafting aid,
                # and a person editing free text shouldn't have to respect them.
                item.email = item.email.model_copy(
                    update={"subject": row.subject, "opening": "", "body": row.body, "cta": ""}
                )
            return row


def _text(value: object) -> str:
    """An absent optional renders as "" rather than the string "None"."""
    return str(value) if value else ""


def _lead_key(company: str, email: object) -> str:
    """Identify one lead within a run, for matching a result to its row.

    The address alone will not do: directory listings usually carry no email,
    so every one of them would key on "" and the results would all land in a
    single row while the rest span for ever. Validation already guarantees
    company names are unique within a run.
    """
    return f"{company.casefold()}\x00{_text(email)}"


def _is_synthesized(lead: Lead) -> bool:
    """True when loader._derive_email_from_website() invented this address."""
    return _text(lead.email).lower().startswith(SYNTHESIZED_PREFIX)


def _blank_row(lead: Lead, index: int = 0) -> LeadRow:
    return LeadRow(
        company=lead.company,
        email=_text(lead.email),
        website=_text(lead.website),
        contact_name=lead.contact_name,
        title=lead.title,
        phone=lead.phone,
        index=index,
        unverified_email=_is_synthesized(lead),
    )


def _row_from(item: ProcessedLead, index: int, high: int, medium: int) -> LeadRow:
    row = _blank_row(item.lead, index)

    if item.error:
        row.bucket = "skipped" if item.error == TIMEOUT_MESSAGE else "failed"
        row.error = item.error
        return row

    if item.summary:
        row.summary = item.summary.summary
        row.industry = item.summary.industry or ""
        row.business_focus = item.summary.business_focus or ""
        row.opportunities = ", ".join(item.summary.opportunities)

    if item.score:
        row.score = item.score.score
        row.priority = item.score.priority.value
        row.reason = item.score.reason
        if item.score.score >= high:
            row.bucket = "ready"
        elif item.score.score >= medium:
            row.bucket = "review"
        else:
            row.bucket = "skip"
    else:
        row.bucket = "review"

    if item.email:
        row.subject = item.email.subject
        row.body = item.email.full_text
        row.word_count = item.email.word_count
        row.over_limit = item.email.over_limit
        if row.over_limit and row.bucket == "ready":
            # Over-length drafts always need a human pass before sending.
            row.bucket = "review"

    return row


class RunRegistry:
    def __init__(self) -> None:
        self._runs: dict[str, RunState] = {}
        self._lock = threading.Lock()

    def create(
        self,
        filename: str,
        upload_path: Path,
        high: int,
        medium: int,
        prompt_set_slug: str = "default",
        prompt_set_name: str = "",
        timeout_minutes: int = 30,
    ) -> RunState:
        run = RunState(
            id=uuid.uuid4().hex[:12],
            filename=filename,
            upload_path=upload_path,
            created_at=datetime.now().isoformat(timespec="seconds"),
            high_threshold=high,
            medium_threshold=medium,
            prompt_set_slug=prompt_set_slug,
            prompt_set_name=prompt_set_name,
            timeout_minutes=timeout_minutes,
        )
        with self._lock:
            self._runs[run.id] = run
        return run

    def get(self, run_id: str) -> RunState | None:
        with self._lock:
            return self._runs.get(run_id)

    def recent(self, limit: int = 10) -> list[RunState]:
        with self._lock:
            return list(self._runs.values())[-limit:][::-1]

    def restore(self, run: RunState) -> None:
        with self._lock:
            self._runs[run.id] = run

    def all(self) -> list[RunState]:
        """Every run, oldest first."""
        with self._lock:
            return list(self._runs.values())

    def remove(self, run_id: str) -> RunState | None:
        with self._lock:
            return self._runs.pop(run_id, None)

    def totals(self) -> tuple[int, int, int]:
        """Tokens across every run since the server started."""
        with self._lock:
            runs = list(self._runs.values())
        return (
            sum(r.input_tokens for r in runs),
            sum(r.output_tokens for r in runs),
            sum(r.llm_calls for r in runs),
        )


# --------------------------------------------------------------------------
# Disk persistence
# --------------------------------------------------------------------------


def save_state(run: RunState) -> None:
    """Write run.json beside the uploaded file. Never raises."""
    try:
        target = run.upload_path.parent / STATE_FILE
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(run.to_dict(), indent=1), encoding="utf-8")
        tmp.replace(target)  # atomic, so a crash mid-write can't corrupt it
    except Exception as exc:  # pragma: no cover - disk problems only
        logger.warning("Could not save run {}: {}", run.id, exc)


def delete_run_folder(uploads_dir: Path, run_id: str) -> bool:
    """Remove one run's folder. Returns False rather than escaping uploads/."""
    leaf = Path(run_id).name
    if not leaf:
        return False
    target = (uploads_dir / leaf).resolve()
    if target.parent != uploads_dir.resolve() or not target.is_dir():
        return False
    shutil.rmtree(target)
    logger.info("Deleted run folder {}", leaf)
    return True


def orphan_folders(uploads_dir: Path, older_than_days: int | None = None) -> list[Path]:
    """Run folders with no readable run.json.

    Left behind by runs that predate state saving, or whose state file was
    lost. Nothing in the dashboard can see them, so they would otherwise sit
    on disk holding prospect data forever.
    """
    if not uploads_dir.is_dir():
        return []

    cutoff = (
        datetime.now() - timedelta(days=older_than_days) if older_than_days is not None else None
    )
    found: list[Path] = []
    for folder in sorted(uploads_dir.iterdir()):
        if not folder.is_dir() or (folder / STATE_FILE).is_file():
            continue
        if cutoff is not None:
            modified = datetime.fromtimestamp(folder.stat().st_mtime)
            if modified >= cutoff:
                continue
        found.append(folder)
    return found


def prunable(
    runs: list[RunState],
    *,
    older_than_days: int | None = None,
    keep_last: int | None = None,
) -> list[RunState]:
    """Which runs a cleanup would remove, newest-last ordering assumed.

    Both filters are opt-in and combine with OR: a run goes if it is too old
    OR falls outside the newest `keep_last`. A run still in flight is never
    offered for deletion.
    """
    candidates = [r for r in runs if not r.is_running and r.status != "queued"]
    doomed: dict[str, RunState] = {}

    if older_than_days is not None:
        cutoff = datetime.now() - timedelta(days=older_than_days)
        for run in candidates:
            try:
                created = datetime.fromisoformat(run.created_at)
            except ValueError:
                continue  # undated runs are never auto-removed
            if created < cutoff:
                doomed[run.id] = run

    if keep_last is not None and len(candidates) > keep_last:
        for run in candidates[: len(candidates) - keep_last]:
            doomed[run.id] = run

    return list(doomed.values())


def load_states(uploads_dir: Path) -> list[RunState]:
    """Rebuild past runs from uploads/*/run.json, oldest first."""
    if not uploads_dir.is_dir():
        return []

    restored: list[RunState] = []
    for state_file in uploads_dir.glob(f"*/{STATE_FILE}"):
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
            if int(data.get("version", 0)) != STATE_VERSION:
                continue
            source = next(
                (
                    p
                    for p in state_file.parent.iterdir()
                    if p.is_file() and p.name not in {STATE_FILE, "clean.csv",
                                                      "validation.csv", "scored.csv",
                                                      "review.md"}
                ),
                state_file.parent / str(data.get("filename", "upload.csv")),
            )
            restored.append(RunState.from_dict(data, source))
        except Exception as exc:
            logger.warning("Skipping unreadable run state {}: {}", state_file, exc)

    restored.sort(key=lambda r: r.created_at)
    return restored
