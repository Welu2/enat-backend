"""Guidance APIs use existing identity, rate limits and private response headers."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Header, Query, UploadFile

from app.dependencies import get_current_user_id
from app.models.guidance import (
    Feedback,
    GuidanceResponse,
    Question,
    ReviewResolution,
    Version,
)
from app.services.guidance import repository as repo

router = APIRouter(tags=["guidance"], dependencies=[Depends(get_current_user_id)])


@router.post("/guidance/questions", response_model=GuidanceResponse, status_code=202)
def submit(
    question: Question,
    key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
):
    return repo.submit(question, key)


@router.post("/guidance/transcriptions")
async def transcribe(audio: UploadFile = File(...)):
    """Return editable text only; the client must confirm it before submission."""
    from app.services.addis_ai import AddisAIClient
    from app.services.audio_upload import read_audio

    repo.require_enabled()
    content = await read_audio(audio)
    text = await AddisAIClient().transcribe(
        content, audio.filename or "audio.wav", audio.content_type or "audio/wav"
    )
    return {"text": text, "language": "am", "requires_confirmation": True}


@router.get("/guidance/questions/{request_id}", response_model=GuidanceResponse)
def read(request_id: UUID):
    return repo.response(repo.owned(request_id))


@router.post(
    "/guidance/questions/{request_id}/retry",
    response_model=GuidanceResponse,
    status_code=202,
)
def retry(request_id: UUID, body: Version):
    return repo.retry(request_id, body.expected_version)


@router.post(
    "/guidance/questions/{request_id}/revoke-review", response_model=GuidanceResponse
)
def revoke(request_id: UUID, body: Version):
    return repo.revoke(request_id, body.expected_version)


@router.post("/guidance/questions/{request_id}/feedback", status_code=204)
def feedback(request_id: UUID, body: Feedback):
    repo.feedback(request_id, body.helpful)


@router.get("/portal/guidance")
def queue(limit: Annotated[int, Query(ge=1, le=100)] = 50, after: UUID | None = None):
    return repo.queue(limit, after)


@router.get("/portal/guidance/{request_id}")
def review(request_id: UUID):
    return repo.review(request_id)


@router.post("/portal/guidance/{request_id}/claim")
def claim(request_id: UUID, body: Version):
    return repo.review(request_id, "claim", body.expected_version)


@router.post("/portal/guidance/{request_id}/resolve")
def resolve(request_id: UUID, body: ReviewResolution):
    return repo.review(
        request_id,
        "resolve" if body.outcome == "approve" else "decline",
        body.expected_version,
        body.answer,
        body.chunk_ids,
    )
