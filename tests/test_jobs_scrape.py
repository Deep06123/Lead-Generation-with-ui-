"""The scrape step: what it writes, and what it does when boards misbehave.

JobSpy itself is never called — these stub `jobspy.scrape_jobs` with the frame
it would have returned, including the `attrs` error channel it reports board
failures through.
"""

from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from src.jobs import (
    DEFAULT_BOARDS,
    NO_CONTACT_BOARDS,
    ScrapeError,
    ScrapeSpec,
    cell,
    filename_for,
    parse_boards,
    parse_proxies,
    redact,
    scrape,
    spec_from_form,
    supported_countries,
)
from src.loader import load_table

COLUMNS = {
    "id": ["in-1", "li-2"],
    "site": ["indeed", "linkedin"],
    "job_url": ["https://indeed.com/viewjob?jk=1", "https://linkedin.com/jobs/2"],
    "title": ["React Developer", "Full Stack Developer"],
    "company": ["Hans InfoTech", "Vivtaa"],
    "company_url": ["https://indeed.com/cmp/hans", ""],
    "company_url_direct": ["https://hansinfotech.in", "https://vivtaa.example"],
    "emails": ["hr@hansinfotech.in", ""],
    "location": ["Chicago, IL, USA", "Remote"],
    "date_posted": ["2026-11-20", "2026-11-21"],
    # A column no board filled — it should not reach the CSV.
    "company_revenue": ["", ""],
}

SPEC = ScrapeSpec(search_term="react developer", location="Chicago")


def frame(
    data: dict[str, list[str]] | None = None,
    errors: dict[str, str] | None = None,
    warnings: dict[str, list[str]] | None = None,
) -> pd.DataFrame:
    built = pd.DataFrame(data if data is not None else COLUMNS)
    built.attrs = {"errors": errors or {}, "warnings": warnings or {}}
    return built


@pytest.fixture
def fake_scrape(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Install a stub `jobspy.scrape_jobs` and record the arguments it got."""
    import jobspy

    calls: list[dict[str, Any]] = []

    def install(result: pd.DataFrame | Exception) -> list[dict[str, Any]]:
        def stub(**kwargs: Any) -> pd.DataFrame:
            calls.append(kwargs)
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(jobspy, "scrape_jobs", stub)
        return calls

    return install


# -- the happy path -------------------------------------------------------


def test_a_scrape_writes_a_csv_the_loader_understands(
    tmp_path: Path, fake_scrape: Any
) -> None:
    fake_scrape(frame())
    target = tmp_path / "jobs.csv"

    result = scrape(SPEC, target)

    assert result.postings == 2
    assert result.companies == 2
    assert target.exists()
    # The real test: the pipeline's own loader recognises what we wrote.
    rows = load_table(target)
    assert [r["company"] for r in rows] == ["Hans InfoTech", "Vivtaa"]
    assert rows[0]["email"] == "hr@hansinfotech.in"


def test_the_search_reaches_jobspy_intact(tmp_path: Path, fake_scrape: Any) -> None:
    calls = fake_scrape(frame())
    spec = ScrapeSpec(
        search_term="php developer",
        location="Pune",
        boards=("indeed", "naukri"),
        results_wanted=40,
        hours_old=72,
        country="india",
        is_remote=True,
        job_type="contract",
    )

    scrape(spec, tmp_path / "jobs.csv")

    sent = calls[0]
    assert sent["site_name"] == ["indeed", "naukri"]
    assert sent["search_term"] == "php developer"
    assert sent["results_wanted"] == 40
    assert sent["hours_old"] == 72
    assert sent["country_indeed"] == "india"
    assert sent["is_remote"] is True
    assert sent["job_type"] == "contract"


def test_columns_no_board_filled_are_left_out(tmp_path: Path, fake_scrape: Any) -> None:
    fake_scrape(frame())
    target = tmp_path / "jobs.csv"

    scrape(SPEC, target)

    written = pd.read_csv(target, dtype=str, keep_default_na=False)
    assert "company_revenue" not in written.columns
    assert "company_url_direct" in written.columns


def test_one_company_posting_twice_is_counted_once(tmp_path: Path, fake_scrape: Any) -> None:
    data = {k: [v[0], v[0]] for k, v in COLUMNS.items()}
    fake_scrape(frame(data))

    result = scrape(SPEC, tmp_path / "jobs.csv")

    assert result.postings == 2
    assert result.companies == 1


# -- boards that fail -----------------------------------------------------


def test_one_board_failing_still_writes_the_others(tmp_path: Path, fake_scrape: Any) -> None:
    """A partial failure is a result, not an error — JobSpy reports it in attrs."""
    fake_scrape(frame(errors={"linkedin": "response status code 429 (blocked: use a proxy)"}))

    result = scrape(SPEC, tmp_path / "jobs.csv")

    assert result.postings == 2
    assert result.partial
    assert "linkedin" in result.errors
    assert "429" in result.problems()[0]


def test_every_board_failing_is_an_error_not_an_empty_file(
    tmp_path: Path, fake_scrape: Any
) -> None:
    """An empty file written after a block reads like 'nobody is hiring'. It isn't."""
    empty = {k: [] for k in COLUMNS}
    fake_scrape(frame(empty, errors={"indeed": "403", "linkedin": "429"}))
    target = tmp_path / "jobs.csv"

    with pytest.raises(ScrapeError, match="no board answered"):
        scrape(SPEC, target)

    assert not target.exists()


def test_a_genuinely_empty_search_is_not_an_error(tmp_path: Path, fake_scrape: Any) -> None:
    """No errors and no rows means the search was too narrow, not blocked."""
    fake_scrape(frame({k: [] for k in COLUMNS}))
    target = tmp_path / "jobs.csv"

    result = scrape(SPEC, target)

    assert result.postings == 0
    assert target.exists()


def test_a_bad_argument_becomes_a_readable_error(tmp_path: Path, fake_scrape: Any) -> None:
    fake_scrape(ValueError("Invalid country_indeed: 'atlantis'. Input should be..."))

    with pytest.raises(ScrapeError, match="atlantis"):
        scrape(SPEC, tmp_path / "jobs.csv")


def test_an_unknown_board_is_refused_before_any_request(tmp_path: Path) -> None:
    spec = ScrapeSpec(search_term="dev", boards=("indeed", "monster"))

    with pytest.raises(ScrapeError, match="monster"):
        scrape(spec, tmp_path / "jobs.csv")


def test_board_warnings_are_surfaced(tmp_path: Path, fake_scrape: Any) -> None:
    fake_scrape(frame(warnings={"indeed": ["job_type perdiem isn't supported, ignoring it"]}))

    result = scrape(SPEC, tmp_path / "jobs.csv")

    assert "indeed: job_type perdiem isn't supported, ignoring it" in result.problems()


# -- naming and parsing ---------------------------------------------------


def test_the_filename_says_what_was_searched_and_when() -> None:
    name = filename_for(SPEC, datetime(2026, 11, 29, 14, 5))

    assert name == "jobs-react-developer-chicago-20261129-1405.csv"


def test_an_awkward_search_term_still_makes_a_usable_filename() -> None:
    spec = ScrapeSpec(search_term="C++ / .NET Developer (Senior)!!")

    name = filename_for(spec, datetime(2026, 11, 29, 14, 5))

    assert name == "jobs-c-net-developer-senior-20261129-1405.csv"
    assert "/" not in name


def test_parse_boards_defaults_when_empty() -> None:
    assert parse_boards("") == DEFAULT_BOARDS
    assert parse_boards(" indeed , LinkedIn ,indeed") == ("indeed", "linkedin")


def test_parse_boards_names_what_it_did_not_recognise() -> None:
    with pytest.raises(ValueError, match="monster"):
        parse_boards("indeed,monster")


# -- the dashboard form ---------------------------------------------------


def test_the_form_builds_a_spec() -> None:
    spec = spec_from_form(
        {
            "search_term": "  react developer ",
            "location": "Chicago",
            "boards": "indeed,linkedin",
            "results_wanted": "30",
            "hours_old": "48",
            "is_remote": "1",
            "fetch_description": "on",
        }
    )

    assert spec.search_term == "react developer"
    assert spec.boards == ("indeed", "linkedin")
    assert spec.results_wanted == 30
    assert spec.hours_old == 48
    assert spec.is_remote is True
    assert spec.fetch_description is True


def test_the_form_needs_something_to_search_for() -> None:
    with pytest.raises(ScrapeError, match="what role"):
        spec_from_form({"search_term": "   "})


def test_the_form_clamps_numbers_instead_of_failing() -> None:
    spec = spec_from_form({"search_term": "dev", "results_wanted": "99999", "distance": "-5"})

    assert spec.results_wanted == 200
    assert spec.distance == 0


def test_the_form_survives_junk_in_a_number_field() -> None:
    spec = spec_from_form({"search_term": "dev", "results_wanted": "lots", "hours_old": ""})

    assert spec.results_wanted == 25
    assert spec.hours_old is None


def test_hours_old_of_zero_means_any_age() -> None:
    assert spec_from_form({"search_term": "dev", "hours_old": "0"}).hours_old is None


# -- proxies --------------------------------------------------------------


def test_proxies_are_split_however_they_were_typed() -> None:
    text = "http://a:1 , http://b:2\nhttp://c:3\n\n  # a note\nhttp://a:1"

    assert parse_proxies(text) == ("http://a:1", "http://b:2", "http://c:3")


def test_no_proxies_is_an_empty_list_not_a_blank_one() -> None:
    assert parse_proxies("  \n , \n") == ()


def test_proxies_reach_jobspy(tmp_path: Path, fake_scrape: Any) -> None:
    calls = fake_scrape(frame())
    spec = ScrapeSpec(search_term="dev", proxies=("http://user:pw@host:8080",))

    scrape(spec, tmp_path / "jobs.csv")

    assert calls[0]["proxies"] == ["http://user:pw@host:8080"]


def test_a_proxy_password_never_reaches_the_run_description() -> None:
    """`describe()` is logged and written into run.json — it must stay clean."""
    spec = ScrapeSpec(
        search_term="dev", proxies=("http://bob:hunter2@gate.example:8080", "http://b:2")
    )

    note = spec.describe()

    assert "hunter2" not in note and "bob" not in note
    assert "via 2 proxies" in note


def test_one_proxy_is_described_in_the_singular() -> None:
    spec = ScrapeSpec(search_term="dev", proxies=("http://a:1",))

    assert "via 1 proxy" in spec.describe()


def test_redact_keeps_the_host_and_drops_the_credentials() -> None:
    assert redact("http://bob:hunter2@gate.example:8080") == "http://gate.example:8080"
    assert redact("http://gate.example:8080") == "http://gate.example:8080"
    assert redact("gate.example:8080") == "gate.example:8080"


def test_the_form_accepts_proxies() -> None:
    spec = spec_from_form({"search_term": "dev", "proxies": "http://a:1\nhttp://b:2"})

    assert spec.proxies == ("http://a:1", "http://b:2")


def test_describe_reads_as_a_sentence() -> None:
    spec = ScrapeSpec(search_term="react developer", location="Chicago", hours_old=24)

    assert spec.describe() == (
        '"react developer" in Chicago on indeed, linkedin posted in the last 24h'
    )


# -- the SCRAPE_PROXIES fallback ------------------------------------------


def test_a_spec_with_no_proxies_takes_the_configured_ones() -> None:
    spec = ScrapeSpec(search_term="dev").falling_back_to(["http://a:1", "http://b:2"])

    assert spec.proxies == ("http://a:1", "http://b:2")


def test_proxies_named_on_the_run_beat_the_configured_ones() -> None:
    """Naming a proxy means using that one — the default must not override it."""
    spec = ScrapeSpec(search_term="dev", proxies=("http://chosen:1",))

    assert spec.falling_back_to(["http://configured:1"]).proxies == ("http://chosen:1",)


def test_no_proxies_anywhere_stays_empty() -> None:
    assert ScrapeSpec(search_term="dev").falling_back_to([]).proxies == ()


def test_the_fallback_leaves_the_rest_of_the_search_alone() -> None:
    spec = ScrapeSpec(search_term="dev", location="Pune", boards=("naukri",), hours_old=24)

    widened = spec.falling_back_to(["http://a:1"])

    assert (widened.search_term, widened.location, widened.boards, widened.hours_old) == (
        "dev",
        "Pune",
        ("naukri",),
        24,
    )


# -- boards that answer with nothing usable -------------------------------

NAUKRI = {
    "id": ["1", "2"],
    "site": ["naukri", "naukri"],
    "job_url": ["https://naukri.com/j/1", "https://naukri.com/j/2"],
    "title": ["React Developer", "PHP Developer"],
    "company": ["Betatest Solutions", "Spartan Infosoft"],
    # Naukri links its own profile pages and never fills company_url_direct.
    "company_url": [
        "https://www.naukri.com/betatest-solutions-jobs-careers-2603966",
        "https://www.naukri.com/spartan-infosoft-jobs-careers-124850553",
    ],
    "emails": ["", ""],
}


def test_a_board_giving_only_profile_pages_is_called_out(
    tmp_path: Path, fake_scrape: Any
) -> None:
    """Naukri postings cannot be scored: scoring reads a homepage, and it gives none."""
    fake_scrape(frame(NAUKRI))

    result = scrape(SPEC, tmp_path / "jobs.csv")

    assert result.postings == 2
    assert result.unusable == [
        "naukri: 2 postings, none with a company website — none of them can be "
        "scored. This board publishes no address either, so there is nothing to "
        "work with — use indeed or glassdoor."
    ]
    assert result.unusable[0] in result.problems()


def test_the_warning_matches_what_the_loader_actually_drops(
    tmp_path: Path, fake_scrape: Any
) -> None:
    """The scrape's promise and the loader's behaviour must not drift apart."""
    fake_scrape(frame(NAUKRI))
    target = tmp_path / "jobs.csv"

    result = scrape(SPEC, target)

    assert result.unusable, "the scrape warned about nothing"
    assert all(not row["website"] for row in load_table(target))


def test_a_board_with_real_websites_is_not_called_out(
    tmp_path: Path, fake_scrape: Any
) -> None:
    fake_scrape(frame())

    assert scrape(SPEC, tmp_path / "jobs.csv").unusable == []


def test_only_the_board_at_fault_is_named(tmp_path: Path, fake_scrape: Any) -> None:
    """A mixed scrape must not condemn the boards that did their job."""
    mixed = {key: [*NAUKRI[key], COLUMNS[key][0]] for key in NAUKRI}
    mixed["company_url_direct"] = ["", "", "https://hansinfotech.in"]
    fake_scrape(frame(mixed))

    result = scrape(SPEC, tmp_path / "jobs.csv")

    assert len(result.unusable) == 1
    assert result.unusable[0].startswith("naukri: 2 postings")


def test_one_usable_posting_clears_the_whole_board(tmp_path: Path, fake_scrape: Any) -> None:
    """The warning means 'nothing here works', not 'something here does not'."""
    nearly = {**NAUKRI, "company_url_direct": ["", "https://spartaninfosoft.example"]}
    fake_scrape(frame(nearly))

    assert scrape(SPEC, tmp_path / "jobs.csv").unusable == []


# -- the country trap -----------------------------------------------------


def test_an_unsupported_country_fails_before_any_board_is_asked(
    tmp_path: Path, fake_scrape: Any
) -> None:
    """bdjobs is a Bangladeshi board, and JobSpy has no 'bangladesh'.

    The value only reaches indeed, glassdoor and seek, but JobSpy validates it
    up front — so without this check one bad country sinks every board in the
    run, including the ones that never needed it.
    """
    calls = fake_scrape(frame())
    spec = ScrapeSpec(search_term="dev", boards=("bdjobs",), country="bangladesh")

    with pytest.raises(ScrapeError, match="not one JobSpy supports"):
        scrape(spec, tmp_path / "jobs.csv")

    assert calls == [], "it must not reach the network"


def test_the_error_names_a_near_miss(tmp_path: Path, fake_scrape: Any) -> None:
    fake_scrape(frame())

    with pytest.raises(ScrapeError, match="Did you mean indi"):
        scrape(ScrapeSpec(search_term="dev", country="indi"), tmp_path / "jobs.csv")


def test_the_error_says_which_boards_the_country_even_affects(
    tmp_path: Path, fake_scrape: Any
) -> None:
    fake_scrape(frame())

    with pytest.raises(ScrapeError, match="indeed, glassdoor and seek"):
        scrape(ScrapeSpec(search_term="dev", country="atlantis"), tmp_path / "jobs.csv")


@pytest.mark.parametrize("country", ["india", "usa", "uk", "uae", "türkiye", "US", " India "])
def test_countries_jobspy_knows_are_accepted(
    tmp_path: Path, fake_scrape: Any, country: str
) -> None:
    """Including the aliases, and whatever case or padding they arrive in."""
    fake_scrape(frame())

    assert scrape(ScrapeSpec(search_term="dev", country=country), tmp_path / "j.csv").postings


def test_the_supported_list_is_real_and_includes_aliases() -> None:
    names = supported_countries()

    assert "india" in names and "usa" in names
    assert "uae" in names, "the aliases are what people actually type"
    assert "bangladesh" not in names, "the one that catches people out"


def test_descriptions_are_only_suggested_where_they_could_help(
    tmp_path: Path, fake_scrape: Any
) -> None:
    """Measured: --descriptions finds no address on naukri, bayt or hellowork,
    so suggesting it there costs a request per posting for nothing. bdjobs
    looks the same without it and yields leads with it, so it keeps the hint."""
    for board in NO_CONTACT_BOARDS:
        data = {**NAUKRI, "site": [board, board]}
        fake_scrape(frame(data))

        note = scrape(SPEC, tmp_path / f"{board}.csv").unusable[0]

        assert "--descriptions" not in note, f"{board} publishes no address either"
        assert "indeed or glassdoor" in note


@pytest.mark.parametrize("board", ["seek", "bdjobs", "zip_recruiter"])
def test_a_board_descriptions_can_rescue_keeps_the_hint(
    tmp_path: Path, fake_scrape: Any, board: str
) -> None:
    """bdjobs and seek look dead without descriptions and work with them."""
    data = {**NAUKRI, "site": [board, board]}
    fake_scrape(frame(data))

    note = scrape(SPEC, tmp_path / f"{board}.csv").unusable[0]

    assert "--descriptions" in note


# -- pandas' empties ------------------------------------------------------


def test_a_missing_cell_is_not_read_as_a_website(tmp_path: Path, fake_scrape: Any) -> None:
    """float('nan') is truthy, so `str(nan or "")` is the string "nan".

    That read as a real URL, and one such row was enough to convince
    _unusable_boards that a board had company websites when it had none —
    which is exactly how SEEK's warning stayed silent.
    """
    data = {
        **{k: [v[0], v[0]] for k, v in COLUMNS.items()},
        "site": ["seek", "seek"],
        "company": ["Alpha", "Beta"],
        "company_url": [float("nan"), "https://au.seek.com/companies/beta"],
        "company_url_direct": [None, None],
    }
    fake_scrape(frame(data))

    result = scrape(SPEC, tmp_path / "jobs.csv")

    assert result.unusable, "a board with no websites must still be flagged"
    assert "seek: 2 postings" in result.unusable[0]


@pytest.mark.parametrize("empty", [None, float("nan"), "nan", "None", "  ", "<NA>"])
def test_every_shape_of_empty_counts_as_empty(empty: Any) -> None:
    assert cell(empty) == ""


def test_a_real_value_survives() -> None:
    assert cell("  https://acme.example  ") == "https://acme.example"
    assert cell(42) == "42"


def test_columns_that_are_entirely_empty_are_dropped(tmp_path: Path, fake_scrape: Any) -> None:
    """Whether the board left them as None, NaN or a blank string."""
    data = {
        **{k: [v[0]] for k, v in COLUMNS.items()},
        "company_url_direct": [float("nan")],
        "emails": [None],
    }
    fake_scrape(frame(data))
    target = tmp_path / "jobs.csv"

    scrape(SPEC, target)

    written = pd.read_csv(target, dtype=str, keep_default_na=False)
    assert "company_url_direct" not in written.columns
    assert "emails" not in written.columns
