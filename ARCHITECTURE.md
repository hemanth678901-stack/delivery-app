# Architecture — Dellivery NDR Rescue

## 1. System Overview
A single lightweight Python **FastAPI** application (`app.py` → `backend/main.py`) serves the REST API (Eval Hooks, Ops Console, Webhooks, Worker Controls) and the vanilla HTML/CSS/JS frontend (`frontend/`) from one HTTPS origin on **Vercel Serverless Functions (Fluid Compute)**, backed by **Supabase PostgreSQL** and automated **GitHub Actions CI/CD + scheduled ops worker**.

```mermaid
flowchart LR
    WA["WhatsApp / Simulator UI"] --> VERCEL["Vercel FastAPI ASGI (app.py -> backend/main.py)"]
    OPS["Ops Console UI"] --> VERCEL
    EVAL["Eval Harness / Grader"] --> VERCEL
    GHA["GitHub Actions Ops Cron (ops-worker.yml)"] -->|"Hourly /health + /worker/run-once"| VERCEL

    VERCEL --> SVC["Orchestrator (backend/service.py)"]
    VERCEL --> WRK["Async Queue & Auto-Reminder Worker (backend/worker.py)"]
    SVC --> PII["PII Scrubber & Guardrail (backend/pii.py)"]
    SVC --> RULES["IST & Sunday Rules (backend/rules.py)"]
    PII --> LLM["Gemini 3.5 Flash-Lite REST + Fallback (backend/llm_agent.py)"]
    SVC --> TMS["Resilient TMS Client (backend/tms_client.py)"]
    WRK --> TMS
    TMS -->|"Bearer + Idempotency-Key"| SANDBOX["Dellivery TMS Sandbox"]
    SVC --> DB[("Supabase PostgreSQL (Prod) / SQLite (Local)")]
    WRK --> DB
```

## 2. Database Schema & Data Integrity
Six normalized tables in `backend/models.py` (initialized lazily via thread-safe `ensure_db()` for serverless cold starts and `StaticPool` for in-memory SQLite tests):
- **`ndr_events`** (append-only): Records every NDR open/close event per `(tenant_hash, awb)`. Multiple NDR attempts per shipment are expected.
- **`conversations`**: Unique constraint on `(tenant_hash, awb)` so repeated `POST /api/eval/conversations` or webhook deliveries resume cleanly without duplicating state. Stores `pending_action_json`, `human_takeover`, `opted_out`, and `reminder_sent`.
- **`messages`**: Ordered transcript (`bot | customer | operator | system`).
- **`timeline_events`**: Immutable per-AWB audit log with `UNIQUE(tenant_hash, awb, dedup_key)` so retries never duplicate timeline rows.
- **`write_intents`**: Crash-safe idempotency & async outbox journal with `UNIQUE(idempotency_key)` tracking `pending | queued | succeeded | failed`, retry count, `next_retry_at`, and reconciled TMS responses.
- **`brand_configs`**: Per-brand tone, `allow_prepaid_switch`, `supported_languages`, and `max_reminders`.

### Deduplicated Ops Metrics Query (SQL Window Function)
To prevent duplicate NDR events from double-counting shipments or inflating Rescued %, `compute_ops_metrics()` runs a SQL CTE over `ndr_events`:
```sql
WITH ranked_ndrs AS (
    SELECT *, ROW_NUMBER() OVER (
        PARTITION BY tenant_hash, awb
        ORDER BY created_at DESC, id DESC
    ) AS rn
    FROM ndr_events
)
SELECT ... FROM ranked_ndrs WHERE rn = 1;
```

## 3. Crash-Safe Idempotency & TMS Resilience (`backend/tms_client.py`)
1. **Per-Key Token Bucket:** Capped at 24 req/min (<30 req/min limit) to avoid throttling under concurrent eval traffic.
2. **429 & 5xx Handling:** Parses `Retry-After` in both seconds and HTTP-date format; applies exponential backoff + jitter on `5xx` and network timeouts.
3. **Deterministic `Idempotency-Key`:** `SHA-256(f"{AWB}|{action}|{canonical_json(payload)}")`. Retries reuse the exact same key—never a random UUID.
4. **Dropped-Response Reconciliation:** Every write is persisted as a `pending` `WriteIntent` first. If a `5xx` or timeout occurs after the write may have committed on TMS, the client calls `GET /v1/shipments/{awb}` and checks whether the target state is already applied before retrying.

## 4. Async Write Queue (Outbox Pattern), Webhooks & Auto-Reminders (`backend/worker.py`)
- **Graceful Outage Queuing:** If TMS remains unavailable (`503`/timeout) after immediate retries, customer confirmations do not fail with `502`—the `WriteIntent` is marked `queued` with exponential backoff (`next_retry_at`), and the worker retries it later with the exact same SHA-256 `Idempotency-Key`.
- **1-Time Auto-Reminders:** `process_auto_reminders()` finds open, inactive conversations (default `240` minutes), sends at most one polite language-matched reminder (`reminder_sent = True`), and strictly skips opted-out (`STOP`) or human-takeover conversations.
- **Serverless & Long-Running Compatibility:** On traditional servers, FastAPI's `lifespan` runs `background_worker_loop` in-process; on Vercel serverless (`DISABLE_BACKGROUND_WORKER=true`), GitHub Actions (`.github/workflows/ops-worker.yml`) triggers `POST /api/ops/worker/run-once` hourly.
- **Idempotent Ingestion:** `POST /api/webhooks/tms` and `POST /api/ops/sync-ndrs` deduplicate per `(tenant_hash, awb)` before starting conversations.

## 5. Production Deployment & CI/CD Pipeline
- **Runtime:** Vercel Python ASGI (`pyproject.toml` `[tool.vercel] entrypoint = "app:app"`) + Supabase PostgreSQL Session Pooler (`pool_pre_ping=True`, `async def get_db()` session lifecycle).
- **CI (`.github/workflows/ci.yml`):** Runs on every push and PR—syntax & shell checks, secret-leak guard, full `pytest -v` suite (`21/21`), Vercel `app:app` serverless smoke test, and the 300-conversation Eval Harness accuracy gate (`>= 95%`).
- **CD (`.github/workflows/cd.yml`):** Automated Vercel production build & deploy on `main` (when `VERCEL_TOKEN`, `VERCEL_ORG_ID`, and `VERCEL_PROJECT_ID` secrets are configured) followed by live `/health` and `/api/ops/metrics` smoke checks.
- **Ops Monitor (`.github/workflows/ops-worker.yml`):** Hourly production `/health` check and `/api/ops/worker/run-once` execution.
- **Optional Static Split (Firebase Spark):** `frontend/config.js` (`window.DELLIVERY_API_BASE`) and `firebase.json` allow hosting `frontend/` on Firebase Hosting (Spark plan) pointed at the live Vercel API with CORS enabled.

## 6. Key Engineering Trade-Offs
- **Direct Gemini REST over heavy SDKs:** Uses `httpx` directly against the `gemini-3.5-flash-lite` `generateContent` REST endpoint (`responseMimeType: application/json`, `x-goog-api-key` header), minimizing cold-start bundle size while capturing exact `usageMetadata` token counts.
- **Deterministic Business Rules Outside the LLM:** The LLM extracts intent and entities from PII-scrubbed text, while IST date boundaries, Sunday rejection, live pincode serviceability (fail-closed), brand prepaid policy, and refund/discount blocking are enforced deterministically in Python.
- **Explicit Confirmation Before Write:** No TMS write-back (except immediate `"STOP"` opt-out) executes until the customer explicitly confirms the proposed action, preventing misparsed dates or addresses from triggering bad dispatches.
