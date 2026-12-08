"""Google Maps through the bundled scraper binary.

No network and no Google: `MAPS_SCRAPER_BIN` points at a stub executable
that writes the CSV the real one would write. So what is under test is the
subprocess call, the arguments it builds, and the column mapping.
"""

import os
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from src import scraperbin
from src.directory import (
    DirectoryError,
    DirectorySpec,
    default_sources,
    find,
    parse_sources,
)
from src.sources import mapscrape

SPEC = DirectorySpec(query="dentists", location="Mohali", sources=("google_maps_scrape",))

HEADER = (
    "input_id,link,title,category,address,open_hours,popular_times,website,phone,"
    "plus_code,review_count,review_rating,reviews_per_rating,latitude,longitude,cid,"
    "status,descriptions,reviews_link,thumbnail,timezone,price_range,data_id,"
    "street_view_url,place_id,images,reservations,order_online,menu,owner,"
    "complete_address,credit_cards_accepted,about,user_reviews,user_reviews_extended,"
    "emails,review_collection"
)

# A stand-in for the 74 MB Go binary: same contract, nothing else. It
# records the argv it was given so a test can assert on the flags, copies
# whatever CSV the test asked for to -results, and can fail or hang on cue.
#
# Plain /bin/sh rather than a Python shebang: this project's interpreter
# path contains a space, and a shebang line cannot.
STUB = """#!/bin/sh
printf '%s\\n' "$@" > '{argv_log}'
sleep {sleep}
if [ {exit_code} -ne 0 ]; then
  printf '%s' '{stderr}' >&2
  exit {exit_code}
fi
prev=''
out=''
for arg in "$@"; do
  if [ "$prev" = '-results' ]; then out="$arg"; fi
  prev="$arg"
done
if [ -s '{body_file}' ] && [ -n "$out" ]; then cp '{body_file}' "$out"; fi
"""


@pytest.fixture
def scraper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Install a stub binary. Returns a reader for the argv it was run with."""
    argv_log = tmp_path / "argv.txt"

    def install(
        body: str = "", *, exit_code: int = 0, stderr: str = "", sleep: float = 0.0
    ) -> Any:
        body_file = tmp_path / "body.csv"
        body_file.write_text(body)
        binary = tmp_path / "stub-scraper"
        binary.write_text(
            STUB.format(
                argv_log=argv_log,
                body_file=body_file,
                exit_code=exit_code,
                stderr=stderr,
                sleep=sleep,
            )
        )
        binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv(scraperbin.BIN_ENV, str(binary))

        def argv() -> list[str]:
            return argv_log.read_text().split("\n") if argv_log.exists() else []

        return argv

    return install


def _row(
    title: str,
    *,
    website: str = "",
    phone: str = "",
    status: str = "",
    emails: str = "",
    city: str = "Mohali",
) -> str:
    """One CSV row, filled only in the dozen columns a Listing reads."""
    cells = [""] * 37
    cells[1] = "https://maps.google.com/?cid=1"
    cells[2] = title
    cells[3] = "Restaurant"
    cells[4] = "SCO 12, Phase 7, Mohali, Punjab 160055, India"
    cells[7] = website
    cells[8] = phone
    cells[10] = "412"
    cells[11] = "4.300000"
    cells[16] = status
    cells[30] = f'{{""city"": ""{city}"", ""state"": ""Punjab""}}'
    cells[35] = emails
    return ",".join(f'"{c}"' for c in cells)


def _csv(*rows: str) -> str:
    return "\n".join([HEADER, *rows])


# -- the happy path -------------------------------------------------------


def test_a_scraped_search_writes_the_businesses_it_found(
    tmp_path: Path, scraper: Any
) -> None:
    scraper(_csv(_row("Sharma Dhaba"), _row("Dental Care", website="https://d.example")))

    result = find(SPEC, tmp_path / "biz.csv")

    assert result.found == 2
    assert result.no_website == 1
    assert result.per_source == {"google_maps_scrape": 2}


def test_the_scraper_is_run_with_one_query_and_a_depth_that_covers_the_limit(
    tmp_path: Path, scraper: Any
) -> None:
    argv = scraper(_csv(_row("Sharma Dhaba")))

    find(replace(SPEC, limit=60), tmp_path / "biz.csv")

    flags = argv()
    assert flags[flags.index("-depth") + 1] == "3", "three scrolls of ~20 results each"
    assert flags[flags.index("-lang") + 1] == "en"
    queries = Path(flags[flags.index("-input") + 1])
    assert queries.name == "queries.txt"


def test_the_query_and_town_become_one_maps_search() -> None:
    assert mapscrape.query_for(SPEC) == "dentists in Mohali"
    assert mapscrape.query_for(DirectorySpec(query="dentists")) == "dentists"


def test_proxies_are_handed_to_the_scraper_not_used_for_it(tmp_path: Path) -> None:
    """The proxies are for Google. Nothing here makes an HTTP call of its own."""
    spec = replace(SPEC, proxies=("http://a.test:1", "http://b.test:2"))
    argv = mapscrape.command(spec, Path("/bin/scraper"), Path("q.txt"), Path("out.csv"))

    assert argv[argv.index("-proxies") + 1] == "http://a.test:1,http://b.test:2"


# -- reading the CSV ------------------------------------------------------


def test_the_scraped_columns_land_in_the_right_fields(tmp_path: Path, scraper: Any) -> None:
    scraper(_csv(_row("Sharma Dhaba", phone="+91 98765 43210", emails="a@b.test")))

    listing = find(SPEC, tmp_path / "biz.csv").listings[0]

    assert listing.company == "Sharma Dhaba"
    assert listing.phone == "+91 98765 43210"
    assert listing.email == "a@b.test", "the column the Places API will never have"
    assert listing.city == "Mohali", "taken from complete_address, not guessed"
    assert listing.rating == 4.3
    assert listing.reviews == 412


def test_the_city_comes_from_the_split_address_not_the_one_line_one(
    tmp_path: Path, scraper: Any
) -> None:
    """Verbatim from a live scrape on 1 Dec 2026.

    The one-line address has no country on the end, unlike the Places API's
    formattedAddress, so the positional guess `places` makes would read the
    sector as the town. `complete_address` has it split out already.
    """
    cells = [""] * 37
    cells[2] = "Tooth Care Dental Clinic Mohali"
    cells[4] = "House No - 664, Sector 69, Sahibzada Ajit Singh Nagar, Punjab 160062"
    cells[30] = (
        '{""borough"":""Sector 69"",""street"":""House No - 664"",'
        '""city"":""Sahibzada Ajit Singh Nagar"",""postal_code"":""160062"",'
        '""state"":""Punjab"",""country"":""IN""}'
    )
    scraper(_csv(",".join(f'"{c}"' for c in cells)))

    listing = find(SPEC, tmp_path / "biz.csv").listings[0]

    assert listing.city == "Sahibzada Ajit Singh Nagar", "not 'Sector 69'"


def test_a_business_with_no_split_address_still_gets_a_city(
    tmp_path: Path, scraper: Any
) -> None:
    cells = [""] * 37
    cells[2] = "Sharma Dhaba"
    cells[4] = "SCO 12, Phase 7, Mohali, Punjab 160055, India"
    scraper(_csv(",".join(f'"{c}"' for c in cells)))

    assert find(SPEC, tmp_path / "biz.csv").listings[0].city == "Mohali"


def test_only_the_first_of_several_emails_is_kept(tmp_path: Path, scraper: Any) -> None:
    """The scraper joins every address it found; a Lead has room for one."""
    scraper(_csv(_row("Sharma Dhaba", emails="info@b.test, sales@b.test")))

    assert find(SPEC, tmp_path / "biz.csv").listings[0].email == "info@b.test"


def test_a_closed_business_is_not_a_lead(tmp_path: Path, scraper: Any) -> None:
    scraper(
        _csv(
            _row("Sharma Dhaba"),
            _row("Gone Dental", status="Permanently closed"),
            _row("Also Gone", status="CLOSED"),
        )
    )

    assert find(SPEC, tmp_path / "biz.csv").found == 1


def test_a_search_that_matched_nothing_is_not_an_error(tmp_path: Path, scraper: Any) -> None:
    """The scraper writes no results file at all when nothing matched."""
    scraper("")

    assert find(SPEC, tmp_path / "biz.csv").found == 0


def test_a_changed_csv_format_is_called_out_by_name(tmp_path: Path, scraper: Any) -> None:
    scraper("name,url\nSharma Dhaba,https://x.test")

    with pytest.raises(DirectoryError, match="title"):
        find(SPEC, tmp_path / "biz.csv")


# -- failing loudly -------------------------------------------------------


def test_a_missing_binary_is_fetched_rather_than_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole point: a fresh machine searches without an install step."""
    monkeypatch.delenv(scraperbin.BIN_ENV, raising=False)
    monkeypatch.delenv(scraperbin.AUTO_ENV, raising=False)
    monkeypatch.chdir(tmp_path)  # no vendor/ here
    asked: list[Path] = []

    def fake_install(base_dir: Path | None = None, on_progress: Any = None) -> Path:
        target = scraperbin.path(base_dir)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("#!/bin/sh\nexit 0\n")
        target.chmod(target.stat().st_mode | stat.S_IXUSR)
        asked.append(target)
        return target

    monkeypatch.setattr(scraperbin, "install", fake_install)
    find(SPEC, tmp_path / "biz.csv")

    assert asked, "the search should have fetched the binary itself"


def test_a_second_search_does_not_fetch_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scraper: Any
) -> None:
    scraper("")  # already installed, via the BIN_ENV override
    monkeypatch.delenv(scraperbin.AUTO_ENV, raising=False)
    monkeypatch.setattr(
        scraperbin,
        "install",
        lambda *a, **k: pytest.fail("installed already — nothing to fetch"),
    )

    find(SPEC, tmp_path / "biz.csv")


def test_the_automatic_fetch_can_be_switched_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`MAPS_SCRAPER_AUTO_INSTALL=0` for anyone who wants the 74 MB deliberate."""
    monkeypatch.delenv(scraperbin.BIN_ENV, raising=False)
    monkeypatch.setenv(scraperbin.AUTO_ENV, "0")
    monkeypatch.chdir(tmp_path)

    with pytest.raises(DirectoryError, match="scraper install"):
        find(SPEC, tmp_path / "biz.csv")


def test_a_bad_bin_override_blames_the_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(scraperbin.BIN_ENV, str(tmp_path / "nowhere"))

    with pytest.raises(DirectoryError, match=scraperbin.BIN_ENV):
        find(SPEC, tmp_path / "biz.csv")


def test_a_scraper_that_exits_badly_shows_what_it_said(
    tmp_path: Path, scraper: Any
) -> None:
    scraper("", exit_code=3, stderr="playwright: could not launch chromium")

    with pytest.raises(DirectoryError, match="could not launch chromium"):
        find(SPEC, tmp_path / "biz.csv")


def test_a_scrape_that_never_finishes_is_stopped(
    tmp_path: Path, scraper: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAPS_SCRAPER_MAX_MINUTES", "0.002")
    scraper(_csv(_row("Sharma Dhaba")), sleep=5)

    with pytest.raises(DirectoryError, match="was stopped"):
        find(SPEC, tmp_path / "biz.csv")


def test_a_search_with_no_query_does_not_run_the_scraper(
    tmp_path: Path, scraper: Any
) -> None:
    argv = scraper("")

    with pytest.raises(DirectoryError, match="Enter what to search for"):
        find(DirectorySpec(query="", sources=("google_maps_scrape",)), tmp_path / "biz.csv")
    assert argv() == []


# -- the knobs ------------------------------------------------------------


def test_emails_are_not_collected_when_the_sites_are_about_to_be_discarded(
    tmp_path: Path, scraper: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--without-website keeps only businesses with no site, and an email is
    only ever found by visiting one."""
    monkeypatch.delenv("MAPS_SCRAPER_EMAIL", raising=False)
    argv = scraper(_csv(_row("Sharma Dhaba")))

    find(SPEC, tmp_path / "biz.csv")
    assert "-email" in argv()

    find(replace(SPEC, without_website=True), tmp_path / "biz2.csv")
    assert "-email" not in argv()

    monkeypatch.setenv("MAPS_SCRAPER_EMAIL", "1")
    find(replace(SPEC, without_website=True), tmp_path / "biz3.csv")
    assert "-email" in argv(), "the override wins over the inference"


def test_depth_tracks_the_limit_and_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MAPS_SCRAPER_DEPTH", raising=False)

    assert mapscrape.depth_for(1) == 1
    assert mapscrape.depth_for(60) == 3
    assert mapscrape.depth_for(5_000) == mapscrape.MAX_DEPTH

    monkeypatch.setenv("MAPS_SCRAPER_DEPTH", "3")
    assert mapscrape.depth_for(500) == 3


def test_the_wait_can_be_stated_up_front(monkeypatch: pytest.MonkeyPatch) -> None:
    """It costs nothing and takes minutes — the opposite of the Places API.

    Pinned against live searches on 1 Dec 2026: 20 businesses without email
    took 57s, 20 with email took 84s. The estimate must not be under
    either, or it reads as a hang.
    """
    monkeypatch.delenv("MAPS_SCRAPER_DEPTH", raising=False)
    monkeypatch.setenv("MAPS_SCRAPER_EMAIL", "0")
    assert mapscrape.estimate_seconds(DirectorySpec(query="x", limit=20)) >= 57

    monkeypatch.setenv("MAPS_SCRAPER_EMAIL", "1")
    assert mapscrape.estimate_seconds(DirectorySpec(query="x", limit=20)) >= 84


def test_collecting_emails_is_the_slow_part_and_is_said_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MAPS_SCRAPER_DEPTH", raising=False)
    spec = DirectorySpec(query="x", limit=40)

    monkeypatch.setenv("MAPS_SCRAPER_EMAIL", "0")
    without = mapscrape.estimate_seconds(spec)
    monkeypatch.setenv("MAPS_SCRAPER_EMAIL", "1")

    assert mapscrape.estimate_seconds(spec) > without


# -- the default source ---------------------------------------------------


def test_the_default_source_follows_whichever_google_road_is_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defaulting to the paid API with no key set means a bare `find` fails."""
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    assert default_sources() == ("google_maps_scrape",)
    assert parse_sources("") == ("google_maps_scrape",)

    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", "test-key")
    assert default_sources() == ("google_maps",)
    assert parse_sources("") == ("google_maps",)


# -- the dashboard --------------------------------------------------------


def _home(**settings: Any) -> str:
    import tempfile

    from fastapi.testclient import TestClient

    from src.settings import Settings
    from src.web.app import create_app

    base = Path(tempfile.mkdtemp())
    return TestClient(create_app(Settings(base_dir=base, **settings))).get("/").text


def test_the_form_ticks_the_google_source_that_can_actually_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-ticking the paid API with no key set means the first search fails."""
    import re

    monkeypatch.delenv(scraperbin.BIN_ENV, raising=False)
    pattern = r'name="sources" value="([a-z_]+)"\s*\n?\s*checked'

    assert re.findall(pattern, _home()) == ["google_maps_scrape"]
    assert re.findall(pattern, _home(maps_api_key="test-key")) == ["google_maps"]


def test_the_dashboard_offers_to_install_the_scraper_when_it_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing about this source should need a terminal."""
    monkeypatch.delenv(scraperbin.BIN_ENV, raising=False)
    page = _home()

    assert 'action="/scraper/install"' in page
    assert "Get the scraper now" in page
    assert "the first search fetches it by itself" in page


def test_the_dashboard_says_the_scraper_is_ready_once_it_is(
    tmp_path: Path, scraper: Any
) -> None:
    scraper("")  # points MAPS_SCRAPER_BIN at a runnable stub

    page = _home()

    assert "Scraper ready" in page
    assert "Get the scraper now" not in page


def test_a_search_fetches_the_scraper_instead_of_refusing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing binary is a download the run reports, not a dead end.

    The download is stubbed into a failure, because what is under test is
    that the search *starts* and that the fetch is wired to the run's own
    progress — not that GitHub is reachable from a test machine.
    """
    import json
    import time

    from fastapi.testclient import TestClient

    from src.settings import Settings
    from src.web.app import create_app

    monkeypatch.delenv(scraperbin.BIN_ENV, raising=False)
    monkeypatch.delenv(scraperbin.AUTO_ENV, raising=False)

    def fake_ensure(base_dir: Any = None, on_progress: Any = None) -> Path:
        if on_progress:
            on_progress(37_000_000, 74_000_000)
        raise scraperbin.ScraperBinaryError("github said no")

    monkeypatch.setattr(scraperbin, "ensure", fake_ensure)
    client = TestClient(create_app(Settings(base_dir=tmp_path)))

    response = client.post(
        "/find",
        data={"query": "dentists", "sources": ["google_maps_scrape"]},
        follow_redirects=False,
    )
    assert response.status_code == 303, "started, not refused on the form"
    run_id = response.headers["location"].split("/")[-1]

    state_file = tmp_path / "uploads" / run_id / "run.json"
    for _ in range(100):
        if state_file.exists() and json.loads(state_file.read_text())["status"] == "error":
            break
        time.sleep(0.05)

    state = json.loads(state_file.read_text())
    assert "github said no" in state["error"]
    assert "74 MB) — 50%" in state["scrape_note"], "the download showed as progress"


# -- the binary itself ----------------------------------------------------


def test_the_asset_name_matches_what_the_project_publishes() -> None:
    """Pinned against the v1.30.1 release listing."""
    assert (
        scraperbin.asset_name("linux", "x86_64")
        == f"google_maps_scraper-{scraperbin.VERSION}-linux-amd64"
    )
    assert (
        scraperbin.asset_name("darwin", "arm64")
        == f"google_maps_scraper-{scraperbin.VERSION}-darwin-arm64"
    )
    assert scraperbin.asset_name("win32", "AMD64").endswith("-windows-amd64.exe")


def test_an_unsupported_machine_says_so_instead_of_guessing() -> None:
    with pytest.raises(scraperbin.ScraperBinaryError, match="freebsd"):
        scraperbin.asset_name("freebsd", "x86_64")
    with pytest.raises(scraperbin.ScraperBinaryError, match="riscv64"):
        scraperbin.asset_name("linux", "riscv64")


def test_the_binary_lives_in_the_repo_unless_told_otherwise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(scraperbin.BIN_ENV, raising=False)
    target = scraperbin.path(tmp_path)

    assert target.parent == tmp_path / "vendor"
    assert scraperbin.VERSION in target.name, "versioned, so a bump refetches"

    monkeypatch.setenv(scraperbin.BIN_ENV, "/opt/mine/scraper")
    assert scraperbin.path(tmp_path) == Path("/opt/mine/scraper")


def test_installed_means_present_and_runnable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(scraperbin.BIN_ENV, raising=False)
    assert scraperbin.installed(tmp_path) is False

    target = scraperbin.path(tmp_path)
    target.parent.mkdir()
    target.write_text("#!/bin/sh\n")
    assert scraperbin.installed(tmp_path) is False, "present but not executable"

    target.chmod(target.stat().st_mode | stat.S_IXUSR)
    assert scraperbin.installed(tmp_path) is True


def test_a_binary_that_fails_its_checksum_is_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This downloads an executable and runs it; a mismatch is a hard stop."""
    import httpx

    monkeypatch.delenv(scraperbin.BIN_ENV, raising=False)
    name = scraperbin.asset_name()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("checksums.txt"):
            return httpx.Response(200, text=f"{'0' * 64}  {name}\n")
        return httpx.Response(200, content=b"not the real binary")

    _patch_httpx(monkeypatch, httpx.MockTransport(handler))

    with pytest.raises(scraperbin.ScraperBinaryError, match="checksum"):
        scraperbin.install(tmp_path)

    assert not scraperbin.path(tmp_path).exists(), "nothing half-written left behind"


def test_an_unlisted_asset_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    monkeypatch.delenv(scraperbin.BIN_ENV, raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="deadbeef  some-other-file\n")

    _patch_httpx(monkeypatch, httpx.MockTransport(handler))

    with pytest.raises(scraperbin.ScraperBinaryError, match="does not vouch"):
        scraperbin.install(tmp_path)


def test_a_verified_binary_is_installed_and_made_runnable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    import httpx

    monkeypatch.delenv(scraperbin.BIN_ENV, raising=False)
    payload = b"#!/bin/sh\necho stub\n"
    digest = hashlib.sha256(payload).hexdigest()
    name = scraperbin.asset_name()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("checksums.txt"):
            return httpx.Response(200, text=f"{digest}  {name}\n")
        return httpx.Response(200, content=payload)

    _patch_httpx(monkeypatch, httpx.MockTransport(handler))
    seen: list[tuple[int, int]] = []

    target = scraperbin.install(tmp_path, on_progress=lambda d, t: seen.append((d, t)))

    assert target.read_bytes() == payload
    assert os.access(target, os.X_OK)
    assert scraperbin.installed(tmp_path)
    assert seen, "progress is reported, so the dashboard can show a bar"


def test_ensure_installs_once_and_then_gets_out_of_the_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(scraperbin.BIN_ENV, raising=False)
    monkeypatch.delenv(scraperbin.AUTO_ENV, raising=False)
    calls: list[Path] = []

    def fake_install(base_dir: Path | None = None, on_progress: Any = None) -> Path:
        target = scraperbin.path(base_dir)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("#!/bin/sh\nexit 0\n")
        target.chmod(target.stat().st_mode | stat.S_IXUSR)
        calls.append(target)
        return target

    monkeypatch.setattr(scraperbin, "install", fake_install)

    first = scraperbin.ensure(tmp_path)
    second = scraperbin.ensure(tmp_path)

    assert first == second == scraperbin.path(tmp_path)
    assert len(calls) == 1, "the second caller uses what the first fetched"


def test_ensure_will_not_fetch_a_binary_someone_else_manages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`MAPS_SCRAPER_BIN` is a promise to supply it; a wrong path is a typo."""
    monkeypatch.setenv(scraperbin.BIN_ENV, str(tmp_path / "nowhere"))
    monkeypatch.delenv(scraperbin.AUTO_ENV, raising=False)
    monkeypatch.setattr(
        scraperbin, "install", lambda *a, **k: pytest.fail("must not download")
    )

    with pytest.raises(scraperbin.ScraperBinaryError, match=scraperbin.BIN_ENV):
        scraperbin.ensure(tmp_path)


def _patch_httpx(monkeypatch: pytest.MonkeyPatch, transport: Any) -> None:
    import httpx

    real = httpx.Client

    def fake(**kwargs: Any) -> httpx.Client:
        kwargs.pop("proxy", None)
        return real(transport=transport, **kwargs)

    monkeypatch.setattr(httpx, "Client", fake)
