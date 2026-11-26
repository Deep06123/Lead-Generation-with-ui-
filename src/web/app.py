"""FastAPI dashboard for the lead pipeline.

Server-rendered Jinja templates with HTMX polling — no Node toolchain, no build
step. This layer only presents: all lead processing happens in src/pipeline.py,
the same engine the CLI drives.

This application never sends email. It renders drafts and recipient addresses
for manual copy-paste, exactly as PROJECT_GUIDE.md describes.
"""

import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from loguru import logger

from src.llm import resolve_provider
from src.loader import inspect_table
from src.models import Lead, ProcessedLead
from src.pipeline import DEFAULT_FILE_TIMEOUT_MINUTES, load_thresholds, process_leads
from src.promptsets import (
    PROMPT_FILES,
    PromptError,
    PromptSet,
    create_set,
    delete_set,
    get_set,
    list_sets,
    save,
)
from src.reporter import (
    write_clean_csv,
    write_review,
    write_scored_csv,
    write_validation_report,
)
from src.settings import Settings
from src.validator import validate_rows
from src.web.runs import (
    RunRegistry,
    RunState,
    delete_run_folder,
    load_states,
    prunable,
    save_state,
)

ALLOWED_SUFFIXES = {".csv", ".xlsx", ".xls", ".xlsm"}
LEAD_SUFFIXES = ALLOWED_SUFFIXES
REPORT_SUFFIXES = {".csv", ".md"}
# Housekeeping files that keep the folders tracked in git — never deletable.
PROTECTED_NAMES = {".gitkeep", ".gitignore"}
HERE = Path(__file__).parent


@dataclass
class FileEntry:
    name: str
    size: str
    modified: str


@dataclass
class RunOptions:
    """The choices made on the upload form, shared by every file in a batch."""

    prompt_set: PromptSet
    timeout_minutes: int


def _folder_size(directory: Path) -> int:
    if not directory.is_dir():
        return 0
    return sum(p.stat().st_size for p in directory.rglob("*") if p.is_file())


def _human_size(count: int) -> str:
    if count < 1024:
        return f"{count} B"
    if count < 1024 * 1024:
        return f"{count / 1024:.0f} KB"
    return f"{count / 1024 / 1024:.1f} MB"


def list_files(directory: Path, suffixes: set[str]) -> list[FileEntry]:
    """List the data files sitting in a folder, newest first."""
    if not directory.is_dir():
        return []
    entries = [
        path
        for path in directory.iterdir()
        if path.is_file()
        and path.suffix.lower() in suffixes
        and path.name not in PROTECTED_NAMES
    ]
    entries.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [
        FileEntry(
            name=path.name,
            size=_human_size(path.stat().st_size),
            modified=datetime.fromtimestamp(path.stat().st_mtime).strftime("%d %b %H:%M"),
        )
        for path in entries
    ]


def safe_file(directory: Path, name: str) -> Path | None:
    """Resolve `name` to a real file directly inside `directory`, or None.

    Strips any path component so "../../etc/passwd" can never escape, and
    refuses the git housekeeping files.
    """
    leaf = Path(name).name
    if not leaf or leaf in PROTECTED_NAMES:
        return None
    candidate = (directory / leaf).resolve()
    if candidate.parent != directory.resolve() or not candidate.is_file():
        return None
    return candidate


def create_app(settings: Settings, concurrency: int = 8) -> FastAPI:
    app = FastAPI(title="Lead Pipeline", docs_url=None, redoc_url=None)
    queue = RunQueue()
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    registry = RunRegistry()
    uploads_dir = settings.resolve(Path("uploads"))
    uploads_dir.mkdir(parents=True, exist_ok=True)
    for past in load_states(uploads_dir):
        registry.restore(past)
    if registry.recent(limit=1):
        logger.info("Restored {} past run(s) from {}", len(registry.recent(999)), uploads_dir)
    input_dir = settings.resolve(Path("input"))
    output_dir = settings.resolve(settings.output_dir)
    prompts_dir = settings.resolve(settings.prompts_dir)
    icp_path = settings.resolve(settings.icp_file)
    high, medium = load_thresholds(icp_path)

    def render(name: str, request: Request, **context: Any) -> HTMLResponse:
        return templates.TemplateResponse(request, name, context)

    # -- pages ---------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, notice: str = "", error: str = "") -> HTMLResponse:
        return render(
            "index.html",
            request,
            runs=registry.recent(),
            high=high,
            medium=medium,
            has_api_key=settings.has_api_key,
            llm=settings.describe_llm(),
            key_env=resolve_provider(settings.llm_provider).key_env,
            input_files=list_files(input_dir, LEAD_SUFFIXES),
            output_files=list_files(output_dir, REPORT_SUFFIXES),
            prompt_sets=list_sets(prompts_dir, icp_path),
            default_timeout=DEFAULT_FILE_TIMEOUT_MINUTES,
            run_count=len(registry.all()),
            uploads_size=_human_size(_folder_size(uploads_dir)),
            notice=notice,
            error=error,
        )

    # -- input / output folder management ------------------------------

    @app.post("/input/run")
    def run_input_files(
        name: list[str] = Form(default=[]),
        prompt_set: str = Form("default"),
        timeout_minutes: int = Form(DEFAULT_FILE_TIMEOUT_MINUTES),
    ) -> Response:
        paths = [p for p in (safe_file(input_dir, n) for n in name) if p is not None]
        if not paths:
            return _home(error="Select at least one file from input/.")
        options = _read_options(prompt_set, timeout_minutes)
        started = [_start(p.name, p.read_bytes(), options) for p in paths]
        if len(started) == 1:
            return RedirectResponse(f"/runs/{started[0].id}", status_code=303)
        return _home(notice=f"Queued {len(started)} files from input/.")

    @app.post("/input/delete")
    def delete_input_file(name: str = Form(...)) -> Response:
        return _delete_from(input_dir, name, "input")

    @app.post("/output/delete")
    def delete_output_file(name: str = Form(...)) -> Response:
        return _delete_from(output_dir, name, "output")

    @app.get("/output/file/{name}")
    def output_file(name: str) -> Response:
        path = safe_file(output_dir, name)
        if path is None:
            return Response("Not found", status_code=404)
        media = "text/markdown" if path.suffix == ".md" else "text/csv"
        return Response(
            path.read_bytes(),
            media_type=media,
            headers={"Content-Disposition": f'attachment; filename="{path.name}"'},
        )

    def _redirect(path: str, **params: str) -> RedirectResponse:
        query = urlencode({k: v for k, v in params.items() if v})
        return RedirectResponse(f"{path}?{query}" if query else path, status_code=303)

    def _home(notice: str = "", error: str = "") -> RedirectResponse:
        return _redirect("/", notice=notice, error=error)

    def _delete_from(directory: Path, name: str, label: str) -> Response:
        path = safe_file(directory, name)
        if path is None:
            return _home(error=f"Cannot delete '{name}' — not a file in {label}/.")
        path.unlink()
        logger.info("Deleted {}/{}", label, path.name)
        return _home(notice=f"Deleted {label}/{path.name}")

    def _start(name: str, payload: bytes, options: RunOptions) -> RunState:
        """Stage a file under uploads/<run_id>/ and put it in the queue."""
        # Thresholds come from the chosen set's own ICP — a web-development run
        # must not be bucketed against the AI set's cutoffs.
        set_high, set_medium = load_thresholds(options.prompt_set.icp_file)
        run = registry.create(
            name,
            uploads_dir / name,
            set_high,
            set_medium,
            prompt_set_slug=options.prompt_set.slug,
            prompt_set_name=options.prompt_set.name,
            timeout_minutes=options.timeout_minutes,
        )
        destination = uploads_dir / run.id
        destination.mkdir(parents=True, exist_ok=True)
        run.upload_path = destination / name
        run.upload_path.write_bytes(payload)
        queue.submit(run, options.prompt_set)
        return run

    def _read_options(prompt_set_slug: str, timeout_minutes: int) -> RunOptions:
        return RunOptions(
            prompt_set=get_set(prompts_dir, icp_path, prompt_set_slug),
            timeout_minutes=max(1, min(timeout_minutes, 600)),
        )

    @app.post("/runs")
    async def create_run(
        files: list[UploadFile] = File(default=[]),
        prompt_set: str = Form("default"),
        timeout_minutes: int = Form(DEFAULT_FILE_TIMEOUT_MINUTES),
    ) -> Response:
        uploads = [f for f in files if f.filename]
        if not uploads:
            return _home(error="Choose at least one CSV or Excel file.")

        options = _read_options(prompt_set, timeout_minutes)
        started: list[RunState] = []
        rejected: list[str] = []
        for upload in uploads:
            name = Path(upload.filename or "upload.csv").name
            if Path(name).suffix.lower() not in ALLOWED_SUFFIXES:
                rejected.append(name)
                continue
            started.append(_start(name, await upload.read(), options))

        if not started:
            return _home(error=f"Unsupported file type: {', '.join(rejected)}.")
        note = f" Skipped {', '.join(rejected)}." if rejected else ""
        if len(started) == 1:
            return RedirectResponse(f"/runs/{started[0].id}", status_code=303)
        return _home(notice=f"Queued {len(started)} files.{note}")

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_page(request: Request, run_id: str) -> HTMLResponse:
        run = registry.get(run_id)
        if run is None:
            return render("not_found.html", request, run_id=run_id)
        return render("run.html", request, run=run)

    @app.get("/runs/{run_id}/cards", response_class=HTMLResponse)
    def run_cards(request: Request, run_id: str) -> HTMLResponse:
        run = registry.get(run_id)
        if run is None:
            return HTMLResponse("", status_code=404)
        return render("_cards.html", request, run=run)

    @app.get("/runs/{run_id}/rows", response_class=HTMLResponse)
    def run_rows(request: Request, run_id: str) -> HTMLResponse:
        run = registry.get(run_id)
        if run is None:
            return HTMLResponse("", status_code=404)
        return render("_rows.html", request, run=run)

    @app.get("/runs/{run_id}/leads/{index}", response_class=HTMLResponse)
    def lead_detail(request: Request, run_id: str, index: int) -> HTMLResponse:
        run = registry.get(run_id)
        row = run.row(index) if run else None
        if run is None or row is None:
            return HTMLResponse("<p class='err'>Lead not found.</p>", status_code=404)
        return render("_detail.html", request, run=run, row=row)

    @app.post("/runs/{run_id}/leads/{index}/email", response_class=HTMLResponse)
    def save_lead_email(
        request: Request,
        run_id: str,
        index: int,
        subject: str = Form(""),
        body: str = Form(""),
    ) -> HTMLResponse:
        run = registry.get(run_id)
        if run is None:
            return HTMLResponse("<p class='err'>Run not found.</p>", status_code=404)
        row = run.update_email(index, subject, body)
        if row is None:
            return HTMLResponse("<p class='err'>Lead not found.</p>", status_code=404)
        _write_reports(run)
        save_state(run)
        logger.info("Edited email for {} in run {}", row.company, run.id)
        return render("_detail.html", request, run=run, row=row, saved=True)

    @app.get("/runs/{run_id}/download/{name}")
    def download(run_id: str, name: str) -> Response:
        run = registry.get(run_id)
        if run is None or name not in {
            "clean.csv",
            "validation.csv",
            "scored.csv",
            "review.md",
        }:
            return Response("Not found", status_code=404)
        path = run.upload_path.parent / name
        if not path.exists():
            return Response("Report not ready yet", status_code=404)
        media = "text/markdown" if name.endswith(".md") else "text/csv"
        return Response(
            path.read_bytes(),
            media_type=media,
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )

    # -- housekeeping ---------------------------------------------------

    @app.post("/runs/{run_id}/delete")
    def delete_run(run_id: str) -> Response:
        run = registry.get(run_id)
        if run is None:
            return _home(error="No such run.")
        if run.is_running or run.status == "queued":
            return _home(error=f"{run.filename} is still running. Let it finish first.")
        if not delete_run_folder(uploads_dir, run_id):
            return _home(error="Could not delete that run folder.")
        registry.remove(run_id)
        return _home(notice=f"Deleted the run for {run.filename}.")

    @app.post("/runs/cleanup")
    def cleanup_runs(
        older_than_days: int = Form(0),
        keep_last: int = Form(0),
        confirm: str = Form(""),
    ) -> Response:
        doomed = prunable(
            registry.all(),
            older_than_days=older_than_days or None,
            keep_last=keep_last or None,
        )
        if not doomed:
            return _home(notice="Nothing to clean up — no run matched those rules.")

        if confirm != "yes":
            names = ", ".join(r.filename for r in doomed[:4])
            more = f" and {len(doomed) - 4} more" if len(doomed) > 4 else ""
            return _home(
                error=(
                    f"{len(doomed)} run(s) would be deleted ({names}{more}). "
                    "Tick the confirm box to go ahead."
                )
            )

        removed = 0
        for run in doomed:
            if delete_run_folder(uploads_dir, run.id):
                registry.remove(run.id)
                removed += 1
        return _home(notice=f"Deleted {removed} old run(s).")

    @app.get("/usage", response_class=HTMLResponse)
    def usage_badge(request: Request) -> HTMLResponse:
        total_in, total_out, calls = registry.totals()
        return render(
            "_usage.html",
            request,
            input_tokens=total_in,
            output_tokens=total_out,
            calls=calls,
            model=settings.model_name,
        )

    # -- prompt sets ----------------------------------------------------

    @app.get("/prompts", response_class=HTMLResponse)
    def prompts_page(request: Request, notice: str = "", error: str = "") -> HTMLResponse:
        return render(
            "prompts.html",
            request,
            sets=list_sets(prompts_dir, icp_path),
            notice=notice,
            error=error,
        )

    @app.post("/prompts")
    def create_prompt_set(name: str = Form(""), copy_from: str = Form("default")) -> Response:
        try:
            created = create_set(prompts_dir, icp_path, name, copy_from)
        except PromptError as exc:
            return _redirect("/prompts", error=str(exc))
        logger.info("Created prompt set {}", created.slug)
        return RedirectResponse(f"/prompts/{created.slug}", status_code=303)

    @app.get("/prompts/{slug}", response_class=HTMLResponse)
    def edit_prompt_set(
        request: Request, slug: str, notice: str = "", error: str = "", tab: str = "summary"
    ) -> HTMLResponse:
        active = get_set(prompts_dir, icp_path, slug)
        if active.slug != slug:
            return render("not_found.html", request, run_id=slug)
        files = {which: active.read(which) for which in (*PROMPT_FILES, "icp")}
        return render(
            "prompt_edit.html",
            request,
            set=active,
            files=files,
            tab=tab if tab in files else "summary",
            notice=notice,
            error=error,
        )

    @app.post("/prompts/{slug}/save")
    def save_prompt_file(slug: str, which: str = Form(...), text: str = Form("")) -> Response:
        active = get_set(prompts_dir, icp_path, slug)
        if active.slug != slug or which not in (*PROMPT_FILES, "icp"):
            return _redirect("/prompts", error="No such prompt file.")
        try:
            save(active, which, text)
        except PromptError as exc:
            return _redirect(f"/prompts/{slug}", error=str(exc), tab=which)
        logger.info("Saved {}.{} ", slug, which)
        return _redirect(f"/prompts/{slug}", notice=f"Saved {which}.", tab=which)

    @app.post("/prompts/{slug}/delete")
    def remove_prompt_set(slug: str) -> Response:
        try:
            delete_set(prompts_dir, slug)
        except PromptError as exc:
            return _redirect("/prompts", error=str(exc))
        logger.info("Deleted prompt set {}", slug)
        return _redirect("/prompts", notice=f"Deleted prompt set '{slug}'.")

    # -- background worker ---------------------------------------------

    def _write_reports(run: RunState) -> None:
        """Rewrite scored.csv and review.md from the run's current state.

        Called after an edit as well as at the end of a run, so the files you
        download always carry the wording you approved, not the first draft.
        """
        results = run.results
        for target in (run.upload_path.parent, settings.resolve(settings.output_dir)):
            write_scored_csv(results, target / "scored.csv")
            write_review(results, target / "review.md")

    def _execute(run: RunState, prompt_set: PromptSet) -> None:
        try:
            run.status = "validating"
            info = inspect_table(run.upload_path)
            run.source_note = info.describe()
            logger.info("Read {} as {}", run.filename, run.source_note)
            validation = validate_rows(info.rows)
            run.seed(validation, total_rows=len(info.rows))

            out = run.upload_path.parent
            write_clean_csv(validation, out / "clean.csv")
            write_validation_report(validation, out / "validation.csv")

            if not validation.leads:
                run.status = "complete"
                save_state(run)
                return

            if not settings.has_api_key:
                key_env = resolve_provider(settings.llm_provider).key_env
                run.status = "error"
                run.error = f"{key_env} is not set, so leads cannot be scored."
                save_state(run)
                return

            def on_event(kind: str, lead: Lead, payload: object) -> None:
                if kind == "done" and isinstance(payload, ProcessedLead):
                    run.record(lead, payload)
                elif kind == "usage" and isinstance(payload, tuple):
                    run.record_usage(*payload)

            process_leads(
                validation.leads,
                settings,
                include_score=True,
                include_email=True,
                concurrency=concurrency,
                on_event=on_event,
                prompt_set=prompt_set,
                timeout_seconds=run.timeout_minutes * 60,
            )

            # Mirrors into output/ too, so the CLI and dashboard stay interchangeable.
            _write_reports(run)
            run.timed_out = run.skipped > 0
            run.status = "complete"
            save_state(run)
            logger.success(
                "Run {} complete: {} leads ({} skipped on timeout)",
                run.id,
                len(run.results),
                run.skipped,
            )
        except Exception as exc:
            run.status = "error"
            run.error = f"{type(exc).__name__}: {exc}"
            save_state(run)
            logger.exception("Run {} failed: {}", run.id, exc)

    queue.bind(_execute)
    return app


class RunQueue:
    """Runs files one at a time.

    Several files launched together would multiply concurrency by the number
    of files and trip provider rate limits, so they wait their turn instead.
    """

    def __init__(self) -> None:
        self._pending: deque[tuple[RunState, PromptSet]] = deque()
        self._lock = threading.Lock()
        self._worker: Callable[[RunState, PromptSet], None] | None = None
        self._thread: threading.Thread | None = None

    def bind(self, worker: Callable[[RunState, PromptSet], None]) -> None:
        self._worker = worker

    def submit(self, run: RunState, prompt_set: PromptSet) -> None:
        with self._lock:
            self._pending.append((run, prompt_set))
            self._renumber()
            idle = self._thread is None or not self._thread.is_alive()
            if idle:
                self._thread = threading.Thread(target=self._drain, daemon=True)
                thread = self._thread
        if idle:
            thread.start()

    def _renumber(self) -> None:
        for position, (run, _) in enumerate(self._pending, start=1):
            run.queue_position = position

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._pending:
                    self._thread = None
                    return
                run, prompt_set = self._pending.popleft()
                self._renumber()
            run.queue_position = 0
            if self._worker is None:
                continue
            try:
                self._worker(run, prompt_set)
            except Exception as exc:
                # One bad file must never strand the ones queued behind it.
                run.status = "error"
                run.error = f"{type(exc).__name__}: {exc}"
                logger.exception("Queued run {} failed: {}", run.id, exc)
