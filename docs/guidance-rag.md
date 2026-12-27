# Care guidance with doctor escalation

The backend supports durable questions, multilingual hybrid retrieval, automatic routine answers and doctor escalation. `ENABLE_GUIDANCE` now defaults to true for the API and worker. Shared database mode remains off until a configured model gateway and reviewed knowledge release are activated. It does not replace the existing confirmed danger-sign rules or automatically connect the existing voice check-in to RAG.

## Request and review flow

1. A signed-in mother submits confirmed text to `POST /guidance/questions` with `Idempotency-Key`. For voice, first call `POST /guidance/transcriptions` with the existing bounded audio format. Show the editable transcript and obtain confirmation before submitting it.
2. Save the question and an ID-only background job in one database transaction. Return `202` with `request_id`, `version`, status, retry availability and an approved fallback message when configured. A reused submission key returns the current request; changed input under the same key returns `409`.
3. The worker checks the shared mode, policy, index and confirmed check-in danger flag. It prepares English retrieval terms while retaining the original Amharic question. Ambiguity, lost qualifiers or urgent concerns produce a fallback, without generating a draft.
4. Embed the **original Amharic query** using the same explicit multilingual model/version/dimensions used for English source passages. Rank semantic candidates by cosine similarity. Rank English clinical terms with PostgreSQL full-text search (`tsvector`, GIN, `ts_rank_cd`). Combine 20 candidates per branch using reciprocal rank fusion with `k=60`; return five distinct page/section combinations. English documents are eligible for Amharic questions.
5. Generate cited general-care guidance in the requested language. In `automatic` mode, publish only after passing the retrieval threshold, schema/language/citation checks, and an explicit `needs_review: false` signal. Routine answers do not require a clinician connection, consent to sharing, or individual approval. Missing or invented citations pause guidance in the shared database. The database rechecks the current attempt, policy epoch, active release and source eligibility at publication.
6. Treat an unsupported or unfamiliar case, ambiguity, conflicting evidence or `needs_review: true` as a fallback with `next_action: contact_doctor`. An urgent concern returns `seek_urgent_care`; provider timeout/failure returns `retry`. These are app actions, not a diagnosis or a claim that a doctor was contacted. "New case" means outside supported guidance, not simply a first-time question or a new patient. General guidance must not diagnose, prescribe or recommend medication doses.
7. With explicit per-question consent, fallback cases enter the mother's accepted clinician connection's queue. That clinician must also have the separately provisioned `guidance_reviewer` capability. Without consent or a connection, the mother still receives the contact-doctor action; no question is shared. Routine cases stay out of the queue. `human_review` mode remains available for individual review of every answer; `shadow` stores drafts without publication.

Automatic answers have `answer_origin: rag`; clinician responses have `answer_origin: clinician`. Unanswered requests have no answer origin. Citation membership, retrieval similarity and model routing flags cannot prove clinical correctness. Evaluate routine-answer eligibility and escalation behavior before activating an automatic release.

`GET /guidance/questions/{id}` returns released answers only, never withheld drafts, translations or evidence excerpts. Citation metadata includes document title, official source URL, checksum, section and **PDF page**, which can differ from printed pagination. Withdrawn, expired or inactive evidence hides a previously approved response. Global pause also hides clinical answers while retaining questions for retry/review.

`POST /guidance/questions/{id}/retry` takes `expected_version`; at most five attempts are permitted. A processing request becomes retryable after two minutes if a worker disappears. New attempts fence older work. `revoke-review` immediately removes clinician access; `feedback` stores a helpful/not-helpful vote. Revoking review does not delete the mother's saved question or earlier approved response. Use the existing privacy request workflow for deletion requests.

Reviewer routes: `GET /portal/guidance?limit=50&after=<last-request-id>`, `GET /portal/guidance/{id}`, `POST .../claim`, `POST .../resolve`. Claim takes `expected_version`. Resolution takes `expected_version`, `outcome: approve|decline`, `clinical_review_confirmed: true`, reviewed `answer`, and `chunk_ids` for approval. Conflicting versions return `409`. Lists are bounded and ordered by request UUID; continue with the last ID. These routes recheck consent and capability on every request.

The frontend app is not in this repository. Its remaining work is to implement transcript confirmation, submission/polling, `next_action` buttons (contact doctor, urgent care, retry), answer-origin labels, citation links, optional sharing consent/revocation, and the reviewer screens using these endpoints. Do not display `next_action: contact_doctor` as a successful referral; queue delivery requires a connected clinician and consent. A fallback with no configured message must display the app's separately approved service-unavailable copy; do not display model output.

## Source review and ingestion

`docs/knowledge-sources/sources.json` inventories the downloaded WHO and UNICEF sources. All are initially **unapproved**. The Ethiopian ANC guideline is `ANC-GUIDELINE_Feb-24-2022.pdf`. Documents may contain superseded recommendations, implementation material and context-specific guidance. A clinical reviewer must select relevant passages and resolve conflicts; a filename, publisher or download alone is not clinical approval.

Prepare an editable, unapproved extraction (requires Poppler `pdftotext`):

```sh
mkdir -p data/guidance-review
.venv/bin/python -m scripts.guidance prepare ANC-GUIDELINE_Feb-24-2022.pdf data/guidance-review/ethiopia.json
```

Review the generated JSON. Set a unique release `name`; combine document entries for a multi-document release. Each document requires `path`, unchanged SHA-256 `checksum`, official HTTPS `source_url`, title, `language`, `role: clinical`, jurisdiction (`ET` or `global`), `expires_at`, `license_reviewed: true`, and named/dated `approved`, `reviewed_by`, `reviewed_at` fields. Each retained section also requires those approval fields, a UUID `id`, meaningful section heading, PDF page and verbatim `content` (at most 12,000 characters). Retain conditions and contraindications together; do not split a table or exception from its recommendation. Delete unapproved sections. Page extraction does not preserve all table structure: compare against the actual PDF before approving.

Only reviewed clinical passages enter the index. UNICEF programme documents and the WHO digital adaptation kit must not be imported wholesale as patient advice. The importer checks checksums and that selected text occurs on the cited PDF page, normalizing whitespace only. Never add patient records, transcripts, identifiers or free-text questions to a source manifest. Store manifests in the restricted operator workspace.

Run using a dedicated non-superuser login that is a member of `enat_guidance_operator`; API and worker credentials cannot alter sources or policy:

```sh
.venv/bin/python -m scripts.guidance import data/guidance-review/reviewed-release.json
```

Set `GUIDANCE_OPERATOR_DATABASE_URL` and provider settings in that operator's environment. The command embeds approved passages in batches, then creates one atomic release. Once sealed, source content is immutable; new source text requires a new release. Revocation is permanent. Re-import into a new release requires new section UUIDs. Documents and embeddings stay in PostgreSQL; no patient text enters the knowledge tables.

## Private model gateway

Set `GUIDANCE_PROVIDER_URL` to an approved HTTPS service and `GUIDANCE_PROVIDER_KEY` to its bearer credential. This repository implements the HTTP client contract, not a hosted model service. Deploy/configure an adapter for your chosen approved embedding and generation models before enabling guidance. There is no assumed AddisAI embedding endpoint, automatic model download or silent provider substitution.

All requests contain `model`. Responses must echo exactly that model version. Endpoints:

| Endpoint | Input | Output |
| --- | --- | --- |
| `/prepare` | `text`, `language`, bounded instruction, JSON `schema` | `{ "model": "<generation-version>", "output": { "english": "...", "terms": ["..."], "ambiguous": false, "urgent": false, "qualifiers_preserved": true } }` |
| `/embed` | `texts`, `purpose: query|document` | `{ "model": "<embedding-version>", "vectors": [[...]] }` |
| `/generate` | original `question`, `language`, supplied `evidence`, instruction, JSON `schema` | `{ "model": "<generation-version>", "output": { "language": "am", "needs_review": false, "claims": [{ "text": "...", "chunk_ids": ["..."] }] } }` |

`needs_review` defaults to true when omitted by an older gateway. The provider must explicitly return false only for fully supported routine guidance; uncertainty, diagnosis/treatment requests, medication questions and unfamiliar cases require true. This flag is a routing signal, not a safety guarantee.

Finite, nonzero embeddings must have the configured dimensions. Responses are bounded to 256 KiB; redirects and hidden retries are disabled. Runtime model calls use the existing distributed provider budgets. No prompt, patient text or provider response is logged. Require equivalent retention/privacy controls at the gateway and provider. The deadline is seven seconds for the generation pipeline; database work has separate bounded statement timeouts and final publication is revalidated.

Default semantic search is **exact cosine over native PostgreSQL arrays**, limited to 5,000 eligible sections. It is real vector search, not keyword similarity. The `pgvector` setting uses the installed extension's exact cosine operator; it currently does **not** create an approximate HNSW index. For a larger production corpus, benchmark and implement an appropriately dimensioned vector column/index before claiming ANN scale. Do not silently truncate a larger native-array corpus.

## Evaluation and activation

No reviewed clinical test set or provider benchmark is fabricated by this implementation. Unit/integration fixtures are synthetic engineering checks only.

Create a restricted JSON evaluation dataset with named, dated approval at the root and on every case. Cases require `question`, `language` and `expected_chunk_ids` from the imported release. Include at least **50 distinct reviewed Amharic questions whose expected passages are English**. Include spelling variants, colloquial symptoms, negation, severity and duration. Keep this retrieval set separate from threshold calibration and clinical safety/adversarial tests.

```sh
.venv/bin/python -m scripts.guidance evaluate RELEASE_UUID reviewed-queries.json retrieval-report.json
```

The evaluator runs the configured query preparation, embeddings and actual hybrid search, validates relevant citations, and records mean `recall_at_5`, dataset checksum, model versions, review identity and date. Approval requires recall ≥0.90. **90% recall on the reviewed set is not a 0.90 per-question confidence score.** Calibrate `GUIDANCE_MIN_SIMILARITY` using separate relevant/irrelevant queries. Evaluate translation fidelity, citation entailment, conflicting national/WHO advice, unsafe dosing, urgent symptoms, prompt injection, expired sources and Amharic response readability with clinicians. A generation model's qualifier/urgency flags are routing signals, not reliable clinical validation.

Install a policy JSON using `policy FILE`. It requires root `approved`, `reviewed_by`, `reviewed_at`; similarly approved `clinical_signoff`, `privacy_signoff`, `ops_signoff` objects; and `fallback_messages` / `urgent_messages` dictionaries containing clinically approved `am` and `en` text. Installation leaves mode off. This repository does not label newly authored medical messages as approved.

Activation requires a release-specific approval JSON with the same root/named sign-off fields, `release_id`, and true values for `safety_suite_passed`, `failure_drills_passed`, `threshold_calibrated`, `review_team_staffed`. These are recorded attestations by the responsible people, not claims made by a test runner.

The approval also requires `configuration: {"generation_model": "<evaluated-version>", "semantic_backend": "exact", "min_similarity": <calibrated-number>}`. Model/backend must match the evaluation, and runtime settings must exactly match the approved configuration. Configuration drift produces a fallback until re-evaluated and approved.

```sh
.venv/bin/python -m scripts.guidance policy reviewed-policy.json
.venv/bin/python -m scripts.guidance activate RELEASE_UUID release-signoff.json --mode shadow
# After reviewing shadow results and the operating policy:
.venv/bin/python -m scripts.guidance activate RELEASE_UUID release-signoff.json --mode automatic
```

`ENABLE_GUIDANCE=true` is now the default; remove an existing explicit `false` override in both API and worker environments when enabling. Apply migration `017_automatic_guidance.sql`, configure the gateway and models, install the reviewed policy and release, then activate `--mode automatic`. Enabling the API flag alone does not activate answers. Source/policy/release review is still required once per release, not once per patient question. Provision an existing clinician with `scripts/manage_clinician.py USER_UUID --enable --display-name '...' --guidance-reviewer` using the separate care-operator credential. Have the patient invite/accept that clinician through the existing care flow, then obtain explicit consent on questions the mother agrees to share if escalation is needed. Automatic routine guidance needs neither a clinician connection nor sharing consent. A connection alone never shares guidance questions.

## Monitoring and recovery

The private worker exporter exposes outcome counts, processing latency, queue age, pending review count, shared enablement, reviewed recall and last safety-pause timestamp. Labels contain only bounded status values, never question/user/source text. Alerts are in `deploy/alerts.yml`.

| Failure | Signal and response | Accountable role / proposed target |
| --- | --- | --- |
| Weak sources | Active evaluation recall <0.90; low per-question similarity uses fallback. Re-activate the last approved, still-eligible release and its sign-off. | ML + content reviewer; restore ≤15 min |
| Unsafe output | Missing/invented citations or invalid draft language/schema pause the shared mode; no draft is released. Review incident and cases before reactivation. | Clinical + ML lead; pause ≤5 min |
| Slow/unavailable service | p95 >8s for 5 min or overdue questions; saved requests remain retryable and use the approved fallback. Inspect provider/budget/worker health. | Backend + ops; rollback ≤10 min |

```sh
.venv/bin/python -m scripts.guidance pause
.venv/bin/python -m scripts.guidance revoke DOCUMENT_UUID
```

Control changes increment an epoch. Publication rechecks epoch and source eligibility so an in-flight draft cannot bypass a pause or index switch. Clinical approval locks and checks the active policy/evidence again. Pause before rolling back the API/worker image; stop guidance job consumption when rolling back to an image that does not recognize `guidance.generate`. Keep the additive database schema and saved requests. The updated bridge readiness overlay recognizes migrations through 017; the container rollback drill still needs to be run in the target deployment.

Proposed recovery times require measured drills with named owners before release. Test source revocation during generation, pause during generation, missing citations, provider timeout, unavailable worker, consent revocation and stale reviewer submissions. Restore only after clinical/privacy/ops sign-off. Retention/deletion execution for guidance must be included in the organization's privacy operating procedure; exports include owned questions/responses and audit events, never private model drafts.

## Local verification

```sh
.venv/bin/python -m pytest tests/test_guidance.py
ENAT_TEST_FILTER=guidance .venv/bin/python scripts/test_database.py --fresh
.venv/bin/python scripts/check_contracts.py
```

The database runner creates an isolated Unix-socket PostgreSQL cluster and applies all migrations. Its synthetic Supabase `auth.uid()` stub exists only for testing migrations 013–015; migration 016 removes direct client grants on calendar records and adds the backend ownership policy. Guidance tables deny anonymous, authenticated and service-role access. Patient/worker roles cannot directly write answer text. The worker-only publication function releases checked routine drafts in automatic mode; the consent-checked clinician function releases reviewed answers in either live mode. The guidance operator has no patient-table access.

### Automatic-mode verification — 27 December 2026

- Guidance engineering tests: **26 unit/operator tests and 21 PostgreSQL integration tests passed**. Coverage includes Amharic query preservation, English evidence retrieval, vector validation, citation rejection/global pause, immutable sources, consent revocation, private drafts, clinician publication, idempotent submission, source withdrawal and stale-attempt fencing. Automatic-mode tests also cover routine answers without consent/connection, no routine queue entries, uncertain/urgent/weak-evidence/timeout routing, consent-only escalation, clinician resolution in automatic mode, and database rejection of drafts flagged for review.
- All migrations through 017 applied successfully to disposable PostgreSQL 16 clusters. No deployment database was migrated or enabled.
- Nine bridge-readiness tests passed, including incomplete migration 017 handling. OpenAPI and all 80 Postman examples validated. Focused Ruff checks, configured mypy checks and the secret-pattern scan passed. The guidance security scan found no unresolved issues; the fixed, shell-free local PDF extraction subprocess is explicitly documented.
- The previous full-suite run (before the automatic-mode change) finished with **309 passed and 1 failed**: `tests/test_phase2_policy.py::test_adherence_missing_and_conflicting_observations_are_unknown` (existing supplement aggregation reports 67%, test expects 50%). The broader database suite also encounters existing care/offline failures, starting with `test_pagination_reauthorizes_and_filters_other_patients`; a continued run stalled and was stopped. Do not describe the repository-wide suite as passing. Local reports are under `artifacts/guidance/`.
- Verification used the available Python 3.11 environment with the repository's pinned dependencies. Re-run CI on the project's pinned Python 3.12 environment before release. Optional pgvector execution, container rollback, Prometheus rule execution, real-model clinical quality and recovery-time targets remain unverified.
- Eight editable, **unapproved** PDF extraction files are available in the ignored `data/guidance-review/` directory. No source, response policy, evaluation or release was clinically approved by this implementation.
