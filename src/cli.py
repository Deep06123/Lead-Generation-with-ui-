from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer
from loguru import logger
from rich.progress import track

from src import terminal
from src.email_generator import generate_email
from src.loader import load_csv
from src.minimax import MiniMaxClient
from src.models import ProcessedLead, ValidationResult
from src.reporter import (
    write_clean_csv,
    write_review,
    write_scored_csv,
    write_validation_report,
)
from src.scorer import score_lead
from src.settings import Settings, load_settings
from src.summarizer import summarize_company
from src.validator import validate_rows
from src.website import WebsiteClient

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
    result = validate_rows(load_csv(csv_path))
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


def require_api_key(settings: Settings) -> str:
    if not settings.minimax_api_key:
        raise typer.BadParameter("MINIMAX_API_KEY is required in the environment or .env")
    return settings.minimax_api_key


def process(
    csv_path: Path,
    settings: Settings,
    include_score: bool,
    include_email: bool,
) -> list[ProcessedLead]:
    validation = load_and_validate(csv_path)
    if not validation.leads:
        terminal.warning("No valid leads to process. Skipping API and website calls.")
        return []

    api_key = require_api_key(settings)
    prompts = settings.resolve(settings.prompts_dir)

    stages = ["fetch homepage", "summarise company"]
    if include_score:
        stages.append("score lead")
    if include_email:
        stages.append("generate email")
    terminal.section("2. Processing leads")
    terminal.info("Stages per lead: " + " -> ".join(stages))

    results: list[ProcessedLead] = []

    with WebsiteClient(settings.request_timeout, settings.user_agent) as websites, MiniMaxClient(
        api_key,
        settings.minimax_base_url,
        settings.minimax_model,
        settings.request_timeout,
    ) as minimax:
        for lead in track(
            validation.leads,
            description=f"[bold]Processing {len(validation.leads)} leads[/bold]",
            console=terminal._console,
        ):
            item = ProcessedLead(lead=lead)
            try:
                logger.info("Fetching homepage for {}", lead.company)
                homepage = websites.fetch(str(lead.website))
                terminal.info(f"  fetched {lead.website}")

                logger.info("Summarising {}", lead.company)
                item.summary = summarize_company(minimax, prompts / "summary.md", lead, homepage)
                terminal.info(f"  summary ready for {lead.company}")

                if include_score:
                    logger.info("Scoring {}", lead.company)
                    item.score = score_lead(
                        minimax,
                        prompts / "score.md",
                        settings.resolve(settings.icp_file),
                        lead,
                        item.summary,
                    )
                    terminal.info(
                        f"  score {item.score.score} "
                        f"({item.score.priority.value}) for {lead.company}"
                    )

                if include_email and item.score:
                    logger.info("Generating email for {}", lead.company)
                    item.email = generate_email(
                        minimax, prompts / "email.md", lead, item.summary, item.score
                    )
                    terminal.success(f"  email ready for {lead.company}")
                    logger.success("Generated email for {}", lead.company)
            except Exception as exc:
                item.error = str(exc)
                terminal.error(f"  failed {lead.company}: {exc}")
                logger.exception("Failed processing {}: {}", lead.company, exc)
            results.append(item)
    return results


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
def analyze(csv_path: CsvPath) -> None:
    def worker(path: Path, settings: Settings) -> None:
        results = process(path, settings, include_score=False, include_email=False)
        write_scored_csv(results, settings.resolve(settings.output_dir) / "scored.csv")
        analyzed = sum(item.summary is not None for item in results)
        terminal.success(f"Analysed {analyzed} companies")
        typer.echo(f"Analyzed {analyzed} leads.")

    run_command(csv_path, worker)


@app.command()
def score(csv_path: CsvPath) -> None:
    def worker(path: Path, settings: Settings) -> None:
        results = process(path, settings, include_score=True, include_email=False)
        write_scored_csv(results, settings.resolve(settings.output_dir) / "scored.csv")
        scored = sum(item.score is not None for item in results)
        terminal.success(f"Scored {scored} leads")
        typer.echo(f"Scored {scored} leads.")

    run_command(csv_path, worker)


@app.command()
def generate(csv_path: CsvPath) -> None:
    execute_pipeline(csv_path)


@app.command(name="run")
def run_pipeline(csv_path: CsvPath) -> None:
    execute_pipeline(csv_path)


def execute_pipeline(csv_path: Path) -> None:
    def worker(path: Path, settings: Settings) -> None:
        validation = load_and_validate(path)
        output = settings.resolve(settings.output_dir)
        write_clean_csv(validation, output / "clean.csv")
        write_validation_report(validation, output / "validation.csv")
        results = process(path, settings, include_score=True, include_email=True)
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


if __name__ == "__main__":
    app()