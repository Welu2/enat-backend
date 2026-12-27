from app.models.guidance import Draft, Evidence


class UnsafeDraft(ValueError):
    pass


def validate_draft(draft: Draft, evidence: list[Evidence], language: str) -> None:
    allowed = {e.chunk_id for e in evidence}
    if draft.language != language or any(
        not set(c.chunk_ids) <= allowed for c in draft.claims
    ):
        raise UnsafeDraft("Invalid citation or language")
    text = " ".join(c.text for c in draft.claims)
    if len(text) > 4000 or (
        language == "am" and not any("\u1200" <= c <= "\u137f" for c in text)
    ):
        raise UnsafeDraft("Invalid answer")
    # Citation membership is necessary, not sufficient evidence of entailment.
    # Automatic mode additionally requires an explicit needs_review=false routing
    # signal. Neither that signal nor this check guarantees clinical correctness.
