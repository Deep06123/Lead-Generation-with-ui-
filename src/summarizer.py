from pathlib import Path

from src.llm import LLMClient, render_prompt
from src.models import CompanySummary, HomepageContent, Lead
from src.sitecheck import is_social_only

NO_WEBSITE = "(none — this business has no website)"

# Deliberately does not name the source: the evidence may be a directory
# listing or a job advert, and it says which on its own first line.
LISTING_HEADER = """\
This company has no website. There is no homepage to read, so what follows is \
what a third party published about them. Judge it on these facts alone and do \
not invent anything beyond them. Having no web presence at all is itself the \
most important fact about this lead."""

NOTHING_KNOWN = """\
Nothing further is published about this company. Say so plainly rather than \
guessing what they might do."""

SOCIAL_HEADER = """\
This company has no website of its own. The address listed as their website is \
a social media or directory profile — a page they rent on someone else's \
platform, which they do not control and cannot be found through on search the \
way a real site can. It was not fetched. What follows is what a third party \
published about them."""


def evidence_for(lead: Lead, homepage: HomepageContent | None) -> str:
    """What the summary prompt gets to read about this company.

    A homepage when there is one, led by the measured checks over it, because
    a model reading extracted text cannot see HTTPS, a viewport tag or a load
    time. When there is no homepage — a shop found on Google Maps, say — the
    directory listing instead, introduced so the model knows it is reading a
    third party's description rather than the company's own words.
    """
    if homepage is not None:
        if homepage.signals is None:
            return homepage.text
        return f"{homepage.signals.describe()}\n\n{homepage.text}"

    header = SOCIAL_HEADER if lead.website and is_social_only(str(lead.website)) else LISTING_HEADER
    if lead.listing:
        return f"{header}\n\n{lead.listing}"
    return f"{header}\n\nCompany name: {lead.company}\n{NOTHING_KNOWN}"


def summarize_company(
    client: LLMClient,
    prompt_file: Path,
    lead: Lead,
    homepage: HomepageContent | None,
) -> CompanySummary:
    prompt = render_prompt(
        prompt_file,
        company=lead.company,
        website=str(lead.website) if lead.website else NO_WEBSITE,
        homepage_text=evidence_for(lead, homepage),
    )
    return client.structured(prompt, CompanySummary)
