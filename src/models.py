from enum import StrEnum

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    HttpUrl,
    field_validator,
)


class Priority(StrEnum):
    HIGH = "High"
    MEDIUM = "Medium"
    LOW = "Low"


class Lead(BaseModel):
    company: str = Field(min_length=1)
    website: HttpUrl
    contact_name: str = Field(min_length=1)
    title: str = Field(min_length=1)
    email: EmailStr

    @field_validator("company", "contact_name", "title", mode="before")
    @classmethod
    def strip_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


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
    summary: CompanySummary | None = None
    score: LeadScore | None = None
    email: GeneratedEmail | None = None
    error: str | None = None
