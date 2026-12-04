"""Hard checks on a homepage, for the signals a model should not have to guess.

The local-business pitch turns on four facts about a prospect's current site:
is it secure, does it work on a phone, is it slow, and is it stale. A language
model reading extracted text cannot see any of them — the viewport meta tag,
the TLS scheme, the footer year and the wall-clock load time are all stripped
out before it ever reads a word. So they are measured here, from the raw
response, and handed to the prompt as stated facts.

The fifth fact — whether a customer can book online — is visible in the text
but easy to confuse with a contact form, so it is checked here too.
"""

import re
from datetime import UTC, datetime
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Tag
from pydantic import BaseModel

# A footer year this far behind the current one reads as an abandoned site.
STALE_AFTER_YEARS = 2
# Past this, a local customer on mobile data has started going back.
SLOW_SECONDS = 4.0

# A "website" on one of these is a page they rent, not a site they own. The
# strongest pitch in the set, so it is worth naming rather than just fetching.
SOCIAL_HOSTS = frozenset(
    {
        "facebook.com",
        "fb.com",
        "fb.me",
        "instagram.com",
        "linktr.ee",
        "linktree.com",
        "wa.me",
        "api.whatsapp.com",
        "chat.whatsapp.com",
        "x.com",
        "twitter.com",
        "linkedin.com",
        "youtube.com",
        "business.site",  # Google's own free one-pager, now discontinued
        "sites.google.com",
        "wordpress.com",
        "blogspot.com",
        "justdial.com",
        "indiamart.com",
        "yelp.com",
    }
)

# Third-party booking widgets. Their presence settles the question outright.
BOOKING_HOSTS = frozenset(
    {
        "calendly.com",
        "acuityscheduling.com",
        "squareup.com",
        "setmore.com",
        "simplybook.me",
        "fresha.com",
        "mindbodyonline.com",
        "zocdoc.com",
        "practo.com",
        "opentable.com",
        "bookwhen.com",
        "cal.com",
        "youcanbook.me",
        "appointlet.com",
        "doctolib.fr",
        "zenoti.com",
    }
)

_BOOKING_WORDS = re.compile(
    r"\b(book (?:now|online|an? \w+|your)|booking|make an appointment|"
    r"request an appointment|schedule (?:an?|your) \w+|reserve (?:a|your)|"
    r"appointment|reservation)\b",
    re.IGNORECASE,
)

# A year next to a copyright marker. Ranges ("2015-2021") match on the later
# year because the marker tolerates the earlier one and the separator.
_COPYRIGHT = re.compile(
    r"(?:©|&copy;|\(c\)|copyright)[^0-9]{0,20}(?:(?:19|20)\d{2}\s*[-–—]\s*)?((?:19|20)\d{2})",
    re.IGNORECASE,
)

_VIEWPORT_RESPONSIVE = re.compile(r"width\s*=\s*device-width", re.IGNORECASE)

# Ordered: the first marker found wins, so put the specific ones first.
_PLATFORMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Wix", ("wix.com", "_wixCssImports", "wixstatic.com")),
    ("Squarespace", ("squarespace.com", "static1.squarespace", "Squarespace")),
    ("Shopify", ("cdn.shopify.com", "shopify.com", "Shopify.theme")),
    ("GoDaddy Website Builder", ("godaddy.com", "img1.wsimg.com")),
    ("Webflow", ("webflow.com", "wf-site")),
    ("WordPress", ("wp-content", "wp-includes", "WordPress")),
    ("Weebly", ("weebly.com", "editmysite.com")),
    ("Blogspot", ("blogspot.com", "blogger.com")),
)

# Forms that prove nothing: you can neither book nor enquire through them.
_FORM_NOISE = re.compile(r"search|newsletter|subscribe|login|signin|sign-in", re.IGNORECASE)


def _host(url: str) -> str:
    host = urlsplit(url if "://" in url else f"https://{url}").netloc.lower()
    host = host.split("@")[-1].split(":")[0]
    return host[4:] if host.startswith("www.") else host


def is_social_only(url: str) -> bool:
    """Whether this 'website' is really a social or directory page.

    Checked on the lead's URL before anything is fetched: there is no point
    reading an Instagram profile as though it were a homepage.
    """
    host = _host(url)
    if not host:
        return False
    return any(host == social or host.endswith("." + social) for social in SOCIAL_HOSTS)


class SiteSignals(BaseModel):
    """What the raw response said about the state of a prospect's website."""

    secure: bool = False
    mobile_ready: bool = False
    load_seconds: float = 0.0
    copyright_year: int | None = None
    booking: bool = False
    booking_evidence: str = ""
    contact_form: bool = False
    platform: str = ""
    social_only: bool = False
    # Captured at check time so a report written months later still reads
    # correctly — staleness is relative to when we looked.
    checked_year: int = 0

    @property
    def slow(self) -> bool:
        return self.load_seconds > SLOW_SECONDS

    @property
    def stale(self) -> bool:
        """A footer year far enough behind that nobody has touched the site."""
        if self.copyright_year is None or not self.checked_year:
            return False
        return self.copyright_year < self.checked_year - STALE_AFTER_YEARS

    @property
    def faults(self) -> list[str]:
        """Every pitchable defect, worst first. Empty means a healthy site."""
        found = []
        if self.social_only:
            found.append("no real website — a social or directory page stands in for one")
        if not self.mobile_ready:
            found.append("not mobile friendly — no responsive viewport")
        if not self.secure:
            found.append("served over HTTP, so browsers mark it 'Not secure'")
        if self.stale:
            found.append(f"last updated around {self.copyright_year}")
        if self.slow:
            found.append(f"slow to load — {self.load_seconds:.1f}s")
        if not self.booking:
            found.append(
                "no online booking — customers can only enquire"
                if self.contact_form
                else "no online booking or enquiry form — the phone is the only way in"
            )
        return found

    def describe(self) -> str:
        """The checks as plain facts, for the summary prompt to read.

        Written as measurements rather than conclusions: the prompt is told
        what was observed and decides what it means.
        """
        lines = [
            "Automated checks on this website (measured, not inferred — treat as fact):",
            f"- Secure (HTTPS): {'yes' if self.secure else 'no, served over plain HTTP'}",
            f"- Mobile friendly: {'yes' if self.mobile_ready else 'no responsive viewport tag'}",
            f"- Load time: {self.load_seconds:.1f}s"
            + (f" (slow — over {SLOW_SECONDS:.0f}s)" if self.slow else ""),
        ]
        if self.copyright_year:
            stale = " (stale)" if self.stale else ""
            lines.append(f"- Footer copyright year: {self.copyright_year}{stale}")
        else:
            lines.append("- Footer copyright year: none found")
        if self.booking:
            lines.append(f"- Online booking: yes — {self.booking_evidence}")
        else:
            lines.append(
                "- Online booking: none found"
                + (", only a contact form" if self.contact_form else " and no contact form")
            )
        if self.platform:
            lines.append(f"- Built on: {self.platform}")
        if self.social_only:
            lines.append("- This is a social or directory page, not a website they own.")
        return "\n".join(lines)


def _mobile_ready(soup: BeautifulSoup) -> bool:
    for meta in soup.find_all("meta"):
        if not isinstance(meta, Tag):
            continue
        if str(meta.get("name", "")).strip().lower() != "viewport":
            continue
        if _VIEWPORT_RESPONSIVE.search(str(meta.get("content", ""))):
            return True
    return False


def _copyright_year(soup: BeautifulSoup, now_year: int) -> int | None:
    """The latest plausible copyright year on the page.

    Latest, not first: a site often carries an old year in a template credit
    beside a current one in the footer, and the newest is the honest signal of
    when it was last touched.
    """
    years = [int(match) for match in _COPYRIGHT.findall(soup.get_text(" ", strip=True))]
    usable = [year for year in years if 1990 <= year <= now_year + 1]
    return max(usable) if usable else None


def _booking(soup: BeautifulSoup) -> tuple[bool, str]:
    for anchor in soup.find_all("a"):
        if not isinstance(anchor, Tag):
            continue
        href = str(anchor.get("href", ""))
        host = _host(href) if "://" in href else ""
        for vendor in BOOKING_HOSTS:
            if host == vendor or host.endswith("." + vendor):
                return True, f"links to {vendor}"
        label = anchor.get_text(" ", strip=True)
        if label and (found := _BOOKING_WORDS.search(label)):
            return True, f'a "{found.group(0).strip()}" link'

    for frame in soup.find_all("iframe"):
        if not isinstance(frame, Tag):
            continue
        host = _host(str(frame.get("src", "")))
        for vendor in BOOKING_HOSTS:
            if host == vendor or host.endswith("." + vendor):
                return True, f"an embedded {vendor} widget"

    for button in soup.find_all("button"):
        if not isinstance(button, Tag):
            continue
        label = button.get_text(" ", strip=True)
        if label and (found := _BOOKING_WORDS.search(label)):
            return True, f'a "{found.group(0).strip()}" button'

    return False, ""


def _contact_form(soup: BeautifulSoup) -> bool:
    """A form a customer could actually send a message through.

    Search boxes and newsletter signups are forms too, and counting them would
    turn "they have no way to take an enquiry" into a false negative.
    """
    for form in soup.find_all("form"):
        if not isinstance(form, Tag):
            continue
        marks = " ".join(
            str(form.get(attribute, "")) for attribute in ("id", "class", "action", "name")
        )
        if _FORM_NOISE.search(marks):
            continue
        if form.find("textarea"):
            return True
        for field in form.find_all("input"):
            if isinstance(field, Tag) and str(field.get("type", "")).lower() == "email":
                return True
    return False


def _platform(html: str, soup: BeautifulSoup) -> str:
    for meta in soup.find_all("meta"):
        if not isinstance(meta, Tag):
            continue
        if str(meta.get("name", "")).strip().lower() == "generator":
            content = str(meta.get("content", "")).strip()
            if content:
                return content
    for name, markers in _PLATFORMS:
        if any(marker in html for marker in markers):
            return name
    return ""


def check(
    html: str,
    final_url: str,
    load_seconds: float,
    *,
    now_year: int | None = None,
) -> SiteSignals:
    """Measure a fetched homepage against the signals we pitch on."""
    year = now_year if now_year is not None else datetime.now(UTC).year
    soup = BeautifulSoup(html, "html.parser")
    booking, evidence = _booking(soup)
    return SiteSignals(
        secure=urlsplit(final_url).scheme == "https",
        mobile_ready=_mobile_ready(soup),
        load_seconds=round(load_seconds, 2),
        copyright_year=_copyright_year(soup, year),
        booking=booking,
        booking_evidence=evidence,
        contact_form=_contact_form(soup),
        platform=_platform(html, soup),
        social_only=is_social_only(final_url),
        checked_year=year,
    )
