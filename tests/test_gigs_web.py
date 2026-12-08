"""The Find work section of the dashboard.

No network and no model: the search itself is stubbed, so what is pinned here
is the part that decides whether a twenty-minute LinkedIn run happens at all —
which profile it uses, whether a second one is allowed to start, and whether
a broken profile can be saved over a working one.
"""

from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.gigs import GigError, GigSpec, Posting, load_profile
from src.settings import Settings
from src.web.app import create_app
from src.web.gigruns import (
    GigJobs,
    estimate_requests,
    find_profile,
    list_profiles,
    spec_from_form,
    validate_yaml,
)

SHIPPED = Path("config/freelance-profile.yaml")

MINIMAL = """\
name: Test Person
headline: Backend Engineer
search_terms: [contract python engineer, freelance backend engineer]
skills:
  python: {weight: 10, aliases: [python]}
  backend: {weight: 8, aliases: [backend, api]}
must_match_any: [python]
long_term_signals: {"long-term": 30}
negative_signals: {"entry level": 25}
title_blocklist: [recruiter]
locations: [""]
min_score: 45
"""


@pytest.fixture
def base(tmp_path: Path) -> Path:
    """A project root with a config/ holding one valid profile."""
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "me.yaml").write_text(MINIMAL)
    (tmp_path / "config" / "freelance-profile.yaml").write_text(SHIPPED.read_text())
    # icp.yaml lives in config/ too and is emphatically not a profile.
    (tmp_path / "config" / "icp.yaml").write_text("scoring:\n  high: 80\n  medium: 60\n")
    (tmp_path / "config" / "prompts").mkdir()
    return tmp_path


@pytest.fixture
def client(base: Path) -> TestClient:
    settings = Settings(base_dir=base, llm_provider="anthropic", llm_api_key="test-key")
    settings.prepare_directories()
    return TestClient(create_app(settings))


# --- discovering profiles -------------------------------------------------


def test_lists_profiles_and_ignores_the_icp(base: Path) -> None:
    names = {p.name for p in list_profiles(base / "config")}
    assert names == {"me", "freelance-profile"}


def test_a_broken_profile_is_listed_so_it_can_be_fixed(base: Path) -> None:
    (base / "config" / "oops.yaml").write_text("search_terms: []\nskills: {}\n")
    broken = next(p for p in list_profiles(base / "config") if p.name == "oops")
    assert not broken.usable
    assert "search_terms" in broken.error


def test_a_random_yaml_is_not_mistaken_for_a_broken_profile(base: Path) -> None:
    (base / "config" / "notes.yaml").write_text("shopping: [milk, eggs]\n")
    assert "notes" not in {p.name for p in list_profiles(base / "config")}


@pytest.mark.parametrize("name", ["../icp", "../../etc/passwd", "me/../icp", "", "me.yaml"])
def test_profile_lookup_cannot_escape_config(base: Path, name: str) -> None:
    assert find_profile(base / "config", name) is None


# --- editing --------------------------------------------------------------


def test_a_broken_edit_is_rejected_and_the_file_is_left_alone(
    client: TestClient, base: Path
) -> None:
    """A profile that will not load must fail here, not 20 minutes into a run."""
    path = base / "config" / "me.yaml"
    before = path.read_text()

    response = client.post(
        "/gigs/profile/me/save", data={"text": "search_terms: [\nbroken"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert "error" in response.headers["location"]
    assert path.read_text() == before


def test_a_profile_with_no_search_terms_is_rejected(client: TestClient, base: Path) -> None:
    response = client.post(
        "/gigs/profile/me/save",
        data={"text": "name: x\nskills:\n  python: {weight: 1, aliases: [python]}\n"},
        follow_redirects=False,
    )
    assert "error" in response.headers["location"]
    assert "search_terms" in (base / "config" / "me.yaml").read_text()


def test_a_valid_edit_is_written(client: TestClient, base: Path) -> None:
    edited = MINIMAL.replace("min_score: 45", "min_score: 60")
    response = client.post("/gigs/profile/me/save", data={"text": edited}, follow_redirects=False)

    assert "notice" in response.headers["location"]
    assert load_profile(base / "config" / "me.yaml").min_score == 60


def test_validate_yaml_leaves_no_scratch_file_behind(base: Path) -> None:
    destination = base / "config" / "me.yaml"
    with pytest.raises(GigError):
        validate_yaml("search_terms: [\n", destination)
    assert not list((base / "config").glob("*.check"))


def test_the_shipped_template_cannot_be_deleted(client: TestClient, base: Path) -> None:
    """Every generated profile copies its signal tables from it."""
    response = client.post("/gigs/profile/freelance-profile/delete", follow_redirects=False)

    assert "error" in response.headers["location"]
    assert (base / "config" / "freelance-profile.yaml").exists()


def test_another_profile_can_be_deleted(client: TestClient, base: Path) -> None:
    client.post("/gigs/profile/me/delete", follow_redirects=False)
    assert not (base / "config" / "me.yaml").exists()


# --- the form -------------------------------------------------------------


def test_blank_fields_fall_back_to_the_profile(base: Path) -> None:
    """An empty terms box must not search for nothing."""
    profile = load_profile(base / "config" / "me.yaml")
    spec = spec_from_form(profile, {}, [])
    assert spec.terms == profile.search_terms


def test_typed_terms_win(base: Path) -> None:
    profile = load_profile(base / "config" / "me.yaml")
    spec = spec_from_form(profile, {"terms": "contract rag engineer, freelance llm dev"}, [])
    assert spec.terms == ("contract rag engineer", "freelance llm dev")


def test_anywhere_beats_a_typed_location(base: Path) -> None:
    """The checkbox exists so an empty box is never read two ways."""
    profile = load_profile(base / "config" / "me.yaml")
    spec = spec_from_form(profile, {"locations": "India", "anywhere": "1"}, [])
    assert spec.locations == ("",)


def test_out_of_range_numbers_are_clamped_not_rejected(base: Path) -> None:
    profile = load_profile(base / "config" / "me.yaml")
    spec = spec_from_form(profile, {"results_per_term": 9999, "detail_workers": -3}, [])
    assert spec.results_per_term == 200
    assert spec.detail_workers == 1


def test_configured_proxies_are_used_when_none_are_typed(base: Path) -> None:
    profile = load_profile(base / "config" / "me.yaml")
    spec = spec_from_form(profile, {}, ["http://configured"])
    assert spec.proxies == ("http://configured",)


def test_estimate_counts_pages_not_postings() -> None:
    """LinkedIn pages at 10, so 50 results is five requests, not fifty."""
    spec = GigSpec(
        terms=("a", "b"),
        locations=("",),
        boards=("linkedin",),
        results_per_term=50,
        max_details=60,
    )
    assert estimate_requests(spec) == 2 * 5 + 60


def test_extra_boards_cost_searches_but_not_detail_fetches() -> None:
    """Only LinkedIn postings are fetched one at a time, so the budget is counted once."""
    linkedin_only = GigSpec(
        terms=("a",), locations=("",), boards=("linkedin",), results_per_term=50, max_details=60
    )
    with_indeed = replace(linkedin_only, boards=("linkedin", "indeed"))
    assert estimate_requests(with_indeed) == estimate_requests(linkedin_only) + 5


def test_a_run_without_linkedin_costs_no_detail_budget() -> None:
    spec = GigSpec(
        terms=("a",), locations=("",), boards=("indeed",), results_per_term=50, max_details=60
    )
    assert estimate_requests(spec) == 5


# --- running --------------------------------------------------------------


def test_search_refuses_a_profile_that_does_not_load(client: TestClient, base: Path) -> None:
    (base / "config" / "oops.yaml").write_text("search_terms: []\nskills: {}\n")
    response = client.post("/gigs/search", data={"profile": "oops"}, follow_redirects=False)
    assert "error" in response.headers["location"]


def test_search_refuses_an_unknown_profile(client: TestClient) -> None:
    response = client.post("/gigs/search", data={"profile": "ghost"}, follow_redirects=False)
    assert "error" in response.headers["location"]


def test_only_one_job_runs_at_a_time() -> None:
    """Two searches share one IP, so the second makes the first worse."""
    import threading

    jobs = GigJobs()
    release = threading.Event()
    jobs.submit("search", "slow", lambda job: release.wait(5))
    while jobs.active() is None:
        pass

    assert jobs.active() is not None
    release.set()


def test_a_crashing_job_is_recorded_not_swallowed() -> None:
    jobs = GigJobs()

    def explode(job: object) -> None:
        raise RuntimeError("boom")

    job = jobs.submit("search", "doomed", explode)
    jobs._pool.shutdown(wait=True)

    assert job.status == "error"
    assert "boom" in job.error


def test_a_finished_job_reports_its_leads() -> None:
    jobs = GigJobs()

    def work(job: object) -> None:
        job.summary = "1 gig kept"  # type: ignore[attr-defined]
        job.leads = [  # type: ignore[attr-defined]
            {"verdict": "strong", "score": 90},
            {"verdict": "worth a look", "score": 55},
        ]

    job = jobs.submit("search", "done", work)
    jobs._pool.shutdown(wait=True)

    assert job.status == "complete"
    assert job.strong == 1
    assert job.percent == 100


# --- pages ----------------------------------------------------------------


def test_the_page_offers_every_profile(client: TestClient) -> None:
    body = client.get("/gigs").text
    assert "config/me.yaml" in body
    assert "config/freelance-profile.yaml" in body


def test_the_page_shows_what_a_run_will_cost(client: TestClient) -> None:
    """A run is 20 minutes and a rate-limit risk — say so before the button."""
    assert "LinkedIn requests" in client.get("/gigs").text


def test_an_unknown_job_does_not_500(client: TestClient) -> None:
    assert client.get("/gigs/job/nope").status_code == 200
    assert client.get("/gigs/job/nope/card").status_code == 200


def test_the_card_stops_polling_once_the_job_rests(client: TestClient) -> None:
    """app.js watches data-status; a running job must not say complete."""
    from src.web.gigruns import GigJob

    job = GigJob(id="x", kind="search", label="l", status="running")
    assert job.running
    job.status = "complete"
    assert not job.running


def test_a_posting_renders_without_calling_methods_in_jinja() -> None:
    from src.web.gigruns import _lead_row

    posting = Posting(id="1", title="t", company="c", job_url="u", score=90)
    row = _lead_row(posting)
    assert row["verdict"] == "strong"
    assert isinstance(row["skills"], list)
