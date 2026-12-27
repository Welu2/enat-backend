"""Actual restricted-role tests, entirely synthetic and offline."""

import asyncio
import os
from contextlib import contextmanager
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import get_settings
from app.core.errors import Conflict, DataUnavailable, NotFound
from app.db import data
from app.models.guidance import Draft, PreparedQuery, Question
from app.services.guidance import repository as repo
from app.services.guidance import service
from tests.integration.test_security_database import acting, db, pytestmark  # noqa: F401


@pytest.fixture
def guidance(db, monkeypatch):
    admin, patient, clinician = db
    config = get_settings().model_copy(
        update={
            "enable_guidance": True,
            "guidance_embedding_model": "synthetic-v1",
            "guidance_dimensions": 2,
            "database_url": os.environ["ENAT_TEST_APP_DSN"],
        }
    )
    for module in (repo, service):
        monkeypatch.setattr(module, "get_settings", lambda: config)
    connection, release, document, chunk = uuid4(), uuid4(), uuid4(), uuid4()
    admin.execute(
        "INSERT INTO clinician_profiles(user_id,display_name,guidance_reviewer) VALUES(%s,'Synthetic reviewer',true)",
        (clinician["id"],),
    )
    admin.execute(
        """INSERT INTO care_connections(id,patient_id,recipient_id,relationship,status,accepted_at,invite_token_hash)
        VALUES(%s,%s,%s,'clinician','active',now(),%s)""",
        (connection, patient["id"], clinician["id"], uuid4().hex * 2),
    )
    admin.execute(
        "INSERT INTO guidance_releases(id,name,embedding_model,dimensions) VALUES(%s,%s,'synthetic-v1',2)",
        (release, str(release)),
    )
    admin.execute(
        """INSERT INTO guidance_documents(id,release_id,title,source_url,checksum,language,role,jurisdiction,approved,expires_at,metadata)
      VALUES(%s,%s,'Synthetic guidance','https://example.invalid/source',%s,'en','clinical','ET',true,now()+interval '1 day','{}')""",
        (document, release, "a" * 64),
    )
    admin.execute(
        "INSERT INTO guidance_chunks(id,document_id,section,pdf_page,content,embedding) VALUES(%s,%s,'Headache guidance',2,'Synthetic headache guidance.',ARRAY[1.,0.])",
        (chunk, document),
    )
    admin.execute("UPDATE guidance_releases SET approved=true WHERE id=%s", (release,))
    admin.execute(
        """UPDATE guidance_control SET active_release=%s,mode='human_review',epoch=epoch+1,policy_approved=true,
        release_approval='{"configuration":{"generation_model":"","semantic_backend":"exact","min_similarity":0.5}}',fallback_messages='{"am":"የሙከራ መልእክት","en":"Synthetic fallback"}',urgent_messages='{"am":"የሙከራ መልእክት","en":"Synthetic urgent"}' WHERE id""",
        (release,),
    )
    admin.commit()
    yield admin, patient, clinician, connection, release, document, chunk
    admin.execute(
        "UPDATE guidance_control SET mode='off',policy_approved=false,epoch=epoch+1 WHERE id"
    )
    admin.commit()


@contextmanager
def worker(uid):
    with ConnectionPool(
        os.environ["ENAT_TEST_WORKER_DSN"],
        min_size=0,
        max_size=2,
        kwargs={"row_factory": dict_row},
    ) as pool:
        token = data.pool_override.set(pool)
        try:
            with acting(uid):
                yield
        finally:
            data.pool_override.reset(token)


def submit(patient, connection):
    with acting(patient["id"]):
        return repo.submit(
            Question(
                text="ራስ ምታት",
                confirmed=True,
                review_connection_id=connection,
                review_consent=True,
            ),
            str(uuid4()),
        )


class FakeGateway:
    async def prepare(self, text, language):
        assert text == "ራስ ምታት" and language == "am"
        return PreparedQuery(
            english="headache",
            terms=["headache"],
            ambiguous=False,
            urgent=False,
            qualifiers_preserved=True,
        )

    async def embed(self, texts):
        assert texts == ["ራስ ምታት"]
        return [[1, 0]]

    async def generate(self, question, language, evidence):
        return Draft(
            language="am",
            claims=[{"text": "የሙከራ ምላሽ", "chunk_ids": [evidence[0].chunk_id]}],
        )


def test_end_to_end_review_and_revoked_source_hidden(guidance):
    admin, patient, clinician, connection, release, document, chunk = guidance
    submitted = submit(patient, connection)
    with worker(patient["id"]):
        asyncio.run(service.process(submitted.request_id, 1, FakeGateway()))
    with acting(patient["id"]):
        result = repo.response(repo.owned(submitted.request_id))
        assert (
            result.answer is None
            and not result.citations
            and result.fallback_code == "awaiting_review"
        )
        with pytest.raises(DataUnavailable):
            with data.transaction() as conn:
                conn.execute("SELECT * FROM guidance_drafts")
        with pytest.raises(DataUnavailable):
            with data.transaction() as conn:
                conn.execute(
                    "UPDATE guidance_requests SET answer='forged',reviewed_at=now(),status='answered' WHERE id=%s",
                    (submitted.request_id,),
                )
    with acting(clinician["id"]):
        with pytest.raises(NotFound):
            repo.owned(submitted.request_id)
        viewed = repo.review(submitted.request_id)
        assert viewed["draft"]["evidence"][0]["language"] == "en"
        claimed = repo.review(
            submitted.request_id, "claim", viewed["request"]["version"]
        )
        approved = repo.review(
            submitted.request_id,
            "resolve",
            claimed["request"]["version"],
            "የተገመገመ የሙከራ ምላሽ",
            [chunk],
        )
        assert approved["request"]["status"] == "answered"
        with pytest.raises(Conflict):
            repo.review(
                submitted.request_id,
                "resolve",
                claimed["request"]["version"],
                "stale",
                [chunk],
            )
    with acting(patient["id"]):
        assert (
            repo.response(repo.owned(submitted.request_id)).citations[0].pdf_page == 2
        )
    admin.execute("UPDATE guidance_documents SET revoked=true WHERE id=%s", (document,))
    admin.commit()
    with acting(patient["id"]):
        hidden = repo.response(repo.owned(submitted.request_id))
        assert hidden.answer is None and hidden.fallback_code == "evidence_unavailable"


def test_idempotency_consent_and_immutable_index(guidance):
    admin, patient, clinician, connection, release, document, chunk = guidance
    key = str(uuid4())
    question = Question(
        text="ራስ ምታት",
        confirmed=True,
        review_consent=True,
        review_connection_id=connection,
    )
    with acting(patient["id"]):
        a, b = repo.submit(question, key), repo.submit(question, key)
        assert a.request_id == b.request_id
        with pytest.raises(Conflict):
            repo.submit(question.model_copy(update={"text": "different"}), key)
        repo.revoke(a.request_id, a.version)
    with acting(clinician["id"]):
        with pytest.raises(NotFound):
            repo.review(a.request_id)
        assert all(
            UUID(item["request"]["id"]) != a.request_id
            for item in repo.queue(100, None)
        )
    with pytest.raises(psycopg.Error):
        with admin.transaction():
            admin.execute(
                "UPDATE guidance_chunks SET content='changed' WHERE id=%s", (chunk,)
            )
    admin.rollback()
    assert (
        admin.execute(
            "SELECT count(*) AS n FROM background_jobs WHERE dedupe_key=%s",
            (f"guidance:{a.request_id}:1",),
        ).fetchone()["n"]
        == 1
    )


@pytest.mark.parametrize("mode", ["human_review", "automatic"])
def test_unsafe_citation_globally_pauses(guidance, mode):
    admin, patient, clinician, connection, release, document, chunk = guidance
    admin.execute("UPDATE guidance_control SET mode=%s WHERE id", (mode,))
    admin.commit()

    class Unsafe(FakeGateway):
        async def generate(self, *args):
            return Draft(
                language="am", claims=[{"text": "የሙከራ ምላሽ", "chunk_ids": [uuid4()]}]
            )

    request = submit(patient, connection)
    with worker(patient["id"]):
        asyncio.run(service.process(request.request_id, 1, Unsafe()))
    assert (
        admin.execute("SELECT mode FROM guidance_control").fetchone()["mode"] == "off"
    )
    with acting(patient["id"]):
        assert repo.response(repo.owned(request.request_id)).answer is None


def test_epoch_change_fences_inflight_draft_and_old_attempt(guidance):
    admin, patient, clinician, connection, release, document, chunk = guidance
    request = submit(patient, connection)
    with worker(patient["id"]):
        snapshot = repo.control()
        sources = repo.retrieve(release, [1, 0], ["headache"])
        assert sources[0].chunk_id == chunk
        draft = Draft(
            language="am", claims=[{"text": "የሙከራ ምላሽ", "chunk_ids": [chunk]}]
        )
        admin.execute("UPDATE guidance_control SET epoch=epoch+1 WHERE id")
        admin.commit()
        repo.finish(request.request_id, 1, snapshot, "awaiting_review", draft, sources)
    assert not admin.execute(
        "SELECT * FROM guidance_drafts WHERE request_id=%s", (request.request_id,)
    ).fetchone()
    with acting(patient["id"]):
        row = repo.owned(request.request_id)
        retried = repo.retry(request.request_id, row["version"])
        assert retried.attempt == 2
    with worker(patient["id"]):
        repo.finish(request.request_id, 1, repo.control(), "timeout")
    with acting(patient["id"]):
        assert repo.owned(request.request_id)["status"] == "processing"


def test_operator_and_public_roles_cannot_read_patient_data(guidance):
    admin, patient, clinician, connection, release, document, chunk = guidance
    for role in ("anon", "authenticated", "service_role", "enat_guidance_operator"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with admin.transaction():
                admin.execute("SET LOCAL ROLE " + role)
                admin.execute("SELECT question FROM guidance_requests")
        admin.rollback()
    with acting(patient["id"]):
        assert repo.retrieve(release, [1, 0], ["the", "and"])[0].chunk_id == chunk


def automatic(admin):
    admin.execute("UPDATE guidance_control SET mode='automatic',epoch=epoch+1 WHERE id")
    admin.commit()


class RoutineGateway(FakeGateway):
    async def generate(self, question, language, evidence):
        return (await super().generate(question, language, evidence)).model_copy(
            update={"needs_review": False}
        )


@pytest.mark.parametrize("consent", [False, True])
def test_automatic_routine_answer_needs_no_individual_review(guidance, consent):
    admin, patient, clinician, connection, release, document, chunk = guidance
    automatic(admin)
    with acting(patient["id"]):
        request = repo.submit(
            Question(
                text="ራስ ምታት",
                confirmed=True,
                review_connection_id=connection if consent else None,
                review_consent=consent,
            ),
            str(uuid4()),
        )
    with acting(clinician["id"]):
        assert not repo.queue(100, None)
    with worker(patient["id"]):
        asyncio.run(service.process(request.request_id, 1, RoutineGateway()))
    with acting(patient["id"]):
        response = repo.response(repo.owned(request.request_id))
        assert response.status == "answered"
        assert response.answer == "የሙከራ ምላሽ"
        assert response.answer_origin == "rag"
        assert response.next_action == "none"
        assert response.review_status == "not_requested"
        assert response.citations[0].chunk_id == chunk
        assert repo.owned(request.request_id)["reviewed_at"] is None
        with pytest.raises(DataUnavailable):
            with data.transaction() as conn:
                conn.execute(
                    "SELECT enat_guidance_publish(%s,1,1)", (request.request_id,)
                )
    with acting(clinician["id"]):
        assert not repo.queue(100, None)
    assert not admin.execute(
        "SELECT 1 FROM reminders WHERE occurrence_key=%s",
        (f"guidance:{request.request_id}:1",),
    ).fetchone()
    admin.execute("UPDATE guidance_documents SET revoked=true WHERE id=%s", (document,))
    admin.commit()
    with acting(patient["id"]):
        response = repo.response(repo.owned(request.request_id))
        assert response.answer is None and response.answer_origin is None
        assert response.next_action == "contact_doctor"


@pytest.mark.parametrize(
    "condition,reason,action",
    [
        ("review", "doctor_required", "contact_doctor"),
        ("ambiguous", "clarification_required", "contact_doctor"),
        ("urgent", "urgent_concern", "seek_urgent_care"),
        ("weak", "weak_evidence", "contact_doctor"),
        ("timeout", "timeout", "retry"),
    ],
)
@pytest.mark.parametrize("consent", [False, True])
def test_automatic_uncertain_cases_contact_doctor(
    guidance, condition, reason, action, consent
):
    admin, patient, clinician, connection, release, document, chunk = guidance
    automatic(admin)

    class EscalationGateway(FakeGateway):
        async def prepare(self, *args):
            if condition == "timeout":
                raise TimeoutError()
            prepared = await super().prepare(*args)
            return prepared.model_copy(
                update={
                    "ambiguous": condition == "ambiguous",
                    "urgent": condition == "urgent",
                }
            )

        async def embed(self, *args):
            return [[0, 1]] if condition == "weak" else await super().embed(*args)

    with acting(patient["id"]):
        request = repo.submit(
            Question(
                text="ራስ ምታት",
                confirmed=True,
                review_connection_id=connection if consent else None,
                review_consent=consent,
            ),
            str(uuid4()),
        )
    with worker(patient["id"]):
        asyncio.run(service.process(request.request_id, 1, EscalationGateway()))
    with acting(patient["id"]):
        response = repo.response(repo.owned(request.request_id))
        assert response.status == "fallback" and response.answer is None
        assert not response.citations and response.answer_origin is None
        assert response.fallback_code == reason and response.next_action == action
        assert response.review_status == ("pending" if consent else "not_requested")
    with acting(clinician["id"]):
        queue = repo.queue(100, None)
        assert len(queue) == int(consent)
        if consent:
            claimed = repo.review(request.request_id, "claim", response.version)
            result = repo.review(
                request.request_id,
                "resolve",
                claimed["request"]["version"],
                "የተገመገመ የሙከራ ምላሽ",
                [chunk],
            )
            assert result["request"]["status"] == "answered"
    notification = admin.execute(
        "SELECT 1 FROM reminders WHERE occurrence_key=%s",
        (f"guidance:{request.request_id}:1",),
    ).fetchone()
    assert bool(notification) == consent


def test_automatic_publication_fences_pause_attempt_and_model_flag(guidance):
    admin, patient, clinician, connection, release, document, chunk = guidance
    automatic(admin)
    request = submit(patient, connection)
    with worker(patient["id"]):
        snapshot = repo.control()
        sources = repo.retrieve(release, [1, 0], ["headache"])
        draft = asyncio.run(RoutineGateway().generate("ራስ ምታት", "am", sources))
        admin.execute("UPDATE guidance_control SET mode='off',epoch=epoch+1 WHERE id")
        admin.commit()
        repo.finish(
            request.request_id, 1, snapshot, "grounded_guidance", draft, sources
        )
    with acting(patient["id"]):
        response = repo.response(repo.owned(request.request_id))
        assert response.answer is None and response.fallback_code == "paused"
        retry = repo.retry(request.request_id, response.version)
    automatic(admin)
    with worker(patient["id"]):
        snapshot = repo.control()
        repo.finish(
            request.request_id, 1, snapshot, "grounded_guidance", draft, sources
        )
        assert repo.owned(request.request_id)["status"] == "processing"
        # Even an erroneous worker routing decision cannot publish needs_review=true.
        draft.needs_review = True
        repo.finish(
            request.request_id,
            retry.attempt,
            snapshot,
            "grounded_guidance",
            draft,
            sources,
        )
    with acting(patient["id"]):
        assert repo.response(repo.owned(request.request_id)).answer is None


@pytest.mark.parametrize("routine", [False, True])
def test_revoked_sharing_does_not_share_automatic_cases(guidance, routine):
    admin, patient, clinician, connection, release, document, chunk = guidance
    automatic(admin)
    request = submit(patient, connection)
    with acting(patient["id"]):
        repo.revoke(request.request_id, request.version)
    with worker(patient["id"]):
        asyncio.run(
            service.process(
                request.request_id, 1, RoutineGateway() if routine else FakeGateway()
            )
        )
    with acting(patient["id"]):
        response = repo.response(repo.owned(request.request_id))
        assert response.review_status == "cancelled"
        assert response.status == ("answered" if routine else "fallback")
        assert response.next_action == ("none" if routine else "contact_doctor")
    with acting(clinician["id"]):
        assert not repo.queue(100, None)
        with pytest.raises(NotFound):
            repo.review(request.request_id)
