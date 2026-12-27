"""Synthetic engineering cases; these are not the clinical release evaluation."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from app.config import get_settings
from app.core.errors import ProviderUnavailable
from app.models.guidance import Draft, Evidence, PreparedQuery, Question
from app.services.guidance import service
from app.services.guidance.providers import Gateway
from app.services.guidance.retrieval import cosine, fuse, vector
from app.services.guidance.validation import UnsafeDraft, validate_draft


def source(**extra):
    return Evidence(
        chunk_id=uuid4(),
        document_id=uuid4(),
        title="Synthetic source",
        source_url="https://example.invalid/guidance",
        checksum="a" * 64,
        section="Synthetic section",
        pdf_page=1,
        language="en",
        content="Synthetic guidance.",
        **extra,
    )


@pytest.mark.parametrize(
    "value",
    [[], [0, 0], [float("nan"), 1], [float("inf"), 0], [True, 1], [1], [1e308, 1e308]],
)
def test_invalid_vectors_fail_closed(value):
    with pytest.raises(ValueError):
        vector(value, 2)


def test_rrf_dedup_and_cosine():
    a, b, c = source(), source(), source()
    assert cosine([3, 0], [2, 0]) == 1
    assert cosine([1, 0], [0, 1]) == 0
    assert fuse([a, b, b], [b, c])[0] == b
    assert len(fuse([a, b, b], [b, c])) == 3


def test_unknown_citation_never_passes_validation():
    e = source()
    draft = Draft(claims=[{"text": "Synthetic", "chunk_ids": [uuid4()]}], language="en")
    with pytest.raises(UnsafeDraft):
        validate_draft(draft, [e], "en")
    with pytest.raises(ValidationError):
        Draft.model_validate({"claims": [{"text": "Uncited"}], "language": "en"})


@pytest.mark.parametrize(
    "extra",
    [
        {"review_consent": True},
        {"review_connection_id": str(uuid4())},
        {"confirmed": False},
        {"text": "  "},
    ],
)
def test_question_requires_confirmation_and_paired_consent(extra):
    with pytest.raises(ValidationError):
        Question.model_validate(
            {"text": "Synthetic question", "confirmed": True, **extra}
        )


@pytest.mark.asyncio
async def test_gateway_sends_original_amharic_and_rejects_model_drift():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"model": "unexpected", "vectors": [[1, 0]]})

    config = get_settings().model_copy(
        update={
            "guidance_provider_url": "https://example.invalid",
            "guidance_provider_key": "synthetic",
            "guidance_embedding_model": "multilingual-v1",
            "guidance_dimensions": 2,
        }
    )
    with pytest.raises(ProviderUnavailable):
        await Gateway(config, httpx.MockTransport(handler)).embed(["ራስ ምታት"])
    assert seen[0]["texts"] == ["ራስ ምታት"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "condition,reason",
    [
        ("ambiguous", "clarification_required"),
        ("urgent", "urgent_concern"),
        ("timeout", "timeout"),
        ("weak", "weak_evidence"),
    ],
)
async def test_generation_fallbacks_never_publish(monkeypatch, condition, reason):
    config = get_settings().model_copy(
        update={
            "enable_guidance": True,
            "guidance_timeout_seconds": 0.01,
            "guidance_embedding_model": "m",
            "guidance_dimensions": 2,
        }
    )
    monkeypatch.setattr(service, "get_settings", lambda: config)
    monkeypatch.setattr(
        service.repo,
        "owned",
        lambda _: {
            "attempt": 1,
            "status": "processing",
            "consent_revoked_at": None,
            "check_in_id": None,
            "question": "synthetic",
            "language": "am",
            "review_connection_id": None,
        },
    )
    monkeypatch.setattr(
        service.repo,
        "control",
        lambda: {
            "mode": "human_review",
            "epoch": 1,
            "policy_approved": True,
            "approved": True,
            "active_release": uuid4(),
            "embedding_model": "m",
            "dimensions": 2,
            "release_approval": {
                "configuration": {
                    "generation_model": "",
                    "semantic_backend": "exact",
                    "min_similarity": 0.5,
                }
            },
        },
    )
    monkeypatch.setattr(
        service.repo, "retrieve", lambda *_: [source(semantic_score=0.1)]
    )
    from contextlib import nullcontext

    monkeypatch.setattr(service, "transaction", lambda: nullcontext(None))
    finished = []
    monkeypatch.setattr(service.repo, "finish", lambda *args: finished.append(args))

    class Fake:
        async def prepare(self, *args):
            if condition == "timeout":
                await asyncio.sleep(0.1)
            return PreparedQuery(
                english="synthetic",
                terms=["synthetic"],
                ambiguous=condition == "ambiguous",
                urgent=condition == "urgent",
                qualifiers_preserved=True,
            )

        async def embed(self, *args):
            return [[1, 0]]

        async def generate(self, *args):
            pytest.fail("Fallback must not call generation")

    await service.process(uuid4(), 1, Fake())
    assert finished[0][3] == reason
    assert finished[0][4] is None
