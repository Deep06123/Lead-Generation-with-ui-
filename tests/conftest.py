"""Fixtures every test module gets.

The one rule worth stating: nothing here may reach the network. The Maps
scraper now fetches its own 74 MB binary the first time a search needs
one, so the suite turns that off by default — a test that means to
exercise the automatic install turns it back on and stubs the download.
"""

import pytest

from src import scraperbin


@pytest.fixture(autouse=True)
def no_scraper_download(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(scraperbin.AUTO_ENV, "0")
