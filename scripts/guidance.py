"""Prepare reviewed evidence, import immutable releases, evaluate and operate RAG.

Only prepare needs no database/provider. Never put patient records in these inputs.
Run with python -m scripts.guidance --help. Operator credentials are separate.
"""

import argparse
import asyncio
import hashlib
import json
import os
import shutil

# Local operator-only PDF extraction; no shell is used.
import subprocess  # nosec B404
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from app.config import Settings
from app.db.data import pool_override
from app.services.guidance import repository
from app.services.guidance.providers import Gateway


def read_json(path):
    return json.loads(Path(path).read_text())


def reviewed(value):
    if (
        value.get("approved") is not True
        or not value.get("reviewed_by")
        or not value.get("reviewed_at")
    ):
        raise ValueError("A named, dated approval is required")
    when = datetime.fromisoformat(value["reviewed_at"].replace("Z", "+00:00"))
    if when.tzinfo is None or when > datetime.now(timezone.utc):
        raise ValueError("Review date must be timezone aware and not future dated")


def pdf_pages(path):
    executable = shutil.which("pdftotext")
    if not executable:
        raise ValueError("Install Poppler pdftotext")
    # Fixed utility and an absolute filename passed as an argument.
    text = subprocess.run(  # nosec B603
        [executable, "-layout", str(Path(path).resolve(strict=True)), "-"],
        check=True,
        capture_output=True,
        timeout=120,
    ).stdout.decode()
    return text.split("\f")


def prepare(pdf, output):
    path = Path(pdf).resolve(strict=True)
    pages = pdf_pages(path)
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    catalog = (
        Path(__file__).resolve().parents[1] / "docs/knowledge-sources/sources.json"
    )
    known = (
        next(
            (d for d in read_json(catalog)["documents"] if d["sha256"] == checksum), {}
        )
        if catalog.exists()
        else {}
    )
    role = known.get("role", "clinical")
    role = (
        "implementation"
        if "implementation" in role
        else "programme"
        if "programme" in role
        else "clinical"
    )
    result = {
        "name": "REPLACE_WITH_RELEASE_NAME",
        "documents": [
            {
                "path": str(path),
                "checksum": checksum,
                "title": known.get("title", path.stem),
                "source_url": known.get("source_page", ""),
                "language": "en",
                "role": role,
                "jurisdiction": "global" if known else "ET",
                "review_notes": known.get(
                    "notes",
                    "Compare against the original PDF and current national protocol.",
                ),
                "approved": False,
                "reviewed_by": "",
                "reviewed_at": "",
                "license_reviewed": False,
                "expires_at": "",
                "sections": [
                    {
                        "id": str(uuid4()),
                        "pdf_page": n,
                        "printed_page": "",
                        "section": "REVIEW_REQUIRED",
                        "content": page.strip(),
                        "approved": False,
                        "reviewed_by": "",
                        "reviewed_at": "",
                    }
                    for n, page in enumerate(pages, 1)
                    if page.strip()
                ],
            }
        ],
    }
    Path(output).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")


async def import_release(conn, path, settings):
    manifest = read_json(path)
    gateway = Gateway(settings)
    documents = manifest["documents"]
    if not documents or not settings.guidance_embedding_model:
        raise ValueError(
            "Reviewed documents and an explicit embedding model are required"
        )
    prepared = []
    # Validate every approval and source file before sending approved passages to the provider.
    for doc in documents:
        reviewed(doc)
        if doc["role"] != "clinical" or doc.get("license_reviewed") is not True:
            raise ValueError(
                "Only reviewed, licensed clinical passages belong in the patient index"
            )
        from urllib.parse import urlparse

        url = urlparse(doc["source_url"])
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("An HTTPS source citation is required")
        source = (Path(path).resolve().parent / doc["path"]).resolve(strict=True)
        if hashlib.sha256(source.read_bytes()).hexdigest() != doc["checksum"]:
            raise ValueError("Source checksum mismatch")
        expiry = datetime.fromisoformat(doc["expires_at"].replace("Z", "+00:00"))
        if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
            raise ValueError("Source review has expired")
        # Require selected text to occur in the actual PDF page; normalize whitespace only.
        extracted = pdf_pages(source)
        sections = doc["sections"]
        if not sections:
            raise ValueError("A source must contain approved sections")
        for section in sections:
            reviewed(section)
            UUID(section["id"])
            page = section["pdf_page"]
            content = section["content"].strip()
            if (
                not 1 <= page <= len(extracted)
                or not 1 <= len(content) <= 12000
                or not section["section"].strip()
            ):
                raise ValueError("Invalid reviewed passage")
            if " ".join(content.split()) not in " ".join(extracted[page - 1].split()):
                raise ValueError("Reviewed passage does not match its source page")
        prepared.append((doc, expiry, sections))
    if (
        sum(len(s) for _, _, s in prepared) > 5000
        and settings.guidance_semantic_backend == "exact"
    ):
        raise ValueError("Exact index is limited to 5000 sections")
    # No database transaction stays open during model calls.
    vectors = []
    texts = [s["content"].strip() for _, _, sections in prepared for s in sections]
    for offset in range(0, len(texts), 8):
        vectors.extend(await gateway.embed(texts[offset : offset + 8], "document"))
    index = iter(vectors)
    release = uuid4()
    with conn.transaction():
        conn.execute(
            "INSERT INTO guidance_releases(id,name,embedding_model,dimensions) VALUES(%s,%s,%s,%s)",
            (
                release,
                manifest["name"],
                settings.guidance_embedding_model,
                settings.guidance_dimensions,
            ),
        )
        for doc, expiry, sections in prepared:
            document = uuid4()
            metadata = {
                k: doc[k] for k in ("reviewed_by", "reviewed_at", "license_reviewed")
            }
            metadata["review_notes"] = doc.get("review_notes", "")
            metadata["passage_reviews"] = [
                {k: s[k] for k in ("id", "reviewed_by", "reviewed_at")}
                for s in sections
            ]
            conn.execute(
                """INSERT INTO guidance_documents(id,release_id,title,source_url,checksum,language,role,jurisdiction,approved,expires_at,metadata)
              VALUES(%s,%s,%s,%s,%s,%s,%s,%s,true,%s,%s)""",
                (
                    document,
                    release,
                    doc["title"],
                    doc["source_url"],
                    doc["checksum"],
                    doc["language"],
                    doc["role"],
                    doc["jurisdiction"],
                    expiry,
                    Jsonb(metadata),
                ),
            )
            for section in sections:
                conn.execute(
                    """INSERT INTO guidance_chunks(id,document_id,section,pdf_page,printed_page,content,embedding)
                    VALUES(%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        UUID(section["id"]),
                        document,
                        section["section"],
                        section["pdf_page"],
                        section.get("printed_page"),
                        section["content"].strip(),
                        next(index),
                    ),
                )
        # Approval means only eligible source material, never automatic clinical release.
        conn.execute(
            "UPDATE guidance_releases SET approved=true WHERE id=%s", (release,)
        )
        conn.execute(
            "INSERT INTO guidance_events(action,details) VALUES('index_imported',%s)",
            (Jsonb({"release_id": str(release), "sections": len(texts)}),),
        )
    return {"release_id": str(release), "sections": len(texts)}


async def evaluate(conn, release, dataset, output, settings, dsn):
    data = read_json(dataset)
    reviewed(data)
    cases = data["cases"]
    if len(cases) < 50 or len({c["question"] for c in cases}) != len(cases):
        raise ValueError(
            "At least 50 distinct clinician-reviewed questions are required"
        )
    row = conn.execute(
        "SELECT * FROM guidance_releases WHERE id=%s", (release,)
    ).fetchone()
    if (
        not row
        or row["embedding_model"] != settings.guidance_embedding_model
        or row["dimensions"] != settings.guidance_dimensions
    ):
        raise ValueError("Embedding model and release must match")
    gateway, recalls, languages = Gateway(settings), [], set()
    with ConnectionPool(
        dsn, min_size=0, max_size=1, kwargs={"row_factory": dict_row}
    ) as pool:
        token = pool_override.set(pool)
        try:
            for case in cases:
                reviewed(case)
                languages.add(case["language"])
                expected = {UUID(v) for v in case["expected_chunk_ids"]}
                if (
                    not expected
                    or case["language"] not in ("am", "en")
                    or not 1 <= len(case["question"]) <= 4000
                ):
                    raise ValueError(
                        "Evaluation case requires a question and relevant sections"
                    )
                known = repository.evidence(expected, release)
                if len(known) != len(expected) or (
                    case["language"] == "am" and any(e.language != "en" for e in known)
                ):
                    raise ValueError(
                        "Relevant English sections must exist in this eligible release"
                    )
                prepared = await gateway.prepare(case["question"], case["language"])
                embedding = (await gateway.embed([case["question"]]))[0]
                found = repository.retrieve(
                    release,
                    embedding,
                    prepared.terms,
                    settings.guidance_semantic_backend,
                )
                recalls.append(
                    len(expected & {e.chunk_id for e in found}) / len(expected)
                )
        finally:
            pool_override.reset(token)
    if sum(c["language"] == "am" for c in cases) < 50:
        raise ValueError("At least 50 Amharic-to-English cases are required")
    report = {
        "release_id": str(release),
        "embedding_model": settings.guidance_embedding_model,
        "generation_model": settings.guidance_generation_model,
        "semantic_backend": settings.guidance_semantic_backend,
        "dataset_sha256": hashlib.sha256(Path(dataset).read_bytes()).hexdigest(),
        "reviewed_by": data["reviewed_by"],
        "reviewed_at": data["reviewed_at"],
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "cases": len(cases),
        "recall_at_5": sum(recalls) / len(recalls),
        "citations_resolve": True,
    }
    conn.execute(
        "UPDATE guidance_releases SET evaluation=%s WHERE id=%s",
        (Jsonb(report), release),
    )
    Path(output).write_text(json.dumps(report, indent=2) + "\n")
    return report


def operate(conn, command, args):
    with conn.transaction():
        details = {}
        conn.execute("SELECT id FROM guidance_control WHERE id FOR UPDATE")
        if command == "pause":
            conn.execute(
                "UPDATE guidance_control SET mode='off',epoch=epoch+1,updated_at=now() WHERE id"
            )
        elif command == "policy":
            policy = read_json(args.file)
            reviewed(policy)
            details = {"policy": policy}
            for name in ("clinical_signoff", "privacy_signoff", "ops_signoff"):
                reviewed(policy[name])
            for messages in ("fallback_messages", "urgent_messages"):
                if any(
                    not isinstance(policy[messages].get(lang), str)
                    or not 1 <= len(policy[messages][lang]) <= 4000
                    for lang in ("am", "en")
                ):
                    raise ValueError(
                        "Approved Amharic and English messages are required"
                    )
            conn.execute(
                """UPDATE guidance_control SET policy_approved=true,fallback_messages=%s,
                urgent_messages=%s,policy_record=%s,mode='off',epoch=epoch+1,updated_at=now() WHERE id""",
                (
                    Jsonb(policy["fallback_messages"]),
                    Jsonb(policy["urgent_messages"]),
                    Jsonb(policy),
                ),
            )
        elif command == "activate":
            approval = read_json(args.file)
            reviewed(approval)
            details = {
                "release_id": str(args.release),
                "mode": args.mode,
                "approval": approval,
            }
            if str(args.release) != approval["release_id"] or any(
                approval.get(k) is not True
                for k in (
                    "safety_suite_passed",
                    "failure_drills_passed",
                    "threshold_calibrated",
                    "review_team_staffed",
                )
            ):
                raise ValueError(
                    "Release-specific safety, calibration, drills and staffing sign-off required"
                )
            for name in ("clinical_signoff", "privacy_signoff", "ops_signoff"):
                reviewed(approval[name])
            row = conn.execute(
                "SELECT * FROM guidance_releases WHERE id=%s", (args.release,)
            ).fetchone()
            evaluation = row["evaluation"] if row else {}
            config = approval.get("configuration", {})
            threshold = config.get("min_similarity")
            if (
                config.get("generation_model") != evaluation.get("generation_model")
                or config.get("semantic_backend") != evaluation.get("semantic_backend")
                or type(threshold) not in (int, float)
                or not -1 <= threshold <= 1
            ):
                raise ValueError(
                    "Approval must pin the evaluated model/backend and calibrated similarity threshold"
                )
            ctrl = conn.execute("SELECT * FROM guidance_control WHERE id").fetchone()
            if (
                not row
                or not row["approved"]
                or not ctrl["policy_approved"]
                or evaluation.get("cases", 0) < 50
                or evaluation.get("recall_at_5", 0) < 0.9
                or evaluation.get("citations_resolve") is not True
            ):
                raise ValueError(
                    "Policy and a passing reviewed retrieval evaluation are required"
                )
            if not conn.execute(
                "SELECT count(*) AS n FROM guidance_documents WHERE release_id=%s AND approved AND NOT revoked AND expires_at>now()",
                (args.release,),
            ).fetchone()["n"]:
                raise ValueError("Release has no eligible documents")
            conn.execute(
                "UPDATE guidance_control SET active_release=%s,mode=%s,release_approval=%s,epoch=epoch+1,updated_at=now() WHERE id",
                (args.release, args.mode, Jsonb(approval)),
            )
        elif command == "revoke":
            details = {"document_id": str(args.document)}
            if not conn.execute(
                "UPDATE guidance_documents SET revoked=true WHERE id=%s RETURNING id",
                (args.document,),
            ).fetchone():
                raise ValueError("Document not found")
            conn.execute(
                "UPDATE guidance_control SET epoch=epoch+1,updated_at=now() WHERE id"
            )
        conn.execute(
            "INSERT INTO guidance_events(action,details) VALUES(%s,%s)",
            ("operator_" + command, Jsonb(details)),
        )
    return {"operation": command, "completed": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("pdf")
    p.add_argument("output")
    p = sub.add_parser("import")
    p.add_argument("file")
    p = sub.add_parser("evaluate")
    p.add_argument("release", type=UUID)
    p.add_argument("dataset")
    p.add_argument("output")
    p = sub.add_parser("policy")
    p.add_argument("file")
    p = sub.add_parser("activate")
    p.add_argument("release", type=UUID)
    p.add_argument("file")
    p.add_argument(
        "--mode", choices=["shadow", "human_review", "automatic"], default="shadow"
    )
    p = sub.add_parser("revoke")
    p.add_argument("document", type=UUID)
    sub.add_parser("pause")
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare(args.pdf, args.output)
            print("Unapproved extraction saved for review")
            return
        dsn = os.environ["GUIDANCE_OPERATOR_DATABASE_URL"]
        settings = Settings(process_role="worker", worker_database_url=dsn)
        with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
            role = conn.execute(
                "SELECT pg_has_role(current_user,'enat_guidance_operator','member') AND NOT rolsuper AND NOT rolbypassrls AS ok FROM pg_roles WHERE rolname=current_user"
            ).fetchone()
            if not role or not role["ok"]:
                raise ValueError("Restricted guidance operator credentials required")
            if args.command == "import":
                result = asyncio.run(import_release(conn, args.file, settings))
            elif args.command == "evaluate":
                result = asyncio.run(
                    evaluate(
                        conn, args.release, args.dataset, args.output, settings, dsn
                    )
                )
            else:
                result = operate(conn, args.command, args)
        print(json.dumps(result))
    except Exception:
        # No provider body, document text, DSN or patient question in console output.
        raise SystemExit(
            "Guidance operation failed; check reviewed inputs, provider configuration and operator permissions"
        ) from None


if __name__ == "__main__":
    main()
