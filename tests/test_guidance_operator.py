"""Operator gates reject unapproved material before embedding or publication."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.config import get_settings
from scripts import guidance


@pytest.mark.parametrize(
    "approval",
    [
        {},
        {"approved": False},
        {
            "approved": True,
            "reviewed_by": "Synthetic reviewer",
            "reviewed_at": "2999-01-01T00:00:00Z",
        },
    ],
)
def test_review_requires_named_dated_approval(approval):
    with pytest.raises(ValueError):
        guidance.reviewed(approval)


@pytest.mark.asyncio
async def test_import_rejects_unapproved_before_provider(tmp_path, monkeypatch):
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps({"name": "synthetic", "documents": [{"approved": False}]})
    )
    gateway = MagicMock()
    monkeypatch.setattr(guidance, "Gateway", lambda _: gateway)
    config = get_settings().model_copy(update={"guidance_embedding_model": "synthetic"})
    with pytest.raises(ValueError, match="approval"):
        await guidance.import_release(None, path, config)
    gateway.embed.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["programme", "implementation"])
async def test_nonclinical_documents_never_embed(tmp_path, monkeypatch, role):
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "name": "synthetic",
                "documents": [
                    {
                        "approved": True,
                        "reviewed_by": "Synthetic",
                        "reviewed_at": "2020-01-01T00:00:00Z",
                        "role": role,
                        "license_reviewed": True,
                    }
                ],
            }
        )
    )
    gateway = MagicMock()
    monkeypatch.setattr(guidance, "Gateway", lambda _: gateway)
    config = get_settings().model_copy(update={"guidance_embedding_model": "synthetic"})
    with pytest.raises(ValueError, match="clinical"):
        await guidance.import_release(None, path, config)
    gateway.embed.assert_not_called()


@pytest.mark.asyncio
async def test_changed_pdf_rejected_before_embedding(tmp_path, monkeypatch):
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(b"synthetic altered file")
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "name": "synthetic",
                "documents": [
                    {
                        "approved": True,
                        "reviewed_by": "Synthetic",
                        "reviewed_at": "2020-01-01T00:00:00Z",
                        "role": "clinical",
                        "license_reviewed": True,
                        "source_url": "https://example.invalid/source",
                        "path": "source.pdf",
                        "checksum": "a" * 64,
                        "expires_at": (
                            datetime.now(timezone.utc) + timedelta(days=1)
                        ).isoformat(),
                    }
                ],
            }
        )
    )
    gateway = MagicMock()
    monkeypatch.setattr(guidance, "Gateway", lambda _: gateway)
    config = get_settings().model_copy(update={"guidance_embedding_model": "synthetic"})
    with pytest.raises(ValueError, match="checksum"):
        await guidance.import_release(None, path, config)
    gateway.embed.assert_not_called()


def test_activation_requires_release_specific_safety_signoff(tmp_path):
    path = tmp_path / "approval.json"
    path.write_text(
        json.dumps(
            {
                "approved": True,
                "reviewed_by": "Synthetic",
                "reviewed_at": "2020-01-01T00:00:00Z",
                "release_id": str(uuid4()),
            }
        )
    )
    conn = MagicMock()
    with pytest.raises(ValueError, match="Release-specific"):
        guidance.operate(
            conn, "activate", SimpleNamespace(file=path, release=uuid4(), mode="shadow")
        )
    assert all(
        "UPDATE guidance_control" not in call.args[0]
        for call in conn.execute.call_args_list
    )
