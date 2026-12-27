"""Guidance contracts. Translation and generated drafts are never patient observations."""

from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Question(StrictModel):
    text: str = Field(min_length=1, max_length=4000)
    language: Literal["am", "en"] = "am"
    confirmed: StrictBool
    check_in_id: UUID | None = None
    review_connection_id: UUID | None = None
    review_consent: StrictBool = False

    @model_validator(mode="after")
    def consent_matches(self) -> Self:
        if not self.confirmed:
            raise ValueError("Question text must be explicitly confirmed")
        if bool(self.review_connection_id) != self.review_consent:
            raise ValueError("Review needs an explicit connection and consent")
        return self


class Version(StrictModel):
    expected_version: int = Field(ge=0)


class Feedback(StrictModel):
    helpful: StrictBool


class Citation(StrictModel):
    chunk_id: UUID
    document_id: UUID
    title: str
    source_url: str
    checksum: str
    section: str
    pdf_page: int
    language: str


class GuidanceResponse(StrictModel):
    request_id: UUID
    status: Literal["processing", "fallback", "answered", "failed"]
    version: int
    attempt: int
    answer: str | None
    citations: list[Citation]
    fallback_code: str
    message: str | None
    next_action: Literal["none", "contact_doctor", "seek_urgent_care", "retry"] = "none"
    answer_origin: Literal["rag", "clinician"] | None = None
    review_status: str
    retryable: bool
    created_at: datetime


class ReviewResolution(Version):
    outcome: Literal["approve", "decline"]
    answer: str | None = Field(default=None, min_length=1, max_length=4000)
    chunk_ids: list[UUID] = Field(default_factory=list, max_length=5)
    clinical_review_confirmed: StrictBool

    @model_validator(mode="after")
    def approved_evidence(self) -> Self:
        if not self.clinical_review_confirmed:
            raise ValueError("Clinical review must be explicitly confirmed")
        if self.outcome == "approve" and (not self.answer or not self.chunk_ids):
            raise ValueError("Approval requires reviewed text and sources")
        return self


class PreparedQuery(StrictModel):
    english: str = Field(min_length=1, max_length=4000)
    terms: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(
        min_length=1, max_length=20
    )
    ambiguous: StrictBool
    urgent: StrictBool
    # Provider attestation is only a routing signal, never clinical approval.
    qualifiers_preserved: StrictBool


class Claim(StrictModel):
    text: str = Field(min_length=1, max_length=1000)
    chunk_ids: list[UUID] = Field(min_length=1, max_length=5)


class Draft(StrictModel):
    claims: list[Claim] = Field(min_length=1, max_length=8)
    language: Literal["am", "en"]
    # Older gateways remain conservative until they explicitly opt into release.
    needs_review: StrictBool = True


class Evidence(StrictModel):
    chunk_id: UUID
    document_id: UUID
    title: str
    source_url: str
    checksum: str
    section: str
    pdf_page: int
    language: str
    content: str
    semantic_score: float | None = None

    def citation(self) -> Citation:
        return Citation.model_validate(
            self.model_dump(exclude={"content", "semantic_score"})
        )
