from __future__ import annotations

import sys

from loguru import logger
from rich.console import Console
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)

_console = Console(stderr=True)


def configure_terminal_logging(quiet: bool) -> None:
    if quiet:
        return
    logger.add(
        sys.stderr,
        level="INFO",
        format="<green>{time:HH:mm:ss}</green> | <level>{level: <7}</level> | {message}",
        colorize=True,
    )


def make_progress(total: int, description: str) -> Progress:
    return Progress(
        SpinnerColumn(),
        TextColumn("[bold]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        TimeElapsedColumn(),
        console=_console,
        transient=False,
    )


def info(message: str) -> None:
    # Escape the bracket: Rich would otherwise read "[i]" as an italic tag.
    _console.print(f"[cyan]\\[i][/cyan] {message}")


def success(message: str) -> None:
    _console.print(f"[bold green][+][/bold green] {message}")


def warning(message: str) -> None:
    _console.print(f"[bold yellow][!][/bold yellow] {message}")


def error(message: str) -> None:
    _console.print(f"[bold red][x][/bold red] {message}")


def section(title: str) -> None:
    _console.rule(f"[bold]{title}")


def print_columns(names: list[str]) -> None:
    """A long list of short names, laid out in columns rather than one per line."""
    from rich.columns import Columns

    _console.print(Columns(sorted(names), padding=(0, 2), expand=False))


def print_table(table: object) -> None:
    _console.print(table)