from enum import StrEnum

from pydantic import BaseModel, EmailStr, Field, HttpUrl, field_validator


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
    summary: str
    industry: str | None = None
    services: list[str] = Field(default_factory=list)
    technology_hints: list[str] = Field(default_factory=list)
    business_focus: str | None = None
    ai_opportunities: list[str] = Field(default_factory=list)
    already_offers_ai: bool = False

    @property
    def services_offered(self) -> str:
        return ", ".join(self.services)


class LeadScore(BaseModel):
    score: int = Field(ge=0, le=100)
    priority: Priority
    reason: str


class GeneratedEmail(BaseModel):
    subject: str
    opening: str
    body: str
    cta: str

    @property
    def full_text(self) -> str:
        return "\n\n".join(part for part in (self.opening, self.body, self.cta) if part)


class ProcessedLead(BaseModel):
    lead: Lead
    summary: CompanySummary | None = None
    score: LeadScore | None = None
    email: GeneratedEmail | None = None
    error: str | None = None
