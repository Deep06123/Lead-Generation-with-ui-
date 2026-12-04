"""Leads you kept, across runs.

A run is a batch: you look through it once and most of it is noise. The few
worth acting on need somewhere to live that outlasts the run page, so this
is a shortlist — one JSON file beside the uploads, in the same spirit as
`run.json` and for the same reason (PROJECT_GUIDE.md §1: no database).

What is stored is a **snapshot**, not a pointer. A saved lead keeps the
company, score and email as they were when you kept them, so deleting the
run it came from empties the folder but not the shortlist. The run id is
kept too, but only to link back when that run still exists.

Nothing here sends anything. A saved lead is a note to yourself.
"""

from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:  # pragma: no cover - import cycle at runtime, types only
    from src.web.runs import LeadRow, RunState

SAVED_FILE = "saved.json"
SAVED_VERSION = 1


@dataclass
class SavedLead:
    """One kept lead, as it was when it was kept."""

    key: str
    run_id: str
    index: int
    company: str
    website: str = ""
    email: str = ""
    score: int | None = None
    priority: str = ""
    bucket: str = "pending"
    subject: str = ""
    body: str = ""
    unverified_email: bool = False
    # Which list it came out of, so a shortlist of forty still makes sense.
    from_file: str = ""
    saved_at: str = ""

    @property
    def has_email(self) -> bool:
        return bool(self.subject or self.body)

    @property
    def saved_on(self) -> str:
        try:
            return datetime.fromisoformat(self.saved_at).strftime("%d %b %H:%M")
        except ValueError:
            return ""


def key_for(run_id: str, index: int) -> str:
    return f"{run_id}:{index}"


@dataclass
class SavedStore:
    """The shortlist. Thread-safe, and written through on every change."""

    path: Path
    _leads: dict[str, SavedLead] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._leads)

    def all(self) -> list[SavedLead]:
        """Newest first — the last thing you kept is the thing you are on."""
        with self._lock:
            return sorted(self._leads.values(), key=lambda s: s.saved_at, reverse=True)

    def has(self, run_id: str, index: int) -> bool:
        with self._lock:
            return key_for(run_id, index) in self._leads

    def saved_keys(self) -> set[str]:
        """Every key at once, so a grid of 60 cards is one lookup not sixty."""
        with self._lock:
            return set(self._leads)

    def add(self, run: RunState, row: LeadRow) -> SavedLead:
        lead = SavedLead(
            key=key_for(run.id, row.index),
            run_id=run.id,
            index=row.index,
            company=row.company,
            website=row.website,
            email=row.email,
            score=row.score,
            priority=row.priority or "",
            bucket=row.bucket,
            subject=row.subject,
            body=row.body,
            unverified_email=row.unverified_email,
            from_file=run.filename,
            saved_at=datetime.now().isoformat(timespec="seconds"),
        )
        with self._lock:
            self._leads[lead.key] = lead
        self._write()
        logger.info("Saved lead {} from run {}", lead.company, run.id)
        return lead

    def remove(self, key: str) -> SavedLead | None:
        with self._lock:
            lead = self._leads.pop(key, None)
        if lead is not None:
            self._write()
            logger.info("Removed saved lead {}", lead.company)
        return lead

    def clear(self) -> int:
        with self._lock:
            count = len(self._leads)
            self._leads.clear()
        self._write()
        return count

    # -- persistence -------------------------------------------------------

    def _write(self) -> None:
        with self._lock:
            payload = {
                "version": SAVED_VERSION,
                "leads": [asdict(lead) for lead in self._leads.values()],
            }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Write-and-rename: a crash mid-write must not lose the shortlist.
            temp = self.path.with_suffix(".tmp")
            temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            temp.replace(self.path)
        except OSError as exc:
            logger.warning("Could not write {}: {}", self.path, exc)

    def load(self) -> None:
        """Read the shortlist back. A corrupt file is logged, not fatal."""
        if not self.path.is_file():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Could not read {}: {}", self.path, exc)
            return

        known = {f.name for f in SavedLead.__dataclass_fields__.values()}
        leads: dict[str, SavedLead] = {}
        for item in payload.get("leads", []):
            if not isinstance(item, dict) or not item.get("key"):
                continue
            # Ignore fields a newer version wrote; keep what this one knows.
            fields: dict[str, Any] = {k: v for k, v in item.items() if k in known}
            try:
                lead = SavedLead(**fields)
            except TypeError:
                continue
            leads[lead.key] = lead

        with self._lock:
            self._leads = leads
        if leads:
            logger.info("Restored {} saved lead(s) from {}", len(leads), self.path)


def load_saved(uploads_dir: Path) -> SavedStore:
    store = SavedStore(path=uploads_dir / SAVED_FILE)
    store.load()
    return store
