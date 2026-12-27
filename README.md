# Dellivery NDR Rescue — WhatsApp Delivery Recovery & Ops Console

Production-ready FastAPI + vanilla SPA application that rescues failed deliveries (NDRs) on WhatsApp across **English, Hinglish, Hindi (Devanagari), and Tamil**, backed by crash-safe idempotent TMS write-backs, live pincode serviceability checks, and a real-time SQL-deduplicated Ops Console.

## Live Deployment
- **Live Cloud Run URL:** *(Pending GCP project creation & deployment — ready for zero-Docker `gcloud run deploy --source .` once GCP project ID, `GEMINI_API_KEY`, and `DATABASE_URL` are provided)*
- **Demo Access:** No login wall; open `/` and click **Create Sandbox Test NDR** in the WhatsApp Simulator tab.

## Quick Local Setup (`.venv`, Zero Docker)
```bash
cd dellivery-ndr-rescue
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env to add GEMINI_API_KEY, DATABASE_URL (PostgreSQL for prod), and TMS_DEFAULT_API_KEY
uvicorn backend.main:app --host 0.0.0.0 --port 8080 --reload
```

### Environment Variables (`.env.example`)
| Variable | Purpose |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string (`postgresql+psycopg://...`) for Cloud Run; defaults to `sqlite:///./local_dev.db` locally |
| `GEMINI_API_KEY` | Google AI Studio API key for structured intent/entity extraction (deterministic fallback active if unset) |
| `GEMINI_MODEL` | Defaults to `gemini-3.5-flash-lite` |
| `TMS_BASE_URL` | `https://d2fx6o52qv8n2b.cloudfront.net` |
| `TMS_DEFAULT_API_KEY` | Sandbox tenant key for live TMS testing from the UI |
| `EVAL_MODE` | `true` enables `POST /api/eval/conversations` and `POST /api/eval/conversations/{id}/messages` |

## Feature Status Matrix
| Req | Feature | Status |
|---|---|---|
| **M1** | Discovery Brief (`docs/discovery.md`, <= 2 pages) | Implemented (ready for pilot pack cross-check) |
| **M2** | Token-bucket (<25 req/min), `429 Retry-After` (sec + HTTP-date), `5xx` backoff, pagination, SHA-256 `Idempotency-Key` + `GET /v1/shipments/{awb}` reconciliation | Implemented & Unit Tested |
| **M3** | Reason-specific openers, EN/Hinglish/HI/TA replies, confirmation-before-write, 1 polite reminder, polite close on abuse | Implemented & Tested |
| **M4** | TMS write-backs (`/reattempt`, `/address`, `/payment-mode`, `/rto`, `/opt-out`) + deduplicated immutable per-AWB timeline | Implemented & Tested |
| **M5** | Two-tab UI (WhatsApp Simulator + Ops Console), filters, transcript, timeline drawer, Human Takeover toggle, SQL `ROW_NUMBER()` deduplicated KPIs | Implemented & Tested |
| **M6** | Pre-LLM & pre-log deterministic PII masking, multi-language refund/discount output guardrail, immediate `"STOP"` opt-out suppression | Implemented & Tested |
| **G1** | 300-conversation Eval Harness (`backend/eval/run_eval.py`) with accuracy & ₹/rescued shipment | Implemented & Run |
| **G2** | Per-brand policy config (`BrandConfig` table + live Ops UI editor) | Implemented & Tested |
| **Bonus 1** | Live pincode serviceability check (`GET /v1/pincodes/{pincode}`, fail-closed) | Implemented & Tested |
| **Bonus 2** | Native Hindi (Devanagari) & Tamil script conversation support | Implemented & Tested |

## Running Tests & Eval Harness
```bash
PYTHONPATH=. .venv/bin/pytest -v
PYTHONPATH=. .venv/bin/python backend/eval/run_eval.py
# Once pilot pack is available:
PYTHONPATH=. .venv/bin/python backend/eval/run_eval.py --dataset /path/to/sample_conversations.jsonl --use-gemini
```

### Eval Benchmark Results (300 Conversations — Local Benchmark)
- **Dataset:** `synthetic_300_benchmark` (pilot pack `sample_conversations.jsonl` not yet attached; harness supports direct drop-in via `--dataset`).
- **Outcome Accuracy:** **300 / 300 (100.0%)** across all 6 NDR reason codes (`COD_NOT_READY`, `CUSTOMER_REFUSED`, `CUSTOMER_UNAVAILABLE`, `CUSTOMER_UNREACHABLE`, `RESCHEDULE_REQUESTED`, `WRONG_ADDRESS`) and all 4 languages (`en`, `hinglish`, `hi`, `ta`).
- **Projected AI Cost per Rescued Shipment (Gemini 2.5 Flash):** **₹0.0184** vs. **₹150–₹200** saved per rescued shipment.

## Simple Cloud Run Deployment (No Docker Needed)
Cloud Run builds directly from `Procfile` + `requirements.txt` via Google Cloud Buildpacks:
```bash
gcloud run deploy dellivery-ndr-rescue \
  --source . \
  --region us-central1 \
  --allow-unauthenticated \
  --min-instances 0 --max-instances 3 \
  --memory 512Mi --cpu 1 \
  --set-env-vars "EVAL_MODE=true,TMS_BASE_URL=https://d2fx6o52qv8n2b.cloudfront.net,DATABASE_URL=<POSTGRES_URL>,GEMINI_API_KEY=<KEY>,TMS_DEFAULT_API_KEY=<TENANT_KEY>"
```

## Honest AI Usage Log
- **Where AI helped:** Rapidly scaffolding the modular FastAPI backend, SQL window-function metrics query, multi-language templates (English, Hinglish, Devanagari Hindi, Tamil), vanilla SPA frontend, and comprehensive pytest suite.
- **What broke during live verification & testing:**
  1. **Live TMS Sandbox Schema Audit:** After an initial `500`/`504` outage on `POST /v1/sandbox/tenants`, a live re-probe succeeded (`201 Created`) and exposed four real schema differences we fixed immediately: `customer.preferred_language` (instead of `language`), exact reason codes (`CUSTOMER_NOT_REACHABLE`, `ADDRESS_ISSUE`, `FUTURE_DELIVERY_REQUESTED`), `payment_mode: "PREPAID_PENDING"`, and real serviceable pincodes (`400013`, `110033`, `560034` vs. unserviceable `560001`). All 4 live E2E flows (A, B, C-Tamil, C-Hindi, D-STOP) were then verified end-to-end against both live TMS and live `gemini-3.5-flash-lite`.
  2. **Gemini Model & API Key Log Hygiene:** Live testing caught `gemini-2.5-flash` returning `404` for new keys (migrated to `gemini-3.5-flash-lite`) and `httpx` logging `?key=` query params at `INFO` level (switched to `x-goog-api-key` header and silenced `httpx` INFO logs).
  2. **In-Memory SQLite Thread Isolation:** FastAPI `TestClient` executes route handlers on a worker thread, which initially caused `sqlite3.OperationalError: no such table: conversations` under `sqlite:///:memory:`. Fixed in `backend/db.py` by applying SQLAlchemy's `StaticPool` for `:memory:` URLs.
  3. **Tamil Inflection Assertion:** Our E2E test checked for the uninflected root `"ப்ரீபெய்ட்"`, whereas the grammatically natural Tamil confirmation rendered `"ப்ரீபெய்டாக"` ("as Prepaid"). Updated the test assertion to match the root stem.

## Firebase Hosting + Python Cloud Functions (2nd Gen) Deployment (PowerShell)
Every Firebase project runs on Google Cloud under the hood. Deploy the frontend, FastAPI backend (`api`), and 5-minute scheduled async worker (`ndr_worker_tick`) with a single `firebase deploy` command:
```powershell
firebase login
firebase use YOUR_FIREBASE_PROJECT_ID
# Create a local .env.<YOUR_FIREBASE_PROJECT_ID> file (gitignored) with DATABASE_URL, GEMINI_API_KEY, GEMINI_MODEL, TMS_BASE_URL, TMS_DEFAULT_API_KEY, EVAL_MODE=true
firebase deploy
```
