import re
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer
from loguru import logger
from rich.table import Table

from src import scraperbin, terminal
from src.directory import (
    DirectoryError,
    DirectorySpec,
    default_sources,
    needs_query,
    parse_sources,
)
from src.directory import available as available_sources
from src.directory import filename_for as directory_filename
from src.directory import find as find_businesses
from src.gigs import ALL_BOARDS as gigs_all_boards
from src.gigs import DEFAULT_BOARDS as gigs_default_boards
from src.gigs import (
    DEFAULT_CACHE,
    DEFAULT_PROFILE,
    GigError,
    load_profile,
    parse_locations,
    parse_terms,
    previous_runs,
    spec_from_profile,
)
from src.gigs import filename_for as gigs_filename
from src.gigs import find as find_gigs
from src.jobs import (
    ALL_BOARDS,
    DEFAULT_BOARDS,
    RECOMMENDED_BOARDS,
    ScrapeError,
    ScrapeSpec,
    filename_for,
    parse_boards,
    supported_countries,
)
from src.jobs import scrape as scrape_jobs_to_csv
from src.llm import PROVIDERS, create_client, resolve_provider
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
from src.resume import (
    PROFILE_PROMPT,
    ResumeError,
    build_profile,
    preview,
    read_source,
    write_profile,
)
from src.resume import (
    describe as describe_profile,
)
from src.scraperbin import ScraperBinaryError
from src.settings import Settings, load_settings
from src.sources import mapscrape, places
from src.validator import validate_rows

app = typer.Typer(
    no_args_is_help=True,
    help="Turn lead lists — Apollo exports, or a job-board scrape — into reviewed leads.",
)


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


BOARDS_DEFAULT = ",".join(DEFAULT_BOARDS)
BoardsOpt = Annotated[
    str, typer.Option("--boards", "-b", help="Comma list of job boards. See `boards`.")
]
LocationOpt = Annotated[str, typer.Option("--location", "-l", help="City, state or country.")]


@app.command()
def scrape(
    search_term: Annotated[str, typer.Argument(help="Role to search for, e.g. 'react developer'.")],
    location: LocationOpt = "",
    boards: BoardsOpt = BOARDS_DEFAULT,
    results: Annotated[
        int, typer.Option("--results", "-n", min=1, max=200, help="Postings per board.")
    ] = 25,
    hours_old: Annotated[
        int, typer.Option("--hours-old", min=0, help="Only postings from the last N hours.")
    ] = 0,
    country: Annotated[
        str,
        typer.Option("--country", help="Indeed/Glassdoor/SEEK only. See `countries`."),
    ] = "usa",
    remote: Annotated[bool, typer.Option("--remote", help="Remote roles only.")] = False,
    job_type: Annotated[
        str, typer.Option("--job-type", help="fulltime, contract, parttime, internship...")
    ] = "",
    distance: Annotated[
        int, typer.Option("--distance", min=0, max=500, help="Miles from the location.")
    ] = 50,
    descriptions: Annotated[
        bool,
        typer.Option(
            "--descriptions/--no-descriptions",
            help="Fetch each posting's page. Finds real contact emails; slower, blocked more.",
        ),
    ] = False,
    proxy: Annotated[
        list[str] | None,
        typer.Option("--proxy", help="Proxy URL to rotate through. Repeat for several."),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Where to write. Default: input/<name>.csv"),
    ] = None,
    run: Annotated[
        bool, typer.Option("--run", help="Score the scrape straight away, as `run` would.")
    ] = False,
    concurrency: Concurrency = DEFAULT_CONCURRENCY,
    prompts: PromptsOpt = "hiring-signal",
    timeout: TimeoutOpt = DEFAULT_FILE_TIMEOUT_MINUTES,
) -> None:
    """Scrape job boards into a lead CSV. Companies that are hiring are hiring for a reason."""
    settings = configure()
    try:
        chosen = parse_boards(boards)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--boards") from None
    spec = ScrapeSpec(
        search_term=search_term,
        location=location,
        boards=chosen,
        results_wanted=results,
        hours_old=hours_old or None,
        country=country,
        is_remote=remote,
        job_type=job_type,
        distance=distance,
        fetch_description=descriptions,
        proxies=tuple(proxy or ()),
    ).falling_back_to(settings.scrape_proxies)

    terminal.section("1. Scraping job boards")
    terminal.info(spec.describe())
    if spec.proxies and not proxy:
        terminal.info(f"Using the {len(spec.proxies)} proxy/ies from SCRAPE_PROXIES.")
    if descriptions:
        terminal.info("Fetching descriptions — one extra request per posting.")

    destination = output or settings.resolve(Path("input")) / filename_for(spec)
    try:
        result = scrape_jobs_to_csv(spec, destination)
    except ScrapeError as exc:
        terminal.error(str(exc))
        if "no board answered" in str(exc):
            terminal.info("Boards block datacentre IPs. Try --proxy, or fewer boards.")
        raise typer.Exit(code=1) from exc

    for line in result.problems():
        terminal.warning(line)
    if result.postings == 0:
        terminal.warning("No postings matched. Widen the search, or drop --hours-old.")
        typer.echo(f"Wrote 0 postings to {destination}.")
        return

    terminal.success(f"{result.summary()} -> {destination}")
    typer.echo(f"Wrote {result.postings} postings to {destination}.")

    if run:
        execute_pipeline(destination, concurrency, prompts, timeout)
    else:
        terminal.info(f"Score them with: lead-pipeline run {destination} --prompts {prompts}")


@app.command(name="profile")
def profile_command(
    source: Annotated[
        str,
        typer.Argument(help="A CV (.pdf, .docx, .txt, .md) or a public profile URL."),
    ],
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Where to write. Default: config/<name>.yaml"),
    ] = None,
    template: Annotated[
        Path,
        typer.Option("--template", help="Profile to copy the signal tables from."),
    ] = DEFAULT_PROFILE,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print the drafted profile without writing it.")
    ] = False,
    force: Annotated[
        bool, typer.Option("--force", help="Overwrite the output file if it exists.")
    ] = False,
    run: Annotated[
        bool, typer.Option("--run", help="Search LinkedIn with the new profile straight away.")
    ] = False,
) -> None:
    """Build a `gigs` search profile from a CV. One LLM call; `gigs` itself uses none."""
    settings = configure()
    require_api_key(settings)

    terminal.section("1. Reading the CV")
    try:
        text = read_source(source, settings.request_timeout, settings.user_agent)
    except ResumeError as exc:
        terminal.error(str(exc))
        raise typer.Exit(code=1) from exc
    terminal.info(f"{len(text):,} characters from {source}")

    terminal.section("2. Drafting the search profile")
    terminal.info(f"Model: {settings.describe_llm()}")
    llm = create_client(
        settings.llm_provider,
        settings.llm_api_key or "",
        settings.llm_model,
        settings.llm_base_url,
        settings.request_timeout,
    )
    try:
        draft = build_profile(llm, settings.resolve(PROFILE_PROMPT), text)
    except Exception as exc:
        terminal.error(f"Could not draft a profile: {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        llm.close()

    if dry_run:
        typer.echo(preview(draft))
        return

    default_name = f"profile-{_slugify(draft.name)}.yaml"
    destination = output or settings.resolve(Path("config")) / default_name
    if destination.exists() and not force:
        terminal.error(f"{destination} already exists. Pass --force to overwrite it.")
        raise typer.Exit(code=1)

    try:
        built = write_profile(draft, source, destination, settings.resolve(template))
    except ResumeError as exc:
        terminal.error(str(exc))
        raise typer.Exit(code=1) from exc

    terminal.success(f"{describe_profile(built)} -> {destination}")

    table = Table(title="Skills, by weight")
    for column in ("Weight", "Skill", "Matches on"):
        table.add_column(column, overflow="fold")
    for skill in sorted(draft.skills, key=lambda s: -s.weight):
        table.add_row(str(skill.weight), skill.key, ", ".join(skill.aliases[:8]))
    terminal.print_table(table)

    terminal.info("Searches: " + "; ".join(draft.search_terms))
    typer.echo(f"Read it, edit anything wrong, then: lead-pipeline gigs -p {destination}")

    if run:
        gigs(profile_path=destination)


def _slugify(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return cleaned[:40] or "unnamed"


@app.command()
def gigs(
    terms: Annotated[
        str,
        typer.Option("--terms", "-t", help="Comma list of searches. Default: the profile's."),
    ] = "",
    locations: Annotated[
        str | None,
        typer.Option(
            "--locations",
            help='Comma list of locations. Pass "" for no location filter. '
            "Default: the profile's.",
        ),
    ] = None,
    profile_path: Annotated[
        Path, typer.Option("--profile", "-p", help="Profile YAML to match against.")
    ] = DEFAULT_PROFILE,
    boards: Annotated[
        str,
        typer.Option(
            "--boards",
            help="Comma list of job boards. Indeed and Google return descriptions "
            "free; LinkedIn costs a request each. Default: linkedin,indeed,google.",
        ),
    ] = ",".join(gigs_default_boards),
    results: Annotated[
        int, typer.Option("--results", "-n", min=10, max=200, help="Postings per search.")
    ] = 100,
    hours_old: Annotated[
        int, typer.Option("--hours-old", min=0, help="Only postings from the last N hours.")
    ] = 0,
    max_details: Annotated[
        int,
        typer.Option(
            "--max-details",
            min=0,
            max=400,
            help="Cap on LinkedIn description fetches — the rate-limited requests.",
        ),
    ] = 150,
    detail_workers: Annotated[
        int, typer.Option("--detail-workers", min=1, max=8, help="Parallel detail fetches.")
    ] = 4,
    new_only: Annotated[
        bool,
        typer.Option(
            "--new-only/--all",
            help="Hide postings already listed by an earlier run in output/. "
            "Matched on company and title, so a repeat counts across boards.",
        ),
    ] = False,
    seen: Annotated[
        list[Path] | None,
        typer.Option(
            "--seen",
            help="A specific earlier CSV to compare against. Repeat for several. "
            "Implies --new-only. Default: every output/gigs-*.csv.",
        ),
    ] = None,
    refresh: Annotated[
        bool, typer.Option("--refresh", help="Ignore cached descriptions and refetch.")
    ] = False,
    proxy: Annotated[
        list[str] | None,
        typer.Option("--proxy", help="Proxy URL to rotate through. Repeat for several."),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Where to write. Default: output/gigs-<stamp>.csv"),
    ] = None,
) -> None:
    """Find long-term freelance contracts across job boards that match your profile."""
    settings = configure()
    try:
        profile = load_profile(settings.resolve(profile_path))
    except GigError as exc:
        terminal.error(str(exc))
        raise typer.Exit(code=1) from exc

    chosen_boards = parse_terms(boards)
    if unknown := [b for b in chosen_boards if b not in gigs_all_boards]:
        terminal.error(
            f"unknown board(s): {', '.join(unknown)}. Known: {', '.join(gigs_all_boards)}"
        )
        raise typer.Exit(code=1)

    spec = spec_from_profile(
        profile,
        terms=parse_terms(terms) or None,
        locations=parse_locations(locations) if locations is not None else None,
        boards=chosen_boards or None,
        results_per_term=results,
        hours_old=hours_old or None,
        max_details=max_details,
        detail_workers=detail_workers,
        refresh_cache=refresh,
        proxies=tuple(proxy or ()) or None,
    ).falling_back_to(settings.scrape_proxies)

    terminal.section(
        f"Searching {', '.join(spec.boards)} for {profile.headline or 'your'} contracts"
    )
    terminal.info(spec.describe())
    if spec.proxies and not proxy:
        terminal.info(f"Using the {len(spec.proxies)} proxy/ies from SCRAPE_PROXIES.")

    destination = output or settings.resolve(settings.output_dir) / gigs_filename()

    # Naming files to compare against is a request to compare, so it turns the
    # filter on by itself rather than silently doing nothing without --new-only.
    compare_to: list[Path] = list(seen or ())
    if not compare_to and new_only:
        compare_to = previous_runs(settings.resolve(settings.output_dir), exclude=destination)
    if compare_to:
        terminal.info(
            f"Hiding anything already listed in {len(compare_to)} earlier run(s): "
            + ", ".join(p.name for p in compare_to[-4:])
        )

    try:
        result, kept = find_gigs(
            spec,
            profile,
            destination,
            settings.resolve(DEFAULT_CACHE),
            seen=compare_to,
        )
    except GigError as exc:
        terminal.error(str(exc))
        terminal.info("LinkedIn blocks datacentre IPs hard. Try --proxy, or fewer terms.")
        raise typer.Exit(code=1) from exc

    for line in result.problems():
        terminal.warning(line)
    if dropped := result.dropped_by_title:
        worst = sorted(dropped.items(), key=lambda kv: -kv[1])[:4]
        terminal.info(
            "Title filter dropped " + ", ".join(f"{n} x '{word}'" for word, n in worst)
        )

    if result.already_seen:
        terminal.info(
            f"{result.already_seen} of {result.found} postings were already reported earlier "
            f"— {result.found - result.already_seen} are new."
        )

    if not kept:
        # "Nothing new" and "nothing good" need different answers, so they get
        # different messages rather than one shrug covering both.
        if result.already_seen == result.found:
            terminal.warning(
                f"No new postings — all {result.found} were already in earlier runs. "
                "Widen search_terms, or pass --all to see them again."
            )
        else:
            terminal.warning(
                f"{result.found} postings, none above {profile.min_score} points. "
                "Lower min_score in the profile, or widen search_terms."
            )
        raise typer.Exit(code=0)

    table = Table(title=f"Top gigs ({result.kept} kept)")
    for column in ("Score", "Title", "Company", "Term", "Why"):
        table.add_column(column, overflow="fold")
    for posting in kept[:15]:
        table.add_row(
            str(posting.score),
            posting.title[:48],
            posting.company[:28],
            f"{posting.duration_months} mo" if posting.duration_months else "-",
            "; ".join(posting.evidence)[:70],
        )
    terminal.print_table(table)

    terminal.success(f"{result.summary()} -> {destination}")
    typer.echo(f"Shortlist: {result.report_path}")


@app.command()
def find(
    query: Annotated[
        str, typer.Argument(help="What to search for, e.g. 'dentists'. Optional for `mca`.")
    ] = "",
    location: LocationOpt = "",
    sources: Annotated[
        str,
        typer.Option(
            "--sources",
            "-s",
            help=(
                "Comma list of directories. See `sources`. Default: Google Maps "
                "through the Places API if GOOGLE_MAPS_API_KEY is set, through "
                "the local scraper if not."
            ),
        ),
        # Left empty rather than resolved here: a Typer default is evaluated
        # at import, before `.env` has been read, so it cannot see the key.
    ] = "",
    limit: Annotated[
        int, typer.Option("--limit", "-n", min=1, max=500, help="Businesses to keep.")
    ] = 60,
    country: Annotated[str, typer.Option("--country", help="Two-letter region code.")] = "in",
    without_website: Annotated[
        bool,
        typer.Option(
            "--without-website",
            help="Keep only businesses with no website — the strongest web-dev lead.",
        ),
    ] = False,
    file: Annotated[
        Path | None,
        typer.Option("--file", "-f", help="Register file for `mca`. Default: newest in input/."),
    ] = None,
    since_days: Annotated[
        int,
        typer.Option("--since-days", min=0, help="`mca`: ignore older registrations. 0 = any."),
    ] = 180,
    proxy: Annotated[
        list[str] | None, typer.Option("--proxy", help="Proxy URL. Repeat for several.")
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Where to write. Default: input/<name>.csv"),
    ] = None,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Skip the cost confirmation.")
    ] = False,
    run: Annotated[bool, typer.Option("--run", help="Score the results straight away.")] = False,
    concurrency: Concurrency = DEFAULT_CONCURRENCY,
    prompts: PromptsOpt = "default",
    timeout: TimeoutOpt = DEFAULT_FILE_TIMEOUT_MINUTES,
) -> None:
    """Find local businesses in directories. A business with no website is a lead."""
    settings = configure()
    try:
        chosen = parse_sources(sources)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--sources") from None
    if not query.strip() and (demanding := needs_query(chosen)):
        raise typer.BadParameter(
            f"{', '.join(demanding)} cannot search without one", param_hint="QUERY"
        )

    spec = DirectorySpec(
        query=query,
        location=location,
        sources=chosen,
        limit=limit,
        country=country,
        without_website=without_website,
        path=str(file) if file else "",
        folder=str(settings.resolve(Path("input"))),
        since_days=since_days or None,
        proxies=tuple(proxy or ()) or tuple(settings.scrape_proxies),
    )

    terminal.section("1. Searching directories")
    terminal.info(spec.describe())
    if "google_maps" in chosen:
        if not places.api_key():
            terminal.warning(
                f"{places.API_KEY_ENV} is not set — Google Maps will be skipped. "
                "Add it to .env to use the best source."
            )
        else:
            requests = places.estimate_requests(limit)
            terminal.info(
                f"Google Maps: about {requests} billable request(s), "
                f"~${places.estimate_cost(limit):.2f} "
                f"(first 1,000 requests a month are free)."
            )
            if not yes and not typer.confirm("Run the search?", default=True):
                raise typer.Exit(code=0)
    if "google_maps_scrape" in chosen:
        # Free, so there is nothing to confirm — but it drives a browser,
        # and a silent two-minute wait reads as a hang.
        if not scraperbin.installed():
            terminal.info(
                "The Google Maps scraper is not here yet — fetching it first, "
                "one-off, 74 MB into vendor/. No key and no account needed."
            )
        seconds = mapscrape.estimate_seconds(spec)
        terminal.info(
            f"Google Maps (scraped): free, up to about "
            f"{seconds // 60}m{seconds % 60:02d}s"
            + (", collecting emails" if mapscrape.wants_email(spec) else "")
            + "."
        )

    destination = output or settings.resolve(Path("input")) / directory_filename(spec)
    try:
        result = find_businesses(spec, destination)
    except DirectoryError as exc:
        terminal.error(str(exc))
        raise typer.Exit(code=1) from exc

    for line in result.problems():
        terminal.warning(line)
    if not result.found:
        terminal.warning("Nothing matched. Widen the search, or drop --without-website.")
        typer.echo(f"Wrote 0 businesses to {destination}.")
        return

    terminal.success(f"{result.summary()} -> {destination}")
    typer.echo(f"Wrote {result.found} businesses to {destination}.")

    if run:
        execute_pipeline(destination, concurrency, prompts, timeout)
    else:
        terminal.info(f"Score them with: lead-pipeline run {destination} --prompts {prompts}")


@app.command(name="sources")
def sources_command() -> None:
    """List the directories `find --sources` accepts."""
    table = Table(title="Directory sources", box=None, pad_edge=False)
    table.add_column("")
    table.add_column("Name", style="bold")
    table.add_column("About")
    chosen_by_default = default_sources()
    for name, about in available_sources():
        mark = "[green]*[/green]" if name in chosen_by_default else " "
        table.add_row(mark, name, about)
    terminal.print_table(table)
    terminal.info("[green]*[/green] = used when --sources is not given")
    if places.api_key():
        terminal.success(f"{places.API_KEY_ENV} is set.")
    else:
        terminal.warning(f"{places.API_KEY_ENV} is not set — google_maps cannot run.")
    if scraperbin.installed():
        terminal.success(f"Scraper binary {scraperbin.describe()}.")
    elif scraperbin.auto_install_allowed():
        terminal.info(
            f"Scraper binary {scraperbin.describe()} — the first "
            "google_maps_scrape search fetches it (74 MB, one-off)."
        )
    else:
        terminal.warning(
            f"Scraper binary {scraperbin.describe()} — google_maps_scrape cannot "
            f"run with {scraperbin.AUTO_ENV} off. Fetch it with "
            "`lead-pipeline scraper install`."
        )
    terminal.info("Example: lead-pipeline find dentists -l Mohali --without-website")


scraper_app = typer.Typer(
    no_args_is_help=True,
    help="The bundled Google Maps scraper binary, used by `find -s google_maps_scrape`.",
)
app.add_typer(scraper_app, name="scraper")


@scraper_app.command(name="status")
def scraper_status() -> None:
    """Say whether the scraper binary is installed, and where."""
    configure()
    terminal.section("Google Maps scraper")
    if scraperbin.installed():
        target = scraperbin.path()
        size = target.stat().st_size / 1e6
        terminal.success(f"v{scraperbin.VERSION} installed — {target} ({size:.0f} MB)")
    else:
        terminal.warning(f"Not installed — would go to {scraperbin.path()}")
        terminal.info("Fetch it with: lead-pipeline scraper install")


@scraper_app.command(name="install")
def scraper_install(
    force: Annotated[
        bool, typer.Option("--force", help="Fetch again even if it is already there.")
    ] = False,
) -> None:
    """Download the pinned scraper binary into vendor/ and verify it."""
    configure()
    terminal.section("Installing the Google Maps scraper")
    if scraperbin.installed() and not force:
        terminal.success(f"Already installed at {scraperbin.path()}. --force to refetch.")
        return

    terminal.info(
        f"{scraperbin.asset_name()} from github.com/{scraperbin.REPO}, "
        "checked against its published SHA-256."
    )
    progress = terminal.make_progress(100, "Downloading")
    with progress:
        task_id = progress.add_task("Downloading the scraper", total=100)

        def on_progress(done: int, total: int) -> None:
            progress.update(task_id, completed=int(done * 100 / total) if total else 0)

        try:
            target = scraperbin.install(on_progress=on_progress)
        except ScraperBinaryError as exc:
            terminal.error(str(exc))
            raise typer.Exit(code=1) from exc

    terminal.success(f"Installed {target}")
    terminal.info(
        "The first search also downloads a browser (~400 MB, once) into "
        "~/.cache/ms-playwright. The scraper does that itself."
    )


@scraper_app.command(name="remove")
def scraper_remove() -> None:
    """Delete the downloaded scraper binary."""
    configure()
    try:
        if scraperbin.remove():
            terminal.success("Removed the scraper binary.")
        else:
            terminal.info("Nothing to remove.")
    except ScraperBinaryError as exc:
        terminal.error(str(exc))
        raise typer.Exit(code=1) from exc


@app.command(name="countries")
def countries_command() -> None:
    """List the countries `scrape --country` accepts."""
    names = supported_countries()
    terminal.section("Countries JobSpy accepts")
    terminal.print_columns(names)
    terminal.info(f"{len(names)} names, aliases included.")
    terminal.warning(
        "This only reaches indeed, glassdoor and seek — but an unsupported value "
        "fails the whole scrape, so leave it at the default for other boards."
    )
    terminal.info("Regional boards set their own region: bdjobs is Bangladesh, "
                  "hellowork is France, bayt is the Middle East, naukri is India.")


@app.command()
def boards() -> None:
    """List the job boards `scrape --boards` accepts."""
    table = Table(title="Job boards", box=None, pad_edge=False)
    table.add_column("")
    table.add_column("Name", style="bold")
    table.add_column("Notes")
    # Measured live on 30 Nov 2026, 8 postings per board.
    notes = {
        "indeed": "[green]best[/green] — the only board with descriptions in the search",
        "glassdoor": "[green]works[/green] — set --country",
        "seek": "[green]works[/green] with --descriptions; SEEK, JobStreet, Jobsdb",
        "bdjobs": "[green]works[/green] with --descriptions; Bangladesh",
        "linkedin": "works, but rate-limits hard — use a proxy",
        "naukri": "[yellow]no leads[/yellow] — profile pages only, no address published",
        "bayt": "[yellow]no leads[/yellow] — profile pages only, no address published",
        "hellowork": "[yellow]no leads[/yellow] — profile pages only, no address published",
        "zip_recruiter": "[red]failing[/red] — responds 307",
        "google": "[red]failing[/red] — returns no job data",
    }
    for name in ALL_BOARDS:
        mark = "[green]*[/green]" if name in DEFAULT_BOARDS else " "
        table.add_row(mark, name, notes.get(name, ""))
    terminal.print_table(table)
    terminal.info(f"[green]*[/green] = asked when --boards is not given ({BOARDS_DEFAULT})")
    best = ",".join(RECOMMENDED_BOARDS[:3])
    terminal.success(f"Measured best combination: -b {best} --descriptions")
    terminal.info("Example: lead-pipeline scrape 'react developer' -l Chicago -b indeed,linkedin")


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