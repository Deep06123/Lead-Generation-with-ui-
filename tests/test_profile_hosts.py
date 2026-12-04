"""A job board's own page must never be mistaken for a company's website.

This is the worst failure the project can have. When it happens the pipeline
fetches the board, summarises *the board* as though it were the company, and
derives `contact@<the board>` as the address to write to — a confident,
well-written email to an address that does not exist, about a company it
never read.

It happened: SEEK was added as a board, `seek.com` was never added to the
host list, and `au.seek.com/companies/...` was treated as a homepage. These
tests exist so adding the next board cannot repeat it.
"""

import pytest

from src.directory import source_names
from src.jobs import ALL_BOARDS
from src.loader import _is_profile_url

# Every board and directory, with a URL shaped like the ones it really returns.
# Verified against live responses on 30 Nov 2026 where the source was reachable.
BOARD_URLS = {
    "indeed": "https://in.indeed.com/cmp/Hans-Infotech",
    "linkedin": "https://www.linkedin.com/company/acme",
    "zip_recruiter": "https://www.ziprecruiter.com/c/Acme/Jobs",
    "glassdoor": "https://www.glassdoor.co.in/Overview/Working-at-Acme-EI_IE123.htm",
    "google": "",  # Google Jobs links the employer's own site, never a profile
    "bayt": "https://www.bayt.com/en/company/jigsaw-hr-consultants-2215279/",
    "naukri": "https://www.naukri.com/vera-developers-jobs-careers-4309376",
    "bdjobs": "https://jobs.bdjobs.com/jobsearch.asp?fcatId=8",
    "hellowork": "https://www.hellowork.com/fr-fr/entreprises/acme.html",
    "seek": "https://au.seek.com/companies/mvsi-onboard-174968952642139",
}

SOURCE_URLS = {
    "google_maps": "",  # Places returns the company's own site in websiteUri
    "google_maps_scrape": "",  # same field off the same page, scraped

    "mca": "",  # the register publishes no website at all
    "justdial": "https://www.justdial.com/Mohali/Acme-Dental/0172PX172-X172-123",
    "indiamart": "https://www.indiamart.com/acme-industries/",
}


@pytest.mark.parametrize("board", [b for b in ALL_BOARDS if BOARD_URLS[b]])
def test_every_job_board_profile_url_is_recognised(board: str) -> None:
    assert _is_profile_url(BOARD_URLS[board]), (
        f"{board} links its own profile pages, and one would be fetched as a "
        "company homepage. Add its name to loader.PROFILE_BRANDS."
    )


@pytest.mark.parametrize("source", [s for s in SOURCE_URLS if SOURCE_URLS[s]])
def test_every_directory_profile_url_is_recognised(source: str) -> None:
    assert _is_profile_url(SOURCE_URLS[source])


def test_every_board_and_source_is_accounted_for() -> None:
    """A new board must be given a URL here, even if it is an empty string.

    An empty value is a deliberate statement that the source links real
    company sites; a missing key means nobody thought about it.
    """
    assert set(ALL_BOARDS) == set(BOARD_URLS)
    assert set(source_names()) == set(SOURCE_URLS)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.hansinfotech.in",
        "https://acme.example",
        # Company names that merely contain a board's name as a substring.
        # Matching on substrings rather than domain labels rejected these.
        "https://www.jobseek.com",
        "https://seekwell.io",
        "https://monster-trucks.example",
        "https://indeedable.co",
        "https://www.shinewell.com",
    ],
)
def test_a_real_company_site_is_never_mistaken_for_a_board(url: str) -> None:
    assert not _is_profile_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://seek.com.au/companies/acme",
        "https://www.jobstreet.com.my/companies/acme",
        "https://hk.jobsdb.com/companies/acme",
        "https://uk.indeed.com/cmp/Acme",
        "https://www.glassdoor.com/Overview/acme",
    ],
)
def test_the_regional_domains_of_a_board_are_recognised_too(url: str) -> None:
    """SEEK owns JobStreet and Jobsdb, and most boards run a domain per country."""
    assert _is_profile_url(url)


def test_the_matching_survives_odd_urls() -> None:
    assert _is_profile_url("http://AU.SEEK.COM/companies/acme")
    assert _is_profile_url("https://au.seek.com:443/companies/acme")
    assert not _is_profile_url("")
    assert not _is_profile_url("not a url")
