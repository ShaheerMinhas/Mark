"""Request and response models for the public leads API."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


def _csv(value):
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.replace(";", ",").split(",") if part.strip()]
    if isinstance(value, list):
        out = []
        for item in value:
            out.extend(_csv(item))
        return out
    text = str(value).strip()
    return [text] if text else []


class LeadSearchIn(BaseModel):
    """Who to look for. At least one criterion is required."""

    job_titles: list[str] = Field(default_factory=list, description="Roles to match, e.g. Head of Marketing")
    company: str = Field(default="", description="Employer name or domain")
    location: str = Field(default="", description="City, region, or country")
    country: str = Field(default="", description="Country, if you want it separate from location")
    industry: str = Field(default="", description="Industry fragment matched against the cache")
    keywords: list[str] = Field(default_factory=list, description="Extra words matched against title, company, or industry")
    seniority: str = Field(default="", description="c-level, vp, director, manager, or individual")
    limit: int = Field(default=30, ge=1, le=40, description="How many leads to return. Default 30, maximum 40")
    offset: int = Field(
        default=0,
        ge=0,
        le=2000,
        description="How many cached matches to skip. Live discovery runs only when offset is 0",
    )

    @field_validator("job_titles", "keywords", mode="before")
    @classmethod
    def split_lists(cls, value):
        return _csv(value)

    @model_validator(mode="after")
    def require_a_criterion(self):
        if not any(
            [
                self.job_titles,
                self.company.strip(),
                self.location.strip(),
                self.country.strip(),
                self.industry.strip(),
                self.keywords,
                self.seniority.strip(),
            ]
        ):
            raise ValueError(
                "Provide at least one of job_titles, company, location, country, industry, keywords, or seniority"
            )
        return self


class PublicLead(BaseModel):
    id: int
    name: Optional[str] = None
    title: Optional[str] = None
    seniority: Optional[str] = None
    company: Optional[str] = None
    company_domain: Optional[str] = None
    industry: Optional[str] = None
    location: Optional[str] = None
    country_code: Optional[str] = None
    profile_url: Optional[str] = None
    email: Optional[str] = Field(default=None, description="Present only when already stored. Never looked up in this request")
    email_status: Literal["cached", "pattern-guessed", "pending", "none"]
    email_confidence: Optional[str] = None
    enriched_at: Optional[str] = None
    source: Literal["cache", "discovery"]


class LeadSearchOut(BaseModel):
    object: Literal["lead_search"] = "lead_search"
    search_id: str
    status: Literal["ready"] = "ready"
    complete: bool = Field(description="False when live discovery stopped because the time budget ran out")
    limit: int
    offset: int
    returned: int
    total_cached: int = Field(description="Matching people already in the shared cache, ignoring this page's cap")
    truncated: bool = Field(description="True when another cached page exists. Pass next_offset to read it")
    next_offset: Optional[int] = None
    cache_hits: int
    discovered: int
    emails_pending: int
    live_queries: int = 0
    duration_ms: int
    budget_ms: int = Field(description="Hard cap for live discovery on the original call. Polls report 0")
    criteria: dict
    leads: list[PublicLead]
    poll_path: str
    refreshed: bool = Field(default=False, description="True when this body was re-read and emails may have changed")


class ApiIndex(BaseModel):
    name: str
    version: str
    docs: str
    openapi: str
    mcp: str
    endpoints: dict[str, str]


class ApiKeyOut(BaseModel):
    id: int
    name: str
    prefix: str
    created_at: datetime
    last_used_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class ApiKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120, description="A label so you can tell keys apart")


class ApiKeyCreated(BaseModel):
    key: str = Field(description="The full secret. Mark stores only a hash, so this is shown once")
    api_key: ApiKeyOut
