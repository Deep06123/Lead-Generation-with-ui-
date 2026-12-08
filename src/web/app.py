"""FastAPI dashboard for the lead pipeline.

Server-rendered Jinja templates with HTMX polling — no Node toolchain, no build
step. This layer only presents: all lead processing happens in src/pipeline.py,
the same engine the CLI drives.

This application never sends email. It renders drafts and recipient addresses
for manual copy-paste, exactly as PROJECT_GUIDE.md describes.
"""

import csv
import io
import re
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

from src import scraperbin
from src.directory import (
    MAX_RESULTS,
    DirectoryError,
    DirectorySpec,
    needs_query,
    parse_sources,
)
from src.directory import available as available_sources
from src.directory import filename_for as directory_filename
from src.directory import find as find_businesses
from src.gigs import DEFAULT_PROFILE, GigError, load_profile, spec_from_profile
from src.jobs import (
    ALL_BOARDS,
    DEFAULT_BOARDS,
    ScrapeError,
    ScrapeSpec,
    filename_for,
    parse_proxies,
    spec_from_form,
)
from src.jobs import scrape as scrape_boards
from src.llm import resolve_provider
from src.loader import inspect_table, read_table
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
from src.scraperbin import ScraperBinaryError
from src.settings import Settings
from src.sources.mca import is_register_file as looks_like_register_file
from src.validator import validate_rows
from src.web.gigruns import (
    PROFILE_DIR,
    GigJobs,
    estimate_requests,
    find_profile,
    list_profiles,
    validate_yaml,
)
from src.web.gigruns import spec_from_form as gig_spec_from_form
from src.web.runs import (
    RunRegistry,
    RunState,
    delete_run_folder,
    load_states,
    prunable,
    save_state,
)
from src.web.saved import key_for as saved_key
from src.web.saved import load_saved

# What a run does before it validates anything: scrape job boards, search
# business directories, or nothing at all when the file is already on disk.
Plan = ScrapeSpec | DirectorySpec | None

ALLOWED_SUFFIXES = {".csv", ".xlsx", ".xls", ".xlsm"}
LEAD_SUFFIXES = ALLOWED_SUFFIXES
REPORT_SUFFIXES = {".csv", ".md"}
# What an MCA bulk download can arrive as.
REGISTER_SUFFIXES = {".csv", ".xlsx", ".xls", ".xlsm", ".zip"}
# Rows shown in a file preview. Enough to see the shape, not enough to hang the page.
PREVIEW_ROWS = 25
EXCEL_MEDIA = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MEDIA_TYPES = {
    ".csv": "text/csv",
    ".md": "text/markdown",
    ".xlsx": EXCEL_MEDIA,
    ".xlsm": EXCEL_MEDIA,
    ".xls": "application/vnd.ms-excel",
}
# Housekeeping files that keep the folders tracked in git — never deletable.
PROTECTED_NAMES = {".gitkeep", ".gitignore"}
# The shortlist export. Same shape as a run's clean.csv where the columns
# overlap, plus where each lead came from.
SAVED_CSV_COLUMNS = (
    "company",
    "website",
    "email",
    "score",
    "priority",
    "subject",
    "body",
    "from_file",
    "saved_at",
)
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


def _profile_stem(source: str) -> str:
    """A filename for the profile built from `source`.

    Derived from the CV's own name or the URL's last path segment, so three
    generated profiles are told apart by something more useful than a number.
    """
    tail = source.rstrip("/").rpartition("/")[2] or source
    cleaned = re.sub(r"[^a-z0-9]+", "-", Path(tail).stem.lower()).strip("-")
    return f"profile-{cleaned[:40] or 'cv'}"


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
    saved = load_saved(uploads_dir)
    input_dir = settings.resolve(Path("input"))
    output_dir = settings.resolve(settings.output_dir)
    prompts_dir = settings.resolve(settings.prompts_dir)
    icp_path = settings.resolve(settings.icp_file)
    high, medium = load_thresholds(icp_path)
    config_dir = settings.resolve(PROFILE_DIR)
    default_profile = settings.resolve(DEFAULT_PROFILE)
    gig_jobs = GigJobs()

    def render(name: str, request: Request, **context: Any) -> HTMLResponse:
        # The shortlist is in the chrome of every page — the nav badge, and
        # the state of each Save button — so it is injected rather than
        # threaded through twenty call sites. An explicit kwarg still wins.
        shared: dict[str, Any] = {
            "saved_count": saved.count,
            "saved_keys": saved.saved_keys(),
        }
        return templates.TemplateResponse(request, name, {**shared, **context})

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
            all_boards=ALL_BOARDS,
            default_boards=DEFAULT_BOARDS,
            configured_proxies=len(settings.scrape_proxies),
            directory_sources=available_sources(),
            register_files=[f for f in list_files(input_dir, REGISTER_SUFFIXES)
                            if looks_like_register_file(input_dir / f.name)],
            has_maps_key=bool(settings.maps_api_key),
            **_scraper_context(),
            # Tick whichever Google source can actually run, so the form is
            # not pre-set to the one that will refuse for want of a key.
            default_maps_source=(
                "google_maps" if settings.maps_api_key else "google_maps_scrape"
            ),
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

    @app.get("/input/file/{name}")
    def input_file(name: str) -> Response:
        return _download_from(input_dir, name)

    @app.get("/input/preview/{name}", response_class=HTMLResponse)
    def preview_input_file(request: Request, name: str) -> HTMLResponse:
        """The first rows of a file, and how the pipeline would read it.

        Worth seeing before a run: a file whose columns were misread produces
        a folder of useless drafts, and you pay for every one of them.
        """
        path = safe_file(input_dir, name)
        if path is None:
            return HTMLResponse("<p class='err'>No such file in input/.</p>", status_code=404)
        try:
            frame = read_table(path)
        except Exception as exc:
            return render("_preview.html", request, filename=path.name, error=str(exc))

        note, leads, problem = "", 0, ""
        try:
            info = inspect_table(path)
            note, leads = info.describe(), len(info.rows)
        except Exception as exc:
            problem = str(exc)

        shown = frame.head(PREVIEW_ROWS)
        return render(
            "_preview.html",
            request,
            filename=path.name,
            columns=[str(c) for c in frame.columns],
            rows=shown.astype(str).values.tolist(),
            total=len(frame),
            hidden=max(len(frame) - PREVIEW_ROWS, 0),
            note=note,
            leads=leads,
            problem=problem,
        )

    @app.get("/output/file/{name}")
    def output_file(name: str) -> Response:
        return _download_from(output_dir, name)

    def _download_from(directory: Path, name: str) -> Response:
        path = safe_file(directory, name)
        if path is None:
            return Response("Not found", status_code=404)
        return Response(
            path.read_bytes(),
            media_type=MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream"),
            headers={"Content-Disposition": f'attachment; filename="{path.name}"'},
        )

    def _redirect(path: str, **params: str) -> RedirectResponse:
        query = urlencode({k: v for k, v in params.items() if v})
        return RedirectResponse(f"{path}?{query}" if query else path, status_code=303)

    def _home(notice: str = "", error: str = "") -> RedirectResponse:
        return _redirect("/", notice=notice, error=error)

    # The scraper binary is fetched once, in the background, so the page can
    # report progress instead of holding a request open for 74 MB.
    scraper_install: dict[str, object] = {"running": False, "percent": 0, "error": ""}

    def _install_scraper() -> None:
        def on_progress(done: int, total: int) -> None:
            scraper_install["percent"] = int(done * 100 / total) if total else 0

        try:
            scraperbin.install(base_dir=settings.base_dir, on_progress=on_progress)
            logger.info("Installed the Google Maps scraper binary")
        except ScraperBinaryError as exc:
            scraper_install["error"] = str(exc)
            logger.warning("Scraper install failed: {}", exc)
        except Exception as exc:  # a failed download must not kill the thread pool
            scraper_install["error"] = f"{type(exc).__name__}: {exc}"
            logger.exception("Scraper install failed")
        finally:
            scraper_install["running"] = False

    @app.post("/scraper/install")
    def install_scraper() -> Response:
        if scraperbin.installed(settings.base_dir):
            return _home(notice="The Google Maps scraper is already installed.")
        if scraper_install["running"]:
            return _home(notice="The scraper is already downloading.")
        scraper_install.update(running=True, percent=0, error="")
        threading.Thread(target=_install_scraper, daemon=True).start()
        return _home(
            notice="Downloading the Google Maps scraper (74 MB). This page shows progress."
        )

    def _scraper_context() -> dict[str, object]:
        return {
            "scraper_installed": scraperbin.installed(settings.base_dir),
            "scraper_running": scraper_install["running"],
            "scraper_percent": scraper_install["percent"],
            "scraper_error": scraper_install["error"],
            "scraper_version": scraperbin.VERSION,
        }

    @app.get("/scraper/card", response_class=HTMLResponse)
    def scraper_card(request: Request) -> HTMLResponse:
        """The install button, the progress bar, or nothing. Polled while running."""
        return render("_scraper.html", request, **_scraper_context())

    def _delete_from(directory: Path, name: str, label: str) -> Response:
        path = safe_file(directory, name)
        if path is None:
            return _home(error=f"Cannot delete '{name}' — not a file in {label}/.")
        path.unlink()
        logger.info("Deleted {}/{}", label, path.name)
        return _home(notice=f"Deleted {label}/{path.name}")

    def _stage(name: str, options: RunOptions) -> RunState:
        """Register a run and make its folder, without writing the file yet."""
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
        return run

    def _start(name: str, payload: bytes, options: RunOptions) -> RunState:
        """Stage a file under uploads/<run_id>/ and put it in the queue."""
        run = _stage(name, options)
        run.upload_path.write_bytes(payload)
        queue.submit(run, options.prompt_set)
        return run

    def _start_scrape(spec: ScrapeSpec, options: RunOptions) -> RunState:
        """Queue a run whose file does not exist yet — the worker fetches it."""
        run = _stage(filename_for(spec), options)
        run.scrape_note = spec.describe()
        queue.submit(run, options.prompt_set, spec)
        return run

    def _start_find(spec: DirectorySpec, options: RunOptions) -> RunState:
        """The same, for a directory search."""
        run = _stage(directory_filename(spec), options)
        run.scrape_note = spec.describe()
        queue.submit(run, options.prompt_set, spec)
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

    @app.post("/scrape")
    def start_scrape(
        search_term: str = Form(""),
        location: str = Form(""),
        boards: list[str] = Form(default=[]),
        results_wanted: int = Form(25),
        hours_old: int = Form(0),
        country: str = Form("usa"),
        job_type: str = Form(""),
        distance: int = Form(50),
        is_remote: str = Form(""),
        fetch_description: str = Form(""),
        proxies: str = Form(""),
        prompt_set: str = Form("hiring-signal"),
        timeout_minutes: int = Form(DEFAULT_FILE_TIMEOUT_MINUTES),
    ) -> Response:
        try:
            spec = spec_from_form(
                {
                    "search_term": search_term,
                    "location": location,
                    "boards": ",".join(boards),
                    "results_wanted": results_wanted,
                    "hours_old": hours_old,
                    "country": country,
                    "job_type": job_type,
                    "distance": distance,
                    "is_remote": is_remote,
                    "fetch_description": fetch_description,
                    "proxies": proxies,
                }
            )
        except (ScrapeError, ValueError) as exc:
            return _home(error=str(exc))

        spec = spec.falling_back_to(settings.scrape_proxies)
        run = _start_scrape(spec, _read_options(prompt_set, timeout_minutes))
        logger.info("Queued scrape {} — {}", run.id, spec.describe())
        return RedirectResponse(f"/runs/{run.id}", status_code=303)

    @app.post("/find")
    def start_find(
        query: str = Form(""),
        location: str = Form(""),
        sources: list[str] = Form(default=[]),
        limit: int = Form(60),
        country: str = Form("in"),
        without_website: str = Form(""),
        since_days: int = Form(180),
        register_file: str = Form(""),
        proxies: str = Form(""),
        prompt_set: str = Form("default"),
        timeout_minutes: int = Form(DEFAULT_FILE_TIMEOUT_MINUTES),
    ) -> Response:
        try:
            chosen = parse_sources(",".join(sources))
        except ValueError as exc:
            return _home(error=str(exc))
        if not query.strip() and (demanding := needs_query(chosen)):
            return _home(
                error=(
                    f"Enter what kind of business to look for — {', '.join(demanding)} "
                    "cannot search without one."
                )
            )

        spec = DirectorySpec(
            query=query.strip(),
            location=location.strip(),
            sources=chosen,
            limit=max(1, min(limit, MAX_RESULTS)),
            country=(country.strip() or "in")[:2].lower(),
            without_website=without_website.lower() in {"1", "true", "on", "yes"},
            since_days=max(0, min(since_days, 3650)) or None,
            # Only `mca` reads this, and only from input/ — never an arbitrary path.
            path=str(chosen_file) if (chosen_file := safe_file(input_dir, register_file)) else "",
            folder=str(input_dir),
            proxies=parse_proxies(proxies) or tuple(settings.scrape_proxies),
        )
        if "google_maps" in chosen and not settings.maps_api_key:
            return _home(
                error=(
                    "GOOGLE_MAPS_API_KEY is not set, so Google Maps cannot run. "
                    "Add it to .env, or untick that source."
                )
            )

        run = _start_find(spec, _read_options(prompt_set, timeout_minutes))
        logger.info("Queued directory search {} — {}", run.id, spec.describe())
        return RedirectResponse(f"/runs/{run.id}", status_code=303)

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
        return render("_rows.html", request, run=run, saved_keys=saved.saved_keys())

    # -- the shortlist -------------------------------------------------

    @app.get("/saved", response_class=HTMLResponse)
    def saved_page(request: Request, notice: str = "", error: str = "") -> HTMLResponse:
        return render(
            "saved.html",
            request,
            leads=saved.all(),
            saved_count=saved.count,
            live_runs={run.id for run in registry.all()},
            notice=notice,
            error=error,
        )

    @app.post("/runs/{run_id}/leads/{index}/save", response_class=HTMLResponse)
    def toggle_saved(request: Request, run_id: str, index: int) -> HTMLResponse:
        """Keep a lead, or let it go. Returns the button in its new state."""
        run = registry.get(run_id)
        row = run.row(index) if run else None
        if run is None or row is None:
            return HTMLResponse("<p class='err'>Lead not found.</p>", status_code=404)

        if saved.has(run_id, index):
            saved.remove(saved_key(run_id, index))
        else:
            saved.add(run, row)
        return render(
            "_savebutton.html",
            request,
            run_id=run_id,
            index=index,
            is_saved=saved.has(run_id, index),
            saved_count=saved.count,
        )

    @app.post("/saved/{key}/remove")
    def remove_saved(key: str) -> Response:
        lead = saved.remove(key)
        if lead is None:
            return _redirect("/saved", error="That lead is no longer on the shortlist.")
        return _redirect("/saved", notice=f"Removed {lead.company}.")

    @app.post("/saved/clear")
    def clear_saved() -> Response:
        count = saved.clear()
        return _redirect("/saved", notice=f"Cleared {count} saved lead(s).")

    @app.get("/saved/count", response_class=HTMLResponse)
    def saved_count_fragment(request: Request) -> HTMLResponse:
        """The nav badge, refreshed without reloading the page."""
        return render("_savedcount.html", request, saved_count=saved.count)

    @app.get("/saved/download/saved.csv")
    def download_saved() -> Response:
        """The shortlist as a CSV, in the same shape as a run's clean.csv."""
        rows = [
            {
                "company": lead.company,
                "website": lead.website,
                "email": lead.email,
                "score": lead.score,
                "priority": lead.priority,
                "subject": lead.subject,
                "body": lead.body,
                "from_file": lead.from_file,
                "saved_at": lead.saved_at,
            }
            for lead in saved.all()
        ]
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=list(SAVED_CSV_COLUMNS))
        writer.writeheader()
        writer.writerows(rows)
        return Response(
            buffer.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="saved.csv"'},
        )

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

    # -- gigs: finding work for yourself -------------------------------
    #
    # A different shape from everything above: no upload, no LLM, no drafts.
    # A search is twenty minutes of rate-limited network, so it is queued and
    # polled rather than run inside the request.

    @app.get("/gigs", response_class=HTMLResponse)
    def gigs_page(
        request: Request, profile: str = "", notice: str = "", error: str = ""
    ) -> HTMLResponse:
        profiles = list_profiles(config_dir)
        usable = [p for p in profiles if p.usable]
        chosen = find_profile(config_dir, profile) if profile else None
        if chosen is None or not chosen.usable:
            chosen = next((p for p in usable if p.path == default_profile), None) or (
                usable[0] if usable else None
            )
        # What the form's defaults would cost, so the size of the thing is on
        # screen before the button is pressed rather than after.
        estimate = 0
        if chosen is not None:
            defaults = spec_from_profile(
                load_profile(chosen.path), results_per_term=50, max_details=60
            )
            estimate = estimate_requests(defaults)
        return render(
            "gigs.html",
            request,
            profiles=profiles,
            chosen=chosen,
            estimate=estimate,
            jobs=gig_jobs.recent(),
            active=gig_jobs.active(),
            has_api_key=settings.has_api_key,
            llm=settings.describe_llm(),
            key_env=resolve_provider(settings.llm_provider).key_env,
            configured_proxies=len(settings.scrape_proxies),
            notice=notice,
            error=error,
        )

    @app.post("/gigs/search")
    def start_gig_search(
        profile: str = Form(""),
        terms: str = Form(""),
        locations: str = Form(""),
        anywhere: str = Form(""),
        results_per_term: int = Form(50),
        hours_old: int = Form(0),
        max_details: int = Form(60),
        detail_workers: int = Form(4),
        refresh_cache: str = Form(""),
        new_only: str = Form(""),
        proxies: str = Form(""),
    ) -> Response:
        entry = find_profile(config_dir, profile)
        if entry is None or not entry.usable:
            return _redirect("/gigs", error="Pick a profile that loads before searching.")
        if busy := gig_jobs.active():
            return _redirect(
                "/gigs",
                error=(
                    f"A {busy.kind} job is already running. LinkedIn rate-limits by IP, "
                    "so a second search would only make the first one worse — wait for it."
                ),
            )

        loaded = load_profile(entry.path)
        spec = gig_spec_from_form(
            loaded,
            {
                "terms": terms,
                "locations": locations,
                "anywhere": anywhere,
                "results_per_term": results_per_term,
                "hours_old": hours_old,
                "max_details": max_details,
                "detail_workers": detail_workers,
                "refresh_cache": refresh_cache,
                "proxies": proxies,
            },
            settings.scrape_proxies,
        )
        job = gig_jobs.search(
            spec,
            loaded,
            settings,
            new_only=str(new_only).lower() in {"1", "true", "on", "yes"},
        )
        return RedirectResponse(f"/gigs/job/{job.id}", status_code=303)

    @app.get("/gigs/job/{job_id}", response_class=HTMLResponse)
    def gig_job_page(request: Request, job_id: str) -> HTMLResponse:
        job = gig_jobs.get(job_id)
        if job is None:
            return render("not_found.html", request, run_id=job_id)
        return render("gigjob.html", request, job=job)

    @app.get("/gigs/job/{job_id}/card", response_class=HTMLResponse)
    def gig_job_card(request: Request, job_id: str) -> HTMLResponse:
        """The polled fragment: progress while it runs, leads when it is done."""
        job = gig_jobs.get(job_id)
        if job is None:
            return HTMLResponse("<p class='err'>That job is gone.</p>")
        return render("_gigjob.html", request, job=job)

    @app.post("/gigs/profile")
    async def create_gig_profile(
        cv: UploadFile | None = File(default=None),
        url: str = Form(""),
    ) -> Response:
        """Build a profile from an uploaded CV or a public profile URL."""
        if not settings.has_api_key:
            key = resolve_provider(settings.llm_provider).key_env
            return _redirect(
                "/gigs",
                error=f"{key} is not set, so a CV cannot be read into a profile.",
            )
        if busy := gig_jobs.active():
            return _redirect("/gigs", error=f"Wait for the running {busy.kind} job to finish.")

        source = url.strip()
        if cv is not None and cv.filename:
            # Uploads land beside the runs rather than in config/, so a CV is
            # never mistaken for a profile by the picker.
            target = uploads_dir / "cvs" / Path(cv.filename).name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(await cv.read())
            source = str(target)
        if not source:
            return _redirect("/gigs", error="Choose a CV file, or paste a profile URL.")

        stem = _profile_stem(source)
        destination = config_dir / f"{stem}.yaml"
        if destination.exists():
            destination = config_dir / f"{stem}-{datetime.now():%H%M%S}.yaml"
        job = gig_jobs.build_profile(source, destination, default_profile, settings)
        return RedirectResponse(f"/gigs/job/{job.id}", status_code=303)

    @app.get("/gigs/profile/{name}", response_class=HTMLResponse)
    def edit_gig_profile(
        request: Request, name: str, notice: str = "", error: str = ""
    ) -> HTMLResponse:
        entry = find_profile(config_dir, name)
        if entry is None:
            return render("not_found.html", request, run_id=name)
        return render(
            "gig_profile.html",
            request,
            entry=entry,
            text=entry.path.read_text(encoding="utf-8"),
            notice=notice,
            error=error,
        )

    @app.post("/gigs/profile/{name}/save")
    def save_gig_profile(name: str, text: str = Form("")) -> Response:
        entry = find_profile(config_dir, name)
        if entry is None:
            return _redirect("/gigs", error="No such profile.")
        try:
            validate_yaml(text, entry.path)
        except GigError as exc:
            # Deliberately not written. A profile that does not load would
            # fail twenty minutes into the run it breaks, not here.
            return _redirect(f"/gigs/profile/{name}", error=f"Not saved — {exc}")
        entry.path.write_text(text, encoding="utf-8")
        logger.info("Saved gig profile {}", name)
        return _redirect(f"/gigs/profile/{name}", notice="Saved.")

    @app.post("/gigs/profile/{name}/delete")
    def delete_gig_profile(name: str) -> Response:
        entry = find_profile(config_dir, name)
        if entry is None:
            return _redirect("/gigs", error="No such profile.")
        if entry.path == default_profile:
            return _redirect(
                "/gigs",
                error="That is the shipped template every generated profile copies its "
                "signal tables from. Edit it rather than deleting it.",
            )
        entry.path.unlink()
        logger.info("Deleted gig profile {}", name)
        return _redirect("/gigs", notice=f"Deleted profile '{name}'.")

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

    def _scrape_into(run: RunState, spec: ScrapeSpec) -> bool:
        """Fetch postings for `run`. False means the run is already finished.

        The CSV lands in input/ as well as the run folder, so a scrape you
        liked can be re-run against a different prompt set without fetching
        it again.
        """
        run.status = "scraping"
        run.scrape_kind = "jobs"
        run.scrape_note = spec.describe()
        save_state(run)
        try:
            result = scrape_boards(spec, run.upload_path)
        except ScrapeError as exc:
            run.status = "error"
            run.error = str(exc)
            save_state(run)
            return False

        run.scrape_note = f"{spec.describe()} — {result.summary()}"
        run.source_problems = result.problems()
        if result.postings == 0:
            run.status = "complete"
            run.error = "No postings matched. Widen the search, or drop the age limit."
            save_state(run)
            return False

        try:
            (input_dir / run.filename).write_bytes(run.upload_path.read_bytes())
        except OSError as exc:  # a full disk must not lose the run we just fetched
            logger.warning("Could not copy scrape into input/: {}", exc)
        return True

    def _fetch_scraper_for(run: RunState, spec: DirectorySpec) -> bool:
        """Install the Maps scraper binary if this search needs one.

        False means the download failed and the run is already marked
        errored. A search that does not use `google_maps_scrape`, or a
        machine that already has the binary, costs nothing here.
        """
        if "google_maps_scrape" not in spec.sources or scraperbin.installed(settings.base_dir):
            return True

        last = -1

        def on_progress(done: int, total: int) -> None:
            nonlocal last
            percent = int(done * 100 / total) if total else 0
            # Only on a whole percent — this fires every megabyte, and each
            # update writes the run's state file.
            if percent != last:
                last = percent
                scraper_install["percent"] = percent
                run.scrape_note = f"Fetching the Google Maps scraper (74 MB) — {percent}%"
                save_state(run)

        scraper_install.update(running=True, percent=0, error="")
        try:
            scraperbin.ensure(settings.base_dir, on_progress)
        except ScraperBinaryError as exc:
            scraper_install["error"] = str(exc)
            run.status = "error"
            run.error = f"Could not fetch the Google Maps scraper: {exc}"
            save_state(run)
            return False
        finally:
            scraper_install["running"] = False

        run.scrape_note = spec.describe()
        save_state(run)
        return True

    def _find_into(run: RunState, spec: DirectorySpec) -> bool:
        """Search directories for `run`. False means the run is already finished."""
        run.status = "scraping"
        run.scrape_kind = "directory"
        run.scrape_note = spec.describe()
        save_state(run)
        # The scraper source fetches its own binary, but that is 74 MB and
        # the first run on a new machine would sit on "searching" for
        # minutes with nothing to show. Pull it here instead, where the
        # run page can report the download as progress.
        if not _fetch_scraper_for(run, spec):
            return False
        try:
            result = find_businesses(spec, run.upload_path)
        except DirectoryError as exc:
            run.status = "error"
            run.error = str(exc)
            run.source_problems = list(exc.reasons)
            save_state(run)
            return False

        run.scrape_note = f"{spec.describe()} — {result.summary()}"
        run.source_problems = result.problems()
        if not result.found:
            run.status = "complete"
            run.error = "Nothing matched. Widen the search, or drop the no-website filter."
            save_state(run)
            return False

        try:
            (input_dir / run.filename).write_bytes(run.upload_path.read_bytes())
        except OSError as exc:
            logger.warning("Could not copy the search into input/: {}", exc)
        return True

    def _execute(run: RunState, prompt_set: PromptSet, spec: Plan = None) -> None:
        try:
            if isinstance(spec, ScrapeSpec) and not _scrape_into(run, spec):
                return
            if isinstance(spec, DirectorySpec) and not _find_into(run, spec):
                return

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
    A scrape waits in the same line: job boards rate-limit too, and a scrape
    racing a scoring run would compete for the same outbound requests.
    """

    def __init__(self) -> None:
        self._pending: deque[tuple[RunState, PromptSet, Plan]] = deque()
        self._lock = threading.Lock()
        self._worker: Callable[[RunState, PromptSet, Plan], None] | None = None
        self._thread: threading.Thread | None = None

    def bind(self, worker: Callable[[RunState, PromptSet, Plan], None]) -> None:
        self._worker = worker

    def submit(
        self, run: RunState, prompt_set: PromptSet, spec: Plan = None
    ) -> None:
        with self._lock:
            self._pending.append((run, prompt_set, spec))
            self._renumber()
            idle = self._thread is None or not self._thread.is_alive()
            if idle:
                self._thread = threading.Thread(target=self._drain, daemon=True)
                thread = self._thread
        if idle:
            thread.start()

    def _renumber(self) -> None:
        for position, (run, _, _) in enumerate(self._pending, start=1):
            run.queue_position = position

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._pending:
                    self._thread = None
                    return
                run, prompt_set, spec = self._pending.popleft()
                self._renumber()
            run.queue_position = 0
            if self._worker is None:
                continue
            try:
                self._worker(run, prompt_set, spec)
            except Exception as exc:
                # One bad file must never strand the ones queued behind it.
                run.status = "error"
                run.error = f"{type(exc).__name__}: {exc}"
                logger.exception("Queued run {} failed: {}", run.id, exc)
