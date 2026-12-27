"""Private questions, approved evidence and version-fenced publication."""

from datetime import datetime, timezone
from uuid import uuid4

from psycopg import sql
from psycopg.types.json import Jsonb

from app.config import get_settings
from app.core.errors import Conflict, ConsentRequired, FeatureUnavailable, NotFound
from app.db import idempotency
from app.db.data import current_user_id, normalize, transaction
from app.models.guidance import Evidence, GuidanceResponse
from app.services.guidance.retrieval import cosine, fuse

ELIGIBLE = """FROM guidance_chunks ch JOIN guidance_documents doc ON doc.id=ch.document_id
 JOIN guidance_releases rel ON rel.id=doc.release_id
 WHERE doc.release_id=%s AND rel.approved AND doc.approved AND NOT doc.revoked
 AND doc.expires_at>now() AND doc.role='clinical'"""
FIELDS = """ch.id AS chunk_id,doc.id AS document_id,doc.title,doc.source_url,
 doc.checksum,ch.section,ch.pdf_page,doc.language,ch.content"""


def source_query(template):
    # Only module-owned SQL fragments enter composition; values stay bound.
    return sql.SQL(template).format(fields=sql.SQL(FIELDS), eligible=sql.SQL(ELIGIBLE))


def require_enabled():
    if not get_settings().enable_guidance:
        raise FeatureUnavailable("Guidance is not enabled")


def control():
    with transaction() as conn:
        return conn.execute("""SELECT c.*,r.embedding_model,r.dimensions,r.approved
            FROM guidance_control c LEFT JOIN guidance_releases r ON r.id=c.active_release
            WHERE c.id""").fetchone()


def owned(request_id, lock=False):
    with transaction() as conn:
        row = conn.execute(
            "SELECT * FROM guidance_requests WHERE id=%s FOR UPDATE"
            if lock
            else "SELECT * FROM guidance_requests WHERE id=%s",
            (request_id,),
        ).fetchone()
        if row is None:
            raise NotFound("Guidance request not found")
        return row


def evidence(ids, release_id=None):
    if not ids:
        return []
    with transaction() as conn:
        release_id = release_id or control()["active_release"]
        rows = conn.execute(
            source_query("SELECT {fields} {eligible} AND ch.id=ANY(%s)"),
            (release_id, list(ids)),
        ).fetchall()
        return [Evidence.model_validate(row) for row in rows]


def retrieve(release_id, embedding, terms, backend=None):
    """Bounded exact cosine baseline; optional pgvector exact cosine operator."""
    with transaction() as conn:
        if (backend or get_settings().guidance_semantic_backend) == "pgvector":
            rows = conn.execute(
                source_query(
                    "SELECT {fields},1-(ch.embedding::vector <=> %s::vector) AS semantic_score {eligible} ORDER BY ch.embedding::vector <=> %s::vector,ch.id LIMIT 20"
                ),
                (str(embedding), release_id, str(embedding)),
            ).fetchall()
            semantic = [Evidence.model_validate(row) for row in rows]
        else:
            rows = conn.execute(
                source_query(
                    "SELECT {fields},ch.embedding {eligible} ORDER BY ch.id LIMIT 5001"
                ),
                (release_id,),
            ).fetchall()
            if len(rows) > 5000:
                raise ValueError("Exact index capacity exceeded")
            semantic = []
            for row in rows:
                score = cosine(embedding, row.pop("embedding"))
                semantic.append(
                    Evidence.model_validate({**row, "semantic_score": score})
                )
            semantic.sort(key=lambda e: (-(e.semantic_score or 0), str(e.chunk_id)))
            semantic = semantic[:20]
        # plainto_tsquery treats terms as data; OR combines reviewed clinical terms.
        lexical = conn.execute(
            source_query("""SELECT {fields} {eligible}
            AND ch.lexical @@ (SELECT string_agg(plainto_tsquery('english',term)::text,' | ')::tsquery
              FROM unnest(%s::text[]) term WHERE plainto_tsquery('english',term)::text<>'')
            ORDER BY ts_rank_cd(ch.lexical,(SELECT string_agg(plainto_tsquery('english',term)::text,' | ')::tsquery
              FROM unnest(%s::text[]) term WHERE plainto_tsquery('english',term)::text<>'')) DESC,ch.id LIMIT 20"""),
            (release_id, terms, terms),
        ).fetchall()
        return fuse(semantic, [Evidence.model_validate(row) for row in lexical])


def enqueue(conn, row):
    conn.execute(
        """INSERT INTO background_jobs(user_id,kind,dedupe_key,payload,due_at)
        VALUES(%s,'guidance.generate',%s,%s,now()) ON CONFLICT DO NOTHING""",
        (
            row["user_id"],
            f"guidance:{row['id']}:{row['attempt']}",
            Jsonb({"request_id": str(row["id"]), "attempt": row["attempt"]}),
        ),
    )


def submit(question, key):
    require_enabled()
    idempotency.validate_key(key)
    uid, digest = current_user_id.get(), idempotency.request_hash(question.model_dump())
    with transaction() as conn:
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (f"guidance:{uid}:{key}",),
        )
        previous = conn.execute(
            "SELECT * FROM guidance_requests WHERE user_id=%s AND submission_key=%s",
            (uid, key),
        ).fetchone()
        if previous:
            if previous["request_hash"] != digest:
                raise Conflict("Retry key reused for another question")
            return response(previous)
        if (
            question.review_connection_id
            and not conn.execute(
                "SELECT enat_guidance_connection(%s) AS ok",
                (question.review_connection_id,),
            ).fetchone()["ok"]
        ):
            raise ConsentRequired("An active guidance reviewer connection is required")
        if (
            question.check_in_id
            and not conn.execute(
                "SELECT id FROM check_ins WHERE id=%s", (question.check_in_id,)
            ).fetchone()
        ):
            raise NotFound("Check-in not found")
        row = conn.execute(
            """INSERT INTO guidance_requests
            (id,user_id,question,language,submission_key,request_hash,check_in_id,review_connection_id,consented_at,review_status)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
            (
                uuid4(),
                uid,
                question.text,
                question.language,
                key,
                digest,
                question.check_in_id,
                question.review_connection_id,
                datetime.now(timezone.utc) if question.review_consent else None,
                "pending"
                if question.review_consent and control()["mode"] == "human_review"
                else "not_requested",
            ),
        ).fetchone()
        enqueue(conn, row)
        audit(conn, row, "submitted")
        return response(row)


def audit(conn, row, action):
    conn.execute(
        "INSERT INTO guidance_events(user_id,request_id,actor_id,action) VALUES(%s,%s,%s,%s)",
        (row["user_id"], row["id"], current_user_id.get(), action),
    )


def response(row):
    ctrl = control()
    status, reason, answer, citations = (
        row["status"],
        row["reason"],
        row["answer"],
        row["citations"],
    )
    if status == "answered" and (
        not get_settings().enable_guidance
        or ctrl["mode"] not in ("human_review", "automatic")
        or (reason == "grounded_guidance" and ctrl["mode"] != "automatic")
        or not ctrl["policy_approved"]
        or len(evidence([c["chunk_id"] for c in citations]))
        != len({c["chunk_id"] for c in citations})
    ):
        status, reason, answer, citations = "fallback", "evidence_unavailable", None, []
    message = (
        (
            ctrl["urgent_messages"]
            if reason == "urgent_concern"
            else ctrl["fallback_messages"]
        ).get(row["language"])
        if ctrl["policy_approved"]
        else None
    )
    stale = (datetime.now(timezone.utc) - row["attempted_at"]).total_seconds() > 120
    action = "none"
    if status in ("fallback", "failed"):
        action = "seek_urgent_care" if reason == "urgent_concern" else "contact_doctor"
        if reason in ("timeout", "capacity_exceeded", "provider_failure"):
            action = "retry"
    return GuidanceResponse(
        request_id=row["id"],
        status=status,
        version=row["version"],
        attempt=row["attempt"],
        answer=answer if status == "answered" else None,
        citations=citations if status == "answered" else [],
        fallback_code=reason,
        message=message if status != "answered" else None,
        next_action=action,
        answer_origin=("rag" if reason == "grounded_guidance" else "clinician")
        if status == "answered"
        else None,
        review_status=row["review_status"],
        retryable=row["attempt"] < 5
        and row["review_status"] not in ("resolved", "in_review", "cancelled")
        and (status in ("fallback", "failed") or (status == "processing" and stale)),
        created_at=row["created_at"],
    )


def retry(request_id, version):
    require_enabled()
    with transaction() as conn:
        row = owned(request_id, True)
        if row["version"] != version or not response(row).retryable:
            raise Conflict("Request cannot be retried at this version")
        row = conn.execute(
            """UPDATE guidance_requests SET attempt=attempt+1,version=version+1,
            status='processing',reason='processing',completed_at=NULL,attempted_at=now()
            WHERE id=%s RETURNING *""",
            (request_id,),
        ).fetchone()
        enqueue(conn, row)
        audit(conn, row, "retried")
        return response(row)


def revoke(request_id, version):
    with transaction() as conn:
        row = owned(request_id, True)
        if row["version"] != version:
            raise Conflict("Request changed")
        row = conn.execute(
            """UPDATE guidance_requests SET consent_revoked_at=now(),review_status='cancelled',
            version=version+1 WHERE id=%s RETURNING *""",
            (request_id,),
        ).fetchone()
        audit(conn, row, "consent_revoked")
        return response(row)


def feedback(request_id, helpful):
    with transaction() as conn:
        row = owned(request_id, True)
        conn.execute(
            "UPDATE guidance_requests SET feedback=%s WHERE id=%s",
            (helpful, request_id),
        )
        audit(conn, row, "feedback")


def finish(request_id, attempt, snapshot, reason, draft=None, sources=None):
    with transaction() as conn:
        row = owned(request_id, True)
        if row["attempt"] != attempt or row["status"] != "processing":
            return
        ctrl = conn.execute(
            "SELECT enat_guidance_locked_control() AS value"
        ).fetchone()["value"]
        if ctrl["epoch"] != snapshot["epoch"] or ctrl["mode"] == "off":
            reason, draft = "paused", None
        if (
            draft
            and ctrl["mode"] == "human_review"
            and (row["consent_revoked_at"] or row["review_status"] == "cancelled")
        ):
            reason, draft = "review_unavailable", None
        if (
            draft
            and ctrl["mode"] == "human_review"
            and not conn.execute(
                "SELECT enat_guidance_connection(%s) AS ok",
                (row["review_connection_id"],),
            ).fetchone()["ok"]
        ):
            reason, draft = "review_unavailable", None
        if draft and len(
            evidence([s.chunk_id for s in sources], snapshot["active_release"])
        ) != len(sources):
            reason, draft = "evidence_unavailable", None
        if draft:
            conn.execute(
                """INSERT INTO guidance_drafts(request_id,user_id,attempt,release_id,control_epoch,draft)
              VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(request_id) DO UPDATE SET attempt=excluded.attempt,
              release_id=excluded.release_id,control_epoch=excluded.control_epoch,draft=excluded.draft,created_at=now()""",
                (
                    row["id"],
                    row["user_id"],
                    attempt,
                    snapshot["active_release"],
                    snapshot["epoch"],
                    Jsonb(
                        {
                            "output": draft.model_dump(mode="json"),
                            "evidence": [e.model_dump(mode="json") for e in sources],
                        }
                    ),
                ),
            )
        if reason == "grounded_guidance" and draft:
            published = conn.execute(
                "SELECT enat_guidance_publish(%s,%s,%s) AS ok",
                (request_id, attempt, snapshot["epoch"]),
            ).fetchone()["ok"]
            if published:
                return
            reason = "evidence_unavailable"
        conn.execute(
            """UPDATE guidance_requests SET status='fallback',reason=%s,version=version+1,
                        completed_at=now() WHERE id=%s""",
            (reason, request_id),
        )
        if ctrl["mode"] == "automatic":
            conn.execute("SELECT enat_guidance_escalate(%s)", (request_id,))
        audit(conn, row, "generation_" + reason)
        conn.execute("SELECT enat_guidance_notify(%s)", (request_id,))


def review(request_id, action="read", version=None, answer=None, chunk_ids=None):
    require_enabled()
    with transaction() as conn:
        # Authorize before reading evidence or mutation; the definer checks again under lock.
        authorized = conn.execute(
            "SELECT enat_guidance_review(%s,'read') AS value", (request_id,)
        ).fetchone()["value"]
        if not authorized:
            raise NotFound("Review request not found")
        if action == "read":
            return authorized
        citations = [
            e.citation().model_dump(mode="json") for e in evidence(chunk_ids or [])
        ]
        if action == "resolve" and len(citations) != len(set(chunk_ids or [])):
            raise Conflict("Evidence is no longer available")
        result = conn.execute(
            "SELECT enat_guidance_review(%s,%s,%s,%s,%s) AS value",
            (request_id, action, version, answer, Jsonb(citations)),
        ).fetchone()["value"]
        if not result:
            raise NotFound("Review request not found")
        if result.get("conflict"):
            raise Conflict("Review or guidance policy changed")
        return normalize(result)


def queue(limit, after):
    require_enabled()
    with transaction() as conn:
        return conn.execute(
            "SELECT enat_guidance_review_queue(%s,%s) AS value", (limit, after)
        ).fetchone()["value"]
