# Architecture — Dellivery NDR Rescue

## 1. System Overview
A single lightweight Python **FastAPI** service (`backend/main.py`) serves both the REST API (Eval Hooks + Ops Console + Simulator) and the static vanilla HTML/CSS/JS frontend (`frontend/`). No Docker build or Kubernetes orchestration is required for local development or Cloud Run source deployment (`Procfile` + `requirements.txt`).

```mermaid
flowchart LR
    WA["WhatsApp / Simulator UI"] --> API["FastAPI Service (backend/main.py)"]
    OPS["Ops Console UI"] --> API
    EVAL["Eval Harness / Grader"] --> API

    API --> SVC["Orchestrator (backend/service.py)"]
    SVC --> PII["PII Scrubber & Guardrail (backend/pii.py)"]
    SVC --> RULES["IST & Sunday Rules (backend/rules.py)"]
    PII --> LLM["Gemini 2.5 Flash REST + Fallback (backend/llm_agent.py)"]
    SVC --> TMS["Resilient TMS Client (backend/tms_client.py)"]
    TMS -->|"Bearer + Idempotency-Key"| SANDBOX["Dellivery TMS Sandbox"]
    SVC --> DB[("PostgreSQL (Prod) / SQLite (Local)")]
```

## 2. Database Schema & Data Integrity
Six normalized tables in `backend/models.py`:
- **`ndr_events`** (append-only): Records every NDR open/close event per `(tenant_hash, awb)`. Multiple NDR attempts per shipment are expected.
- **`conversations`**: Unique constraint on `(tenant_hash, awb)` so repeated `POST /api/eval/conversations` calls resume cleanly without duplicating or corrupting state. Stores `pending_action_json`, `human_takeover`, `opted_out`, and `reminder_sent`.
- **`messages`**: Ordered transcript (`bot | customer | operator | system`).
- **`timeline_events`**: Immutable per-AWB audit log with `UNIQUE(tenant_hash, awb, dedup_key)` so retries never duplicate timeline rows.
- **`write_intents`**: Crash-safe idempotency journal with `UNIQUE(idempotency_key)` tracking `pending | succeeded | failed`, retry count, and reconciled TMS responses.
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
4. **Dropped-Response Reconciliation:** Every write is persisted as a `pending` `WriteIntent` first. If a `5xx` or timeout occurs after the write may have committed on TMS, the client calls `GET /v1/shipments/{awb}` and checks whether the target state is already applied before failing or retrying.

## 4. Key Engineering Trade-Offs
- **Direct Gemini REST over heavy SDKs:** Uses `httpx` directly against the Gemini `generateContent` REST endpoint (`responseMimeType: application/json`), cutting startup time and dependency weight while capturing exact `usageMetadata` token counts.
- **Deterministic Business Rules Outside the LLM:** The LLM extracts intent and entities from PII-scrubbed text, but IST date boundaries, Sunday rejection, live pincode serviceability (fail-closed), brand prepaid policy, and refund/discount blocking are enforced deterministically in Python.
- **Explicit Confirmation Before Write:** No TMS write-back (except immediate `"STOP"` opt-out) executes until the customer explicitly confirms the proposed action, preventing misparsed dates or addresses from triggering bad dispatches.
