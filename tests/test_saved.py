"""The shortlist: keeping leads out of the runs they came from.

A run is a batch you look through once. These tests pin the thing that
makes a saved lead useful — that it outlives the run, the file, and the
server restart.
"""

import html
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.settings import Settings
from src.web.app import create_app
from src.web.runs import LeadRow, RunState, save_state
from src.web.saved import SavedStore, load_saved

RUN_ID = "run0001"


def _run(base: Path) -> RunState:
    """A finished run on disk, so creating an app restores it. No LLM involved."""
    folder = base / "uploads" / RUN_ID
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "leads.csv").write_text("company\n")
    run = RunState(
        id=RUN_ID,
        filename="bakeries.csv",
        upload_path=folder / "leads.csv",
        created_at="2026-12-01T17:00:00",
        status="complete",
        high_threshold=75,
        medium_threshold=50,
    )
    run.rows = [
        LeadRow(
            company="MAHAJAN DENTAL",
            email="info@mahajan.test",
            website="https://mahajan.test",
            contact_name="",
            title="",
            index=0,
            score=94,
            priority="High",
            bucket="ready",
            subject="Your site",
            body="A short note.",
        ),
        LeadRow(
            company="BONBON Bakery",
            email="",
            website="",
            contact_name="",
            title="",
            index=1,
            score=61,
            priority="Medium",
            bucket="review",
        ),
    ]
    save_state(run)
    return run


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    _run(tmp_path)
    return TestClient(create_app(Settings(base_dir=tmp_path)))


def _labels(markup: str) -> list[str]:
    return re.findall(r'savebtn-text">([A-Za-z]+)<', markup)


def _badge(markup: str) -> str:
    found = re.search(r'navcount">(\d+)', markup)
    return found.group(1) if found else ""


def _text(markup: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub("<[^>]+>", " ", markup)))


# -- the button -----------------------------------------------------------


def test_every_finished_lead_offers_to_be_kept(client: TestClient) -> None:
    rows = client.get(f"/runs/{RUN_ID}/rows").text

    assert rows.count("data-save-form") == 2
    assert _labels(rows) == ["Save", "Save"]


def test_saving_a_lead_flips_the_button_without_a_page_load(client: TestClient) -> None:
    """The POST answers with the button in its new state, for an in-place swap."""
    response = client.post(f"/runs/{RUN_ID}/leads/0/save")

    assert _labels(response.text) == ["Saved"]
    assert 'aria-pressed="true"' in response.text


def test_the_same_button_takes_a_lead_back_off_the_shortlist(client: TestClient) -> None:
    client.post(f"/runs/{RUN_ID}/leads/0/save")

    assert _labels(client.post(f"/runs/{RUN_ID}/leads/0/save").text) == ["Save"]
    assert client.get("/saved/count").text.strip() == ""


def test_the_grid_remembers_what_was_kept(client: TestClient) -> None:
    """The run page re-renders on a poll; the buttons must not reset."""
    client.post(f"/runs/{RUN_ID}/leads/1/save")

    assert _labels(client.get(f"/runs/{RUN_ID}/rows").text) == ["Save", "Saved"]


def test_saving_a_lead_that_does_not_exist_is_a_404(client: TestClient) -> None:
    assert client.post(f"/runs/{RUN_ID}/leads/99/save").status_code == 404
    assert client.post("/runs/nosuchrun/leads/0/save").status_code == 404


# -- the nav badge --------------------------------------------------------


def test_the_nav_counts_what_is_on_the_shortlist(client: TestClient) -> None:
    assert _badge(client.get("/").text) == "", "no badge when nothing is saved"

    client.post(f"/runs/{RUN_ID}/leads/0/save")
    assert _badge(client.get("/").text) == "1"

    client.post(f"/runs/{RUN_ID}/leads/1/save")
    assert _badge(client.get("/").text) == "2"


def test_the_button_carries_the_new_total_so_the_badge_can_follow(
    client: TestClient,
) -> None:
    """One request updates both — the page never asks a second time."""
    response = client.post(f"/runs/{RUN_ID}/leads/0/save")

    assert 'data-saved-count="1"' in response.text


def test_the_badge_is_on_every_page(client: TestClient) -> None:
    client.post(f"/runs/{RUN_ID}/leads/0/save")

    for page in ("/", "/saved", "/prompts", f"/runs/{RUN_ID}"):
        assert _badge(client.get(page).text) == "1", page


# -- the page -------------------------------------------------------------


def test_the_saved_page_says_so_when_there_is_nothing_on_it(client: TestClient) -> None:
    assert "Nothing saved yet" in _text(client.get("/saved").text)


def test_a_saved_lead_shows_its_score_company_and_draft(client: TestClient) -> None:
    client.post(f"/runs/{RUN_ID}/leads/0/save")

    page = client.get("/saved").text

    assert "MAHAJAN DENTAL" in page
    assert "94" in page
    assert "info@mahajan.test" in page
    assert "A short note." in page, "the draft travels with the lead"
    assert "from bakeries.csv" in _text(page), "which list it came out of"


def test_a_lead_with_no_website_is_flagged_as_the_lead_it_is(client: TestClient) -> None:
    """A business with no site is the whole pitch — it is not a missing field."""
    client.post(f"/runs/{RUN_ID}/leads/1/save")

    assert "no website" in _text(client.get("/saved").text)


def test_removing_from_the_page_takes_it_off_the_shortlist(client: TestClient) -> None:
    client.post(f"/runs/{RUN_ID}/leads/0/save")

    response = client.post(f"/saved/{RUN_ID}:0/remove", follow_redirects=True)

    assert "Removed MAHAJAN DENTAL" in _text(response.text)
    assert _badge(response.text) == ""


def test_clearing_empties_the_shortlist_and_leaves_the_runs_alone(
    client: TestClient, tmp_path: Path
) -> None:
    client.post(f"/runs/{RUN_ID}/leads/0/save")
    client.post(f"/runs/{RUN_ID}/leads/1/save")

    response = client.post("/saved/clear", follow_redirects=True)

    assert "Cleared 2 saved lead(s)" in _text(response.text)
    assert client.get(f"/runs/{RUN_ID}").status_code == 200


def test_the_shortlist_downloads_as_a_csv(client: TestClient) -> None:
    client.post(f"/runs/{RUN_ID}/leads/0/save")

    response = client.get("/saved/download/saved.csv")
    lines = response.text.splitlines()

    assert response.headers["content-disposition"] == 'attachment; filename="saved.csv"'
    assert lines[0].startswith("company,website,email,score,priority")
    assert lines[1].startswith("MAHAJAN DENTAL,https://mahajan.test,info@mahajan.test,94,High")


# -- outliving the run ----------------------------------------------------


def test_a_saved_lead_survives_the_run_being_deleted(client: TestClient) -> None:
    """The point of the shortlist: a snapshot, not a pointer into a folder."""
    client.post(f"/runs/{RUN_ID}/leads/0/save")

    client.post(f"/runs/{RUN_ID}/delete", follow_redirects=True)
    page = _text(client.get("/saved").text)

    assert "MAHAJAN DENTAL" in page
    assert "run gone" in page, "and it says the link is dead rather than offering it"


def test_the_shortlist_survives_a_restart(tmp_path: Path) -> None:
    _run(tmp_path)
    settings = Settings(base_dir=tmp_path)
    first = TestClient(create_app(settings))
    first.post(f"/runs/{RUN_ID}/leads/0/save")

    second = TestClient(create_app(settings))

    assert _badge(second.get("/").text) == "1"
    assert _labels(second.get(f"/runs/{RUN_ID}/rows").text) == ["Saved", "Save"]


# -- the store ------------------------------------------------------------


def test_a_corrupt_shortlist_file_is_not_fatal(tmp_path: Path) -> None:
    """Losing the shortlist is bad; refusing to start the dashboard is worse."""
    (tmp_path / "saved.json").write_text("{ this is not json")

    store = load_saved(tmp_path)

    assert store.count == 0


def test_an_entry_from_a_newer_version_is_read_as_far_as_it_can_be(
    tmp_path: Path,
) -> None:
    (tmp_path / "saved.json").write_text(
        '{"version": 99, "leads": [{"key": "r:0", "run_id": "r", "index": 0,'
        ' "company": "Acme", "something_new": true}]}'
    )

    store = load_saved(tmp_path)

    assert store.count == 1
    assert store.all()[0].company == "Acme"


def test_entries_with_no_key_are_dropped_rather_than_crashing(tmp_path: Path) -> None:
    (tmp_path / "saved.json").write_text(
        '{"leads": [{"company": "No key"}, {"key": "r:0", "run_id": "r",'
        ' "index": 0, "company": "Acme"}]}'
    )

    assert load_saved(tmp_path).count == 1


def test_the_newest_thing_kept_is_first(tmp_path: Path) -> None:
    """You keep a lead because you are about to act on it."""
    store = SavedStore(path=tmp_path / "saved.json")
    run = _run(tmp_path)
    store.add(run, run.rows[0])
    store.add(run, run.rows[1])
    # Same second, so the order has to come from somewhere stable.
    store._leads["run0001:1"].saved_at = "2026-12-01T18:00:00"

    assert [lead.company for lead in store.all()][0] == "BONBON Bakery"
