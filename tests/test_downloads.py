"""Downloading files out of input/ and output/ through the dashboard.

These routes hand back bytes from disk by name, so the interesting cases are
the ones where the name is not what it appears to be.
"""

import json
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.settings import Settings
from src.web.app import create_app
from src.web.runs import RunState

SCRAPE = "jobs-react-developer-mohali-20261130-1342.csv"
ROWS = "company,title,job_url\nAcme,React Developer,https://indeed.com/v/1\n"


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    for folder in ("input", "output", "logs", "uploads", "config/prompts"):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
    (tmp_path / "config/icp.yaml").write_text("scoring:\n  high: 65\n  medium: 40\n")
    (tmp_path / "input" / SCRAPE).write_text(ROWS)
    (tmp_path / "input/leads.xlsx").write_bytes(b"PK\x03\x04not-really-a-workbook")
    (tmp_path / "input/.gitkeep").write_text("")
    (tmp_path / "output/review.md").write_text("# Review\n")
    # Outside both folders: nothing may reach this.
    (tmp_path / "secret.txt").write_text("TOP SECRET")
    with TestClient(create_app(Settings(base_dir=tmp_path))) as ready:
        yield ready


def test_a_scraped_csv_comes_back_whole(client: TestClient) -> None:
    response = client.get(f"/input/file/{SCRAPE}")

    assert response.status_code == 200
    assert response.text == ROWS


def test_the_browser_is_told_to_save_it_under_its_own_name(client: TestClient) -> None:
    response = client.get(f"/input/file/{SCRAPE}")

    assert response.headers["content-disposition"] == f'attachment; filename="{SCRAPE}"'
    assert response.headers["content-type"].startswith("text/csv")


def test_a_workbook_keeps_its_own_media_type(client: TestClient) -> None:
    """A spreadsheet served as text/csv opens as gibberish."""
    response = client.get("/input/file/leads.xlsx")

    assert response.status_code == 200
    assert response.headers["content-type"] == (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )


def test_the_input_list_offers_a_download_for_each_file(client: TestClient) -> None:
    html = client.get("/").text

    assert f'href="/input/file/{SCRAPE}"' in html
    assert 'href="/input/file/leads.xlsx"' in html


def test_reports_are_still_downloadable(client: TestClient) -> None:
    response = client.get("/output/file/review.md")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")


def test_a_file_that_is_not_there(client: TestClient) -> None:
    assert client.get("/input/file/nope.csv").status_code == 404


def test_the_git_housekeeping_files_are_not_served(client: TestClient) -> None:
    assert client.get("/input/file/.gitkeep").status_code == 404


@pytest.mark.parametrize(
    "name", ["../secret.txt", "..%2Fsecret.txt", "....//secret.txt", "/etc/passwd"]
)
def test_no_name_can_escape_the_folder(client: TestClient, name: str) -> None:
    response = client.get(f"/input/file/{name}")

    assert response.status_code == 404
    assert "TOP SECRET" not in response.text


def test_output_cannot_be_reached_through_the_input_route(client: TestClient) -> None:
    """Each route serves its own folder, not whatever the other one holds."""
    assert client.get("/input/file/review.md").status_code == 404


# -- previewing a file before running it ----------------------------------


def test_a_preview_shows_the_rows_and_headers(client: TestClient) -> None:
    body = client.get(f"/input/preview/{SCRAPE}").text

    assert "company" in body and "job_url" in body
    assert "React Developer" in body and "Acme" in body


def test_a_preview_says_how_the_file_will_be_read(client: TestClient) -> None:
    """The point of looking: catching a misread file before paying for drafts."""
    body = client.get(f"/input/preview/{SCRAPE}").text

    assert "job-board export" in body
    assert "1 lead from 1 row" in body


def test_a_preview_explains_a_file_that_cannot_be_run(client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "input/garbage.csv").write_text("foo,bar\n1,2\n")

    body = client.get("/input/preview/garbage.csv").text

    assert "cannot be run as it stands" in body
    assert "company name column plus a website or email" in body
    # The rows are still shown, so you can see what it actually holds.
    assert "foo" in body and "bar" in body


def test_a_preview_of_an_unreadable_file_says_so(client: TestClient, tmp_path: Path) -> None:
    (tmp_path / "input/empty.csv").write_text("a,b\n")

    body = client.get("/input/preview/empty.csv").text

    assert "contains no data rows" in body


def test_a_long_file_is_truncated_and_says_so(client: TestClient, tmp_path: Path) -> None:
    rows = "\n".join(f"Company {i},Dev,https://x/{i}" for i in range(60))
    (tmp_path / "input/many.csv").write_text(f"company,title,job_url\n{rows}\n")

    body = client.get("/input/preview/many.csv").text

    assert "60 rows" in body
    assert "35 more in the file" in body
    assert "Company 24" in body and "Company 25" not in body


def test_a_preview_escapes_what_the_file_contains(client: TestClient, tmp_path: Path) -> None:
    """Cells come from scraped job ads — a posting must not inject markup."""
    (tmp_path / "input/nasty.csv").write_text(
        'company,title,job_url\n"<script>alert(1)</script>",Dev,https://x/1\n'
    )

    body = client.get("/input/preview/nasty.csv").text

    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;" in body


def test_the_input_list_offers_a_preview_for_each_file(client: TestClient) -> None:
    html = client.get("/").text

    assert f'data-open="/input/preview/{SCRAPE}"' in html
    # Inside the "Run selected" form, so it must never submit it.
    assert 'type="button" data-open="/input/preview/' in html


def test_every_page_carries_the_modal_the_preview_opens_in(client: TestClient) -> None:
    assert 'id="detail-body"' in client.get("/").text


def test_a_preview_cannot_escape_the_input_folder(client: TestClient) -> None:
    response = client.get("/input/preview/../secret.txt")

    assert response.status_code == 404
    assert "TOP SECRET" not in response.text


# -- a run that produced nothing has to say why ---------------------------

NAUKRI_ROWS = (
    "company,title,job_url,company_url\n"
    "Betatest Solutions,React Developer,https://naukri.com/j/1,"
    "https://www.naukri.com/betatest-solutions-jobs-careers-2603966\n"
    "Spartan Infosoft,PHP Developer,https://naukri.com/j/2,"
    "https://www.naukri.com/spartan-infosoft-jobs-careers-124850553\n"
)


def _finished_run(client: TestClient, tmp_path: Path, body: str) -> str:
    """Run a file through the dashboard and return its run id once it settles.

    The fixture has no API key, so a file that does yield leads stops at
    "error" rather than "complete". Either way validation has already run,
    which is what these tests are about.
    """
    (tmp_path / "input/naukri.csv").write_text(body)
    client.post("/input/run", data={"name": ["naukri.csv"], "prompt_set": "default"})
    for _ in range(100):
        for state_file in (tmp_path / "uploads").glob("*/run.json"):
            if json.loads(state_file.read_text())["status"] in {"complete", "error"}:
                return state_file.parent.name
        time.sleep(0.05)
    raise AssertionError("the run never finished")


def test_a_run_with_no_usable_rows_says_why_on_the_page(
    client: TestClient, tmp_path: Path
) -> None:
    """Otherwise it reads '0 valid · 2 invalid' and you must open a CSV to learn more."""
    run_id = _finished_run(client, tmp_path, NAUKRI_ROWS)

    cards = client.get(f"/runs/{run_id}/cards").text

    assert "No row in this file could be used" in cards
    assert "no website, email address or phone number" in cards
    assert "2</b> &times;" in cards or "2</b> ×" in cards


def test_a_run_with_no_websites_suggests_what_to_do(
    client: TestClient, tmp_path: Path
) -> None:
    cards = client.get(f"/runs/{_finished_run(client, tmp_path, NAUKRI_ROWS)}/cards").text

    assert "a profile page is not one" in cards
    assert "Read each posting" in cards


def test_the_reasons_survive_a_restart(client: TestClient, tmp_path: Path) -> None:
    """They live in run.json, so reopening the dashboard must not lose them."""
    run_id = _finished_run(client, tmp_path, NAUKRI_ROWS)
    state = json.loads((tmp_path / "uploads" / run_id / "run.json").read_text())

    assert state["skipped_reasons"][0][1] == 2

    revived = RunState.from_dict(state, tmp_path / "uploads" / run_id / "naukri.csv")

    assert revived.skipped_reasons == [("no website, email address or phone number", 2)]


def test_a_healthy_run_is_not_lectured_about_skips(
    client: TestClient, tmp_path: Path
) -> None:
    good = "company,title,job_url,company_url_direct\nAcme,Dev,https://x/1,https://acme.example\n"
    run_id = _finished_run(client, tmp_path, good)

    cards = client.get(f"/runs/{run_id}/cards").text

    assert "could be used" not in cards
    assert "no website" not in cards
