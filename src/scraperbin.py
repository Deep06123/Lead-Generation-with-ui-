"""The Google Maps scraper binary, kept inside this repo.

`src.sources.mapscrape` needs gosom/google-maps-scraper to run a search.
That is a Go program, and the project publishes a static binary per
platform — so rather than asking for Docker, a Go toolchain or a service
running in another window, we fetch the one binary into `vendor/` and run
it as a subprocess. Everything the source needs then lives here.

The binary is ~74 MB and is **not** committed: `vendor/` is ignored, and
`install()` fetches it on demand. It is pinned to one version and checked
against the project's own published SHA-256, because this downloads an
executable and runs it.

Nobody has to ask for that download. `ensure()` is what callers use, and
it installs the binary the first time a scrape actually needs it — so a
fresh clone runs a Maps search without an install step. `install()` stays
for the button and the CLI command, which only bring that fetch forward.
Set `MAPS_SCRAPER_AUTO_INSTALL=0` to refuse the automatic one.

First run also costs a browser: the scraper installs Playwright's Chromium
into `~/.cache/ms-playwright` by itself, once, and that is another few
hundred MB. Nothing here does that — the binary does it when it starts.
"""

from __future__ import annotations

import hashlib
import os
import platform
import stat
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path

import httpx
from loguru import logger

VERSION = "1.30.1"
REPO = "gosom/google-maps-scraper"
RELEASE = f"https://github.com/{REPO}/releases/download/v{VERSION}"

BIN_ENV = "MAPS_SCRAPER_BIN"
AUTO_ENV = "MAPS_SCRAPER_AUTO_INSTALL"
VENDOR_DIR = Path("vendor")

DOWNLOAD_TIMEOUT = 300.0
# Big enough that the progress callback is not called on every packet,
# small enough that a stalled download is still visible as a stall.
CHUNK = 1 << 20


class ScraperBinaryError(RuntimeError):
    """The binary could not be found, fetched, or trusted."""


def asset_name(
    system: str | None = None, machine: str | None = None
) -> str:
    """The release asset for this machine, by the project's naming.

    e.g. google_maps_scraper-1.30.1-linux-amd64
    """
    system = (system or sys.platform).lower()
    machine = (machine or platform.machine()).lower()

    oses = {"linux": "linux", "darwin": "darwin", "win32": "windows", "cygwin": "windows"}
    arches = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }
    if (os_name := oses.get(system)) is None:
        raise ScraperBinaryError(
            f"no Google Maps scraper is published for {system}. Build it from "
            f"source at https://github.com/{REPO} and point {BIN_ENV} at it."
        )
    if (arch := arches.get(machine)) is None:
        raise ScraperBinaryError(
            f"no Google Maps scraper is published for {machine}. Build it from "
            f"source at https://github.com/{REPO} and point {BIN_ENV} at it."
        )
    if os_name == "windows" and arch == "arm64":
        raise ScraperBinaryError(
            "the Google Maps scraper publishes no Windows ARM build. Build it "
            f"from source at https://github.com/{REPO} and point {BIN_ENV} at it."
        )

    suffix = ".exe" if os_name == "windows" else ""
    return f"google_maps_scraper-{VERSION}-{os_name}-{arch}{suffix}"


def path(base_dir: Path | None = None) -> Path:
    """Where the binary lives. `MAPS_SCRAPER_BIN` overrides it entirely."""
    if override := os.getenv(BIN_ENV, "").strip():
        return Path(override).expanduser()
    root = base_dir or Path.cwd()
    # Versioned, so a pin bump fetches afresh instead of silently running
    # whatever was downloaded months ago.
    return root / VENDOR_DIR / asset_name()


def installed(base_dir: Path | None = None) -> bool:
    try:
        target = path(base_dir)
    except ScraperBinaryError:
        return False
    return target.is_file() and os.access(target, os.X_OK)


def describe(base_dir: Path | None = None) -> str:
    """One line on where the binary is, or would be. For `sources` and the UI."""
    try:
        target = path(base_dir)
    except ScraperBinaryError as exc:
        return str(exc)
    where = "set by " + BIN_ENV if os.getenv(BIN_ENV, "").strip() else str(target)
    return f"{'installed' if installed(base_dir) else 'not installed'} — {where}"


# --------------------------------------------------------------------------
# Fetching it
# --------------------------------------------------------------------------


def _published_checksum(name: str, client: httpx.Client) -> str:
    """The project's own SHA-256 for this asset, from its checksums.txt."""
    try:
        response = client.get(f"{RELEASE}/checksums.txt")
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise ScraperBinaryError(f"could not fetch the checksums file: {exc}") from None

    for line in response.text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == name:
            return parts[0].lower()
    raise ScraperBinaryError(
        f"{name} is not listed in the v{VERSION} checksums. Refusing to run a "
        "binary this project does not vouch for."
    )


def install(
    base_dir: Path | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    """Fetch the pinned binary into `vendor/`, verify it, make it runnable.

    `on_progress(done_bytes, total_bytes)` is called as it downloads;
    `total` is 0 when the server does not say how big the file is.

    Downloads beside the target and renames into place, so an interrupted
    fetch cannot leave a half-written executable that looks installed.
    """
    if os.getenv(BIN_ENV, "").strip():
        raise ScraperBinaryError(
            f"{BIN_ENV} points at your own binary, so there is nothing to "
            f"install. Unset it to let this project manage one."
        )

    name = asset_name()
    target = path(base_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    logger.info("Fetching {} into {}", name, target.parent)

    digest = hashlib.sha256()
    done = 0
    handle, temp_name = tempfile.mkstemp(dir=target.parent, prefix=".download-")
    temp = Path(temp_name)
    try:
        with httpx.Client(timeout=DOWNLOAD_TIMEOUT, follow_redirects=True) as client:
            expected = _published_checksum(name, client)
            try:
                with client.stream("GET", f"{RELEASE}/{name}") as response:
                    response.raise_for_status()
                    total = int(response.headers.get("content-length") or 0)
                    with os.fdopen(handle, "wb") as out:
                        handle = -1  # fdopen owns it now
                        for chunk in response.iter_bytes(CHUNK):
                            out.write(chunk)
                            digest.update(chunk)
                            done += len(chunk)
                            if on_progress:
                                on_progress(done, total)
            except httpx.HTTPError as exc:
                raise ScraperBinaryError(f"could not download {name}: {exc}") from None

        if (got := digest.hexdigest()) != expected:
            raise ScraperBinaryError(
                f"{name} does not match its published checksum "
                f"({got[:12]}…, expected {expected[:12]}…). Not installing it."
            )

        temp.chmod(temp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        temp.replace(target)
    finally:
        if handle != -1:
            os.close(handle)
        temp.unlink(missing_ok=True)

    logger.info("Installed the Google Maps scraper: {} ({} bytes)", target, done)
    return target


# One download at a time, however many searches ask for it. Two runs
# starting together would otherwise each fetch 74 MB, and the loser's
# rename would land on top of a binary the winner may already be running.
_install_lock = threading.Lock()


def auto_install_allowed() -> bool:
    """Whether a scrape may fetch the binary itself. On unless told otherwise."""
    return os.getenv(AUTO_ENV, "").strip().lower() not in {"0", "false", "no", "off"}


def ensure(
    base_dir: Path | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    """The binary, installing it first if it is not there yet.

    This is what a scrape calls. The common case is a file that already
    exists and a `path()` returned straight away; the first run on a new
    machine pays for one download instead of failing with instructions.

    Raises `ScraperBinaryError` when there is nothing to be done
    automatically — `MAPS_SCRAPER_BIN` set to a path with no binary at it,
    an unsupported platform, a refused auto-install, or a download that
    would not verify.
    """
    target = path(base_dir)  # raises for a platform with no published build
    if installed(base_dir):
        return target

    if override := os.getenv(BIN_ENV, "").strip():
        raise ScraperBinaryError(
            f"{BIN_ENV} points at {override}, and there is no runnable binary "
            f"there. Fix the path, or unset it to let this project fetch one."
        )
    if not auto_install_allowed():
        raise ScraperBinaryError(
            f"the Google Maps scraper is not installed and {AUTO_ENV} is off. "
            f"Fetch it with `lead-pipeline scraper install`, or unset {AUTO_ENV}."
        )

    with _install_lock:
        # Another thread may have finished the download while we waited.
        if installed(base_dir):
            return target
        logger.info("Google Maps scraper missing — fetching it (one-off, ~74 MB)")
        return install(base_dir, on_progress)


def remove(base_dir: Path | None = None) -> bool:
    """Delete the downloaded binary. Returns whether there was one."""
    if os.getenv(BIN_ENV, "").strip():
        raise ScraperBinaryError(f"{BIN_ENV} is set; this project did not install that one.")
    target = path(base_dir)
    if not target.is_file():
        return False
    target.unlink()
    return True
