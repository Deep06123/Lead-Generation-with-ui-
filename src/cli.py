from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer
from loguru import logger
from rich.table import Table

from src import terminal
from src.llm import PROVIDERS, resolve_provider
from src.loader import load_table
from src.models import Lead, LeadScore, ProcessedLead, ValidationResult
from src.pipeline import DEFAULT_CONCURRENCY, DEFAULT_FILE_TIMEOUT_MINUTES, process_leads
from src.promptsets import get_set, list_sets
from src.reporter import (
    write_clean_csv,
    write_review,
    write_scored_csv,
    write_validation_report,
)
from src.settings import Settings, load_settings
from src.validator import validate_rows

app = typer.Typer(no_args_is_help=True, help="Process Apollo CSV exports into reviewed leads.")


def configure() -> Settings:
    settings = load_settings()
    settings.prepare_directories()
    logger.remove()
    logger.add(settings.resolve(settings.log_file), rotation="10 MB", retention="30 days")
    terminal.configure_terminal_logging(settings.quiet_terminal)
    return settings


def load_and_validate(csv_path: Path) -> ValidationResult:
    terminal.section("1. Loading & validating CSV")
    logger.info("Loading CSV: {}", csv_path)
    result = validate_rows(load_table(csv_path))
    terminal.info(
        f"{len(result.leads)} valid, {len(result.issues)} skipped, "
        f"{result.duplicates_removed} duplicates removed"
    )
    logger.info(
        "Validation complete: {} valid, {} invalid, {} duplicates",
        len(result.leads),
        len(result.issues),
        result.duplicates_removed,
    )
    return result


def require_api_key(settings: Settings) -> None:
    if not settings.has_api_key:
        provider = resolve_provider(settings.llm_provider)
        raise typer.BadParameter(
            f"{provider.key_env} is required in the environment or .env "
            f"for LLM_PROVIDER={provider.name}"
        )


def process(
    csv_path: Path,
    settings: Settings,
    include_score: bool,
    include_email: bool,
    concurrency: int = DEFAULT_CONCURRENCY,
    prompts: str = "default",
    timeout_minutes: int = DEFAULT_FILE_TIMEOUT_MINUTES,
) -> list[ProcessedLead]:
    validation = load_and_validate(csv_path)
    if not validation.leads:
        terminal.warning("No valid leads to process. Skipping API and website calls.")
        return []

    require_api_key(settings)

    stages = ["fetch homepage", "summarise company"]
    if include_score:
        stages.append("score lead")
    if include_email:
        stages.append("generate email")
    terminal.section("2. Processing leads")
    prompt_set = get_set(
        settings.resolve(settings.prompts_dir), settings.resolve(settings.icp_file), prompts
    )
    terminal.info(f"Model: {settings.describe_llm()}")
    terminal.info(f"Prompt set: {prompt_set.name}")
    terminal.info(f"Time limit: {timeout_minutes} min")
    terminal.info("Stages per lead: " + " -> ".join(stages))
    terminal.info(f"Concurrency: {concurrency} leads at a time")

    total = len(validation.leads)
    progress = terminal.make_progress(total, "Processing leads")
    counters = {"done": 0}

    with progress:
        task_id = progress.add_task(f"Processing {total} leads", total=total)

        def on_event(kind: str, lead: Lead, payload: object) -> None:
            if kind == "scored" and isinstance(payload, LeadScore):
                progress.console.print(
                    f"  [green]{lead.company}[/green]: "
                    f"{payload.score} ({payload.priority.value})"
                )
            elif kind == "failed":
                progress.console.print(f"  [red]{lead.company}[/red]: {payload}")
            elif kind == "done":
                counters["done"] += 1
                progress.update(task_id, completed=counters["done"])

        return process_leads(
            validation.leads,
            settings,
            include_score=include_score,
            include_email=include_email,
            concurrency=concurrency,
            on_event=on_event,
            prompt_set=prompt_set,
            timeout_seconds=timeout_minutes * 60,
        )


def run_command(
    csv_path: Path,
    worker: Callable[[Path, Settings], None],
) -> None:
    settings = configure()
    try:
        worker(csv_path, settings)
    except Exception as exc:
        terminal.error(f"Pipeline failed: {exc}")
        logger.exception("Pipeline failed: {}", exc)
        raise typer.Exit(code=1) from exc


csv_argument = typer.Argument(exists=True, readable=True)
CsvPath = Annotated[Path, csv_argument]
Concurrency = Annotated[
    int,
    typer.Option("--concurrency", "-c", min=1, max=32, help="Leads processed in parallel."),
]
PromptsOpt = Annotated[
    str,
    typer.Option("--prompts", "-p", help="Prompt set slug. See `lead-pipeline prompts`."),
]
TimeoutOpt = Annotated[
    int,
    typer.Option("--timeout", "-t", min=1, max=600, help="Minutes allowed per file."),
]


@app.command()
def validate(csv_path: CsvPath) -> None:
    def worker(path: Path, settings: Settings) -> None:
        result = load_and_validate(path)
        output = settings.resolve(settings.output_dir)
        write_clean_csv(result, output / "clean.csv")
        write_validation_report(result, output / "validation.csv")
        terminal.success(f"Wrote {output / 'clean.csv'} and {output / 'validation.csv'}")
        typer.echo(f"Validated {len(result.leads)} leads; skipped {len(result.issues)} rows.")

    run_command(csv_path, worker)


@app.command()
def analyze(csv_path: CsvPath, concurrency: Concurrency = DEFAULT_CONCURRENCY,
            prompts: PromptsOpt = "default",
            timeout: TimeoutOpt = DEFAULT_FILE_TIMEOUT_MINUTES) -> None:
    def worker(path: Path, settings: Settings) -> None:
        results = process(
            path, settings, include_score=False, include_email=False,
            concurrency=concurrency, prompts=prompts, timeout_minutes=timeout,
        )
        write_scored_csv(results, settings.resolve(settings.output_dir) / "scored.csv")
        analyzed = sum(item.summary is not None for item in results)
        terminal.success(f"Analysed {analyzed} companies")
        typer.echo(f"Analyzed {analyzed} leads.")

    run_command(csv_path, worker)


@app.command()
def score(csv_path: CsvPath, concurrency: Concurrency = DEFAULT_CONCURRENCY,
          prompts: PromptsOpt = "default",
          timeout: TimeoutOpt = DEFAULT_FILE_TIMEOUT_MINUTES) -> None:
    def worker(path: Path, settings: Settings) -> None:
        results = process(
            path, settings, include_score=True, include_email=False,
            concurrency=concurrency, prompts=prompts, timeout_minutes=timeout,
        )
        write_scored_csv(results, settings.resolve(settings.output_dir) / "scored.csv")
        scored = sum(item.score is not None for item in results)
        terminal.success(f"Scored {scored} leads")
        typer.echo(f"Scored {scored} leads.")

    run_command(csv_path, worker)


@app.command()
def generate(csv_path: CsvPath, concurrency: Concurrency = DEFAULT_CONCURRENCY,
             prompts: PromptsOpt = "default",
             timeout: TimeoutOpt = DEFAULT_FILE_TIMEOUT_MINUTES) -> None:
    execute_pipeline(csv_path, concurrency, prompts, timeout)


@app.command(name="run")
def run_pipeline(csv_path: CsvPath, concurrency: Concurrency = DEFAULT_CONCURRENCY,
                 prompts: PromptsOpt = "default",
                 timeout: TimeoutOpt = DEFAULT_FILE_TIMEOUT_MINUTES) -> None:
    execute_pipeline(csv_path, concurrency, prompts, timeout)


def execute_pipeline(csv_path: Path, concurrency: int = DEFAULT_CONCURRENCY,
                     prompts: str = "default",
                     timeout: int = DEFAULT_FILE_TIMEOUT_MINUTES) -> None:
    def worker(path: Path, settings: Settings) -> None:
        validation = load_and_validate(path)
        output = settings.resolve(settings.output_dir)
        write_clean_csv(validation, output / "clean.csv")
        write_validation_report(validation, output / "validation.csv")
        results = process(
            path, settings, include_score=True, include_email=True,
            concurrency=concurrency, prompts=prompts, timeout_minutes=timeout,
        )
        write_scored_csv(results, output / "scored.csv")
        write_review(results, output / "review.md")
        succeeded = sum(item.email is not None for item in results)
        failed = len(results) - succeeded
        terminal.section("3. Done")
        terminal.success(f"Generated {succeeded} emails ({failed} failed)")
        terminal.info(f"Review file: {output / 'review.md'}")
        logger.success("Pipeline complete: {} of {} leads generated", succeeded, len(results))
        typer.echo(f"Generated {succeeded} emails in {output}.")

    run_command(csv_path, worker)


@app.command()
def runs(
    older_than: Annotated[
        int, typer.Option("--older-than", min=0, help="Delete runs older than N days.")
    ] = 0,
    keep_last: Annotated[
        int, typer.Option("--keep-last", min=0, help="Keep only the newest N runs.")
    ] = 0,
    delete: Annotated[
        bool, typer.Option("--delete", help="Actually delete. Without it, this is a preview.")
    ] = False,
) -> None:
    """List stored runs, and clean up old ones."""
    from src.web.runs import delete_run_folder, load_states, orphan_folders, prunable

    settings = load_settings()
    uploads = settings.resolve(Path("uploads"))
    stored = load_states(uploads)
    orphans = orphan_folders(uploads, older_than or None)
    if not stored and not orphans:
        terminal.info(f"No stored runs in {uploads}")
        return

    doomed = {
        r.id
        for r in prunable(stored, older_than_days=older_than or None, keep_last=keep_last or None)
    }

    if stored:
        table = Table(title=f"Stored runs ({len(stored)})", box=None, pad_edge=False)
        table.add_column("")
        table.add_column("Created")
        table.add_column("File")
        table.add_column("Prompt set")
        table.add_column("Leads", justify="right")
        table.add_column("Status")
        for run in reversed(stored):
            mark = "[red]x[/red]" if run.id in doomed else " "
            table.add_row(
                mark,
                (run.created_at or "-")[:16].replace("T", " "),
                run.filename[:30],
                run.prompt_set_name or run.prompt_set_slug,
                str(run.valid),
                run.status,
            )
        terminal.print_table(table)

    if orphans:
        terminal.warning(
            f"{len(orphans)} folder(s) with no run.json — not visible in the dashboard: "
            + ", ".join(p.name for p in orphans[:6])
            + (f" (+{len(orphans) - 6} more)" if len(orphans) > 6 else "")
        )

    size = sum(f.stat().st_size for f in uploads.rglob("*") if f.is_file())
    terminal.info(f"{uploads} holds {size / 1024 / 1024:.1f} MB")

    if not doomed and not orphans:
        if older_than or keep_last:
            terminal.info("Nothing matches those rules.")
        else:
            terminal.info("Pass --older-than N or --keep-last N to select runs for deletion.")
        return

    if not delete:
        if doomed:
            terminal.warning(f"{len(doomed)} run(s) marked [red]x[/red] would be deleted.")
        if orphans:
            terminal.warning(f"{len(orphans)} orphan folder(s) would be deleted.")
        terminal.info("Re-run with --delete to remove them.")
        return

    removed = sum(delete_run_folder(uploads, run_id) for run_id in doomed)
    removed += sum(delete_run_folder(uploads, folder.name) for folder in orphans)
    terminal.success(f"Deleted {removed} folder(s).")


@app.command(name="prompts")
def prompts_command() -> None:
    """List the prompt sets available to --prompts."""
    settings = load_settings()
    sets = list_sets(
        settings.resolve(settings.prompts_dir), settings.resolve(settings.icp_file)
    )
    table = Table(title="Prompt sets", box=None, pad_edge=False)
    table.add_column("Slug", style="bold")
    table.add_column("Name")
    table.add_column("Targets")
    for item in sets:
        table.add_row(item.slug, item.name, item.targets or "-")
    terminal.print_table(table)
    terminal.info("Use with: lead-pipeline run input/leads.csv --prompts <slug>")
    terminal.info("Create and edit sets in the dashboard: lead-pipeline serve")


@app.command()
def providers() -> None:
    """List supported LLM providers and show which one is active."""
    settings = load_settings()
    active = settings.llm_provider

    table = Table(title="LLM providers", box=None, pad_edge=False)
    table.add_column("")
    table.add_column("Provider", style="bold")
    table.add_column("API key variable")
    table.add_column("Default model")
    for name in sorted(PROVIDERS):
        provider = PROVIDERS[name]
        marker = "[green]*[/green]" if name == active else " "
        key = "-- none --" if not provider.needs_key else provider.key_env
        table.add_row(marker, name, key, provider.default_model or "(set LLM_MODEL)")
    terminal.print_table(table)

    terminal.info(f"Active: {settings.describe_llm()}")
    if settings.has_api_key:
        terminal.success("API key found.")
    else:
        terminal.warning(f"No API key. Set {resolve_provider(active).key_env} in .env")
    terminal.info("Switch provider with LLM_PROVIDER in .env (plus that provider's key).")


def _free_port(host: str, preferred: int) -> int:
    """Return the preferred port, or an OS-assigned free one if it is taken."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, preferred))
            return preferred
        except OSError:
            pass

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as fallback:
        fallback.bind((host, 0))
        return int(fallback.getsockname()[1])


@app.command()
def serve(
    host: Annotated[str, typer.Option(help="Interface to bind.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port to bind.")] = 8000,
    concurrency: Concurrency = DEFAULT_CONCURRENCY,
) -> None:
    """Start the dashboard and print the URL to open."""
    import uvicorn

    settings = configure()
    chosen = _free_port(host, port)

    from src.web.app import create_app

    terminal.section("Lead Pipeline dashboard")
    if chosen != port:
        terminal.warning(f"Port {port} is in use, using {chosen} instead.")
    sets = list_sets(
        settings.resolve(settings.prompts_dir), settings.resolve(settings.icp_file)
    )
    terminal.info(f"Model: {settings.describe_llm()}")
    terminal.info(f"Prompt sets: {', '.join(s.name for s in sets)}")
    if not settings.has_api_key:
        key_env = resolve_provider(settings.llm_provider).key_env
        terminal.warning(f"{key_env} is not set. Uploads will validate but not score.")
    terminal.success("Dashboard running")
    terminal.info(f"Open: http://{host}:{chosen}")
    terminal.info("Press Ctrl+C to stop.")

    uvicorn.run(
        create_app(settings, concurrency=concurrency),
        host=host,
        port=chosen,
        log_level="warning",
    )


if __name__ == "__main__":
    app()