"""Grounded routine guidance with doctor escalation for uncertain cases."""

import asyncio
from time import monotonic

from prometheus_client import Counter, Histogram
from pydantic import ValidationError

from app.config import get_settings
from app.core.errors import ProviderUnavailable, RateLimited
from app.db.data import transaction
from app.services.guidance import repository as repo
from app.services.guidance.providers import Gateway
from app.services.guidance.validation import UnsafeDraft, validate_draft

REQUESTS = Counter(
    "enat_guidance_outcomes_total", "Guidance generation outcomes", ["reason"]
)
LATENCY = Histogram(
    "enat_guidance_duration_seconds",
    "Worker guidance processing duration",
    buckets=(0.5, 1, 2, 4, 6, 8, 12, 30),
)


async def process(request_id, attempt, gateway=None):
    settings = get_settings()
    start = monotonic()
    row, ctrl = repo.owned(request_id), repo.control()
    if row["attempt"] != attempt or row["status"] != "processing":
        return
    reason, draft, sources = "unavailable", None, []
    try:
        async with asyncio.timeout(settings.guidance_timeout_seconds):
            if not settings.enable_guidance or ctrl["mode"] == "off":
                reason = "paused"
            elif (
                not ctrl["policy_approved"]
                or not ctrl["approved"]
                or not ctrl["active_release"]
            ):
                reason = "policy_unapproved"
            elif (
                ctrl["embedding_model"] != settings.guidance_embedding_model
                or ctrl["dimensions"] != settings.guidance_dimensions
                or ctrl["release_approval"].get("configuration")
                != {
                    "generation_model": settings.guidance_generation_model,
                    "semantic_backend": settings.guidance_semantic_backend,
                    "min_similarity": settings.guidance_min_similarity,
                }
            ):
                reason = "index_mismatch"
            elif (
                row["consent_revoked_at"] is not None and ctrl["mode"] == "human_review"
            ):
                reason = "review_unavailable"
            else:
                # Keep existing confirmed danger-sign triage authoritative.
                with transaction() as conn:
                    checkin = (
                        conn.execute(
                            "SELECT danger_sign_triggered FROM check_ins WHERE id=%s",
                            (row["check_in_id"],),
                        ).fetchone()
                        if row["check_in_id"]
                        else None
                    )
                if checkin and checkin["danger_sign_triggered"]:
                    reason = "urgent_concern"
                else:
                    gateway = gateway or Gateway(settings, budget=True)
                    prepared = await gateway.prepare(row["question"], row["language"])
                    if prepared.urgent:
                        reason = "urgent_concern"
                    elif prepared.ambiguous or not prepared.qualifiers_preserved:
                        reason = "clarification_required"
                    else:
                        embedding = (await gateway.embed([row["question"]]))[0]
                        # ContextVars propagate into this bounded worker thread.
                        sources = await asyncio.to_thread(
                            repo.retrieve,
                            ctrl["active_release"],
                            embedding,
                            prepared.terms,
                        )
                        if (
                            not sources
                            or max(
                                (
                                    s.semantic_score
                                    if s.semantic_score is not None
                                    else -1
                                )
                                for s in sources
                            )
                            < settings.guidance_min_similarity
                        ):
                            reason = "weak_evidence"
                        else:
                            try:
                                draft = await gateway.generate(
                                    row["question"], row["language"], sources
                                )
                                validate_draft(draft, sources, row["language"])
                            except ValidationError as exc:
                                # Missing citations and malformed generated answers are safety failures.
                                raise UnsafeDraft("Invalid generated draft") from exc
                            if ctrl["mode"] == "automatic":
                                reason = (
                                    "doctor_required"
                                    if draft.needs_review
                                    else "grounded_guidance"
                                )
                            elif ctrl["mode"] == "shadow":
                                reason = "shadow_complete"
                            else:
                                reason = "awaiting_review"
                            if (
                                ctrl["mode"] == "human_review"
                                and not row["review_connection_id"]
                            ):
                                draft, reason = None, "review_unavailable"
    except UnsafeDraft:
        with transaction() as conn:
            conn.execute("SELECT enat_guidance_pause()")
        reason, draft = "safety_failure", None
    except TimeoutError:
        reason, draft = "timeout", None
    except RateLimited:
        reason, draft = "capacity_exceeded", None
    except (ProviderUnavailable, ValidationError, ValueError, TypeError):
        reason, draft = "provider_failure", None
    finally:
        LATENCY.observe(monotonic() - start)
    repo.finish(request_id, attempt, ctrl, reason, draft, sources)
    REQUESTS.labels(reason=reason).inc()
