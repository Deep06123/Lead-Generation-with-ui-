from enum import StrEnum

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    HttpUrl,
    field_validator,
    model_validator,
)

from src.sitecheck import SiteSignals


class Priority(StrEnum):
    HIGH = "High"
    MEDIUM = "Medium"
    LOW = "Low"


class Lead(BaseModel):
    """One prospect, however we found them.

    Website and email are both optional, because the two best sources do not
    supply them. A job ad often names a company with no linkable site; a
    directory listing gives a phone and an address but never an email. A lead
    is usable if we can either research it (a website) or reach it (an email
    or a phone), so at least one of the three is required.
    """

    company: str = Field(min_length=1)
    website: HttpUrl | None = None
    contact_name: str = Field(min_length=1)
    title: str = Field(min_length=1)
    email: EmailStr | None = None
    phone: str = ""
    # What a directory said about them: category, rating, reviews, address.
    # Stands in for the homepage when there is no site to read.
    listing: str = ""
    source: str = ""

    @field_validator("company", "contact_name", "title", "phone", "source", mode="before")
    @classmethod
    def strip_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("website", "email", mode="before")
    @classmethod
    def blank_is_missing(cls, value: object) -> object:
        """An empty cell in a CSV means "not given", not "invalid"."""
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def _reachable_or_researchable(self) -> "Lead":
        if not (self.website or self.email or self.phone):
            raise ValueError("no website, email address or phone number")
        return self

    @property
    def channel(self) -> str:
        """How this lead can actually be contacted."""
        if self.email:
            return "email"
        return "phone" if self.phone else "none"

    @property
    def researchable(self) -> bool:
        """Whether there is a homepage to read, or only a listing to go on."""
        return self.website is not None


class ValidationIssue(BaseModel):
    row: int
    reason: str


class ValidationResult(BaseModel):
    leads: list[Lead]
    issues: list[ValidationIssue]
    duplicates_removed: int = 0


class HomepageContent(BaseModel):
    url: str
    text: str
    # Measured from the raw response: HTTPS, responsive viewport, load time,
    # footer year, booking flow. None when the page was supplied without a
    # check having been run over it.
    signals: SiteSignals | None = None


class CompanySummary(BaseModel):
    """What one company's homepage told us.

    `opportunities` and `already_covered` are offering-neutral: an AI prompt
    set fills them with AI openings, a web-development set with application
    openings. The original `ai_*` key names stay accepted so prompt sets
    written before this rename keep working.
    """

    model_config = ConfigDict(populate_by_name=True)

    summary: str
    industry: str | None = None
    services: list[str] = Field(default_factory=list)
    technology_hints: list[str] = Field(default_factory=list)
    business_focus: str | None = None
    opportunities: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("opportunities", "ai_opportunities"),
    )
    already_covered: bool = Field(
        default=False,
        validation_alias=AliasChoices("already_covered", "already_offers_ai"),
    )

    @property
    def services_offered(self) -> str:
        return ", ".join(self.services)


class LeadScore(BaseModel):
    score: int = Field(ge=0, le=100)
    priority: Priority
    reason: str


WORD_LIMIT = 120


class GeneratedEmail(BaseModel):
    subject: str
    opening: str
    body: str
    cta: str

    @property
    def full_text(self) -> str:
        return "\n\n".join(part for part in (self.opening, self.body, self.cta) if part)

    @property
    def word_count(self) -> int:
        return len(self.full_text.split())

    @property
    def over_limit(self) -> bool:
        return self.word_count > WORD_LIMIT


class ProcessedLead(BaseModel):
    lead: Lead
    # What the checks found on their current site, when there was one to check.
    signals: SiteSignals | None = None
    summary: CompanySummary | None = None
    score: LeadScore | None = None
    email: GeneratedEmail | None = None
    error: str | None = None
