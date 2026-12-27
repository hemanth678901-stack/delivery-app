# Dellivery NDR Rescue — WhatsApp Delivery Recovery & Ops Console

[![CI — Lint, Security, Tests & Eval Gate](https://github.com/hemanth678901-stack/delivery-app/actions/workflows/ci.yml/badge.svg)](https://github.com/hemanth678901-stack/delivery-app/actions/workflows/ci.yml)
[![CD — Deploy to Vercel Production & Smoke Test](https://github.com/hemanth678901-stack/delivery-app/actions/workflows/cd.yml/badge.svg)](https://github.com/hemanth678901-stack/delivery-app/actions/workflows/cd.yml)
[![Ops — Scheduled Health Check & Async Worker Tick](https://github.com/hemanth678901-stack/delivery-app/actions/workflows/ops-worker.yml/badge.svg)](https://github.com/hemanth678901-stack/delivery-app/actions/workflows/ops-worker.yml)

Production-ready **FastAPI + vanilla SPA** application built for the **India AI Open Round 2** challenge (*Save Failed Deliveries on WhatsApp*). It rescues failed deliveries (NDRs) across **English, Hinglish, Hindi (Devanagari), and Tamil**, backed by **Supabase PostgreSQL**, crash-safe idempotent TMS write-backs, an async write-retry outbox queue, live pincode serviceability checks, a real-time SQL-deduplicated Ops Console, and automated **GitHub Actions CI/CD** (Node 24 `@v7`).

## Live Production Deployment
- **Live URL (Vercel + Supabase PostgreSQL):** https://dellivery-ndr-rescue-nine-orpin.vercel.app
- **GitHub Repository:** https://github.com/hemanth678901-stack/delivery-app
- **Health Check:** `GET https://dellivery-ndr-rescue-nine-orpin.vercel.app/health` → `{"ok": true, "eval_mode": true}`
- **Live Ops Metrics (Supabase SQL `ROW_NUMBER()`):** `GET https://dellivery-ndr-rescue-nine-orpin.vercel.app/api/ops/metrics`
- **Round 2 Eval Hooks:** `POST /api/eval/conversations` and `POST /api/eval/conversations/{conversation_id}/messages` on the same base URL.
- **Demo Access:** Public (no login wall). Open `/` and click **Create Sandbox Test NDR** in the WhatsApp Simulator tab.

## Repository Structure
```text
├── app.py                         # Vercel ASGI serverless entrypoint (app:app)
├── pyproject.toml                 # Python 3.11+ dependencies & [tool.vercel] entrypoint
├── requirements.txt               # Lean production runtime dependencies
├── requirements-firebase.txt      # Optional Firebase Functions & pytest/werkzeug dev deps
├── .env.example                   # Environment variable template (cp .env.example .env)
├── deploy_vercel.sh               # One-command zero-cost Vercel production deploy script
├── deploy_cloud_shell.sh          # Optional Google Cloud Run + Firebase Hosting deploy script
├── firebase.json                  # Spark-compatible static Hosting config (frontend/)
├── backend/
│   ├── main.py                    # FastAPI app, Eval Hooks, Ops API, Webhooks, lazy ensure_db()
│   ├── service.py                 # Conversation orchestrator & SQL ROW_NUMBER() metrics
│   ├── worker.py                  # Async WriteIntent outbox retry & 1-time auto-reminders
│   ├── tms_client.py              # Token bucket, 429 Retry-After, SHA-256 Idempotency-Key
│   ├── llm_agent.py               # Gemini 3.5 Flash-Lite REST client + deterministic fallback
│   ├── rules.py                   # IST date windows, Sunday rejection, pincode serviceability
│   ├── pii.py                     # Deterministic PII scrubber & refund/discount guardrails
│   ├── models.py / db.py          # 6-table SQLAlchemy schema (Supabase Postgres / SQLite)
│   └── eval/                      # 300-conversation synthetic dataset & Eval Harness runner
├── frontend/                      # Zero-build vanilla HTML/CSS/JS Simulator, Ops & Brand UI
├── tests/                         # 21 pytest unit, E2E, resilience, worker & bridge tests
├── docs/                          # Discovery brief, walkthrough prep & fast deploy guide
└── .github/workflows/             # Production CI, Vercel CD & hourly ops-worker cron (@v7)
```

## Quick Local Setup (`.venv`, Zero Docker)
```bash
git clone https://github.com/hemanth678901-stack/delivery-app.git
cd delivery-app
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt pytest==8.3.4 werkzeug==3.1.3
cp .env.example .env
# Edit .env to add GEMINI_API_KEY, DATABASE_URL (Supabase PostgreSQL for prod), and TMS_DEFAULT_API_KEY
uvicorn backend.main:app --host 0.0.0.0 --port 8080 --reload
```

### Environment Variables (`.env.example`)
| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Supabase PostgreSQL Session Pooler URI (`postgresql+psycopg://...`) in production; defaults to `sqlite:///./local_dev.db` locally |
| `GEMINI_API_KEY` | Google AI Studio API key for structured intent/entity extraction (deterministic fallback active if unset) |
| `GEMINI_MODEL` | Defaults to `gemini-3.5-flash-lite` |
| `TMS_BASE_URL` | `https://d2fx6o52qv8n2b.cloudfront.net` |
| `TMS_DEFAULT_API_KEY` | Sandbox tenant key for live TMS testing and `/api/ops/sync-ndrs` |
| `EVAL_MODE` | `true` enables `POST /api/eval/conversations` and `POST /api/eval/conversations/{id}/messages` |
| `DISABLE_BACKGROUND_WORKER` | `false` locally/long-running servers; `true` on Vercel serverless (scheduled by `.github/workflows/ops-worker.yml`) |

## Feature Status Matrix
| Req | Feature | Status |
|---|---|---|
| **M1** | Discovery Brief (`docs/discovery.md`, <= 2 pages) | Implemented |
| **M2** | Token-bucket (<25 req/min), `429 Retry-After` (sec + HTTP-date), `5xx` backoff, pagination, SHA-256 `Idempotency-Key` + `GET /v1/shipments/{awb}` reconciliation | Implemented & Tested |
| **M3** | Reason-specific openers, EN/Hinglish/HI/TA replies, confirmation-before-write, 1 polite reminder, polite close on abuse | Implemented & Tested |
| **M4** | TMS write-backs (`/reattempt`, `/address`, `/payment-mode`, `/rto`, `/opt-out`) + deduplicated immutable per-AWB timeline | Implemented & Tested |
| **M5** | Two-tab UI (WhatsApp Simulator + Ops Console), filters, transcript, timeline drawer, Human Takeover toggle, SQL `ROW_NUMBER()` deduplicated KPIs | Implemented & Tested |
| **M6** | Pre-LLM & pre-log deterministic PII masking, multi-language refund/discount output guardrail, immediate `"STOP"` opt-out suppression | Implemented & Tested |
| **G1** | 300-conversation Eval Harness (`backend/eval/run_eval.py`) with accuracy & ₹/rescued shipment | Implemented & Verified (100%) |
| **G2** | Per-brand policy config (`BrandConfig` table + live Ops UI editor) | Implemented & Tested |
| **Bonus 1** | Live pincode serviceability check (`GET /v1/pincodes/{pincode}`, fail-closed) | Implemented & Tested |
| **Bonus 2** | Native Hindi (Devanagari) & Tamil script conversation support | Implemented & Tested |
| **Scale** | Async Write Queue (`WriteIntent` outbox), 1-time Auto-Reminders, TMS Webhooks (`/api/webhooks/tms`), Live Sync (`/api/ops/sync-ndrs`), Worker Tick (`/api/ops/worker/run-once`) | Implemented & Tested |
| **CI/CD** | GitHub Actions CI, automated Vercel CD, and hourly production health + worker cron (`@v7` Node 24) | Implemented & Passing |

## Production CI/CD (GitHub Actions — Node 24 `@v7`)
Three production workflows run in `.github/workflows/`:

1. **`ci.yml` — Continuous Integration (every push & pull request)**
   - Python bytecode compilation (`compileall`), shell syntax validation (`bash -n`), and a secret-leak guard blocking `.env` or hardcoded API keys/PATs.
   - Full offline `pytest -v` suite (**21/21 tests**) with mocks and in-memory SQLite.
   - Vercel serverless entrypoint verification (`from app import app` without ASGI `lifespan`).
   - 300-conversation Eval Harness gate enforcing `>= 95%` outcome accuracy.
2. **`cd.yml` — Continuous Deployment to Vercel Production (push to `main` & manual dispatch)**
   - Runs `vercel pull` → `vercel build --prod` → `vercel deploy --prebuilt --prod`, followed by live post-deploy smoke checks against `/health` and `/api/ops/metrics`.
   - Activates automatically once `VERCEL_TOKEN`, `VERCEL_ORG_ID`, and `VERCEL_PROJECT_ID` are set in GitHub Repository Secrets (skips cleanly if unset).
3. **`ops-worker.yml` — Scheduled Health Monitor & Serverless Async Worker (hourly + manual)**
   - Verifies live `GET /health` and triggers `POST /api/ops/worker/run-once?inactivity_minutes=240` to drain queued TMS write retries and dispatch 1-time auto-reminders on Vercel Hobby at **$0/month**.

## Production Deployment (Vercel + Supabase PostgreSQL)
- **Entrypoint:** `app.py` exposed via `[tool.vercel] entrypoint = "app:app"` in `pyproject.toml`, serving both the FastAPI API and static SPA (`frontend/`) from one HTTPS origin.
- **One-command deploy:**
  ```bash
  chmod +x deploy_vercel.sh
  ./deploy_vercel.sh
  ```
- **Optional Firebase Hosting (Spark Plan, Static Frontend Only):** `firebase.json` is Spark-compatible (`public: "frontend"`). To serve the UI from a `.web.app` domain pointed at the live Vercel API, set `window.DELLIVERY_API_BASE = "https://dellivery-ndr-rescue-nine-orpin.vercel.app"` in `frontend/config.js` and run `firebase deploy --only hosting`.

## Running Tests & Eval Harness
```bash
PYTHONPATH=. .venv/bin/python -m pytest -v
PYTHONPATH=. .venv/bin/python backend/eval/run_eval.py
# With pilot pack dataset:
PYTHONPATH=. .venv/bin/python backend/eval/run_eval.py --dataset /path/to/sample_conversations.jsonl --use-gemini
```

### Eval Benchmark Results (300 Conversations — Deterministic Offline Suite)
- **Pytest Suite:** **21 / 21 passed** (`test_api_and_metrics.py`, `test_e2e_flows.py`, `test_rules_and_pii.py`, `test_tms_client.py`, `test_worker_and_webhooks.py`).
- **Outcome Accuracy:** **300 / 300 (100.0%)** across all 6 NDR reason codes and all 4 languages (`en`, `hinglish`, `hi`, `ta`).
- **Projected AI Cost per Rescued Shipment (`gemini-3.5-flash-lite`):** **₹0.0184** vs. **₹150–₹200** saved per rescued shipment.

## Honest AI Usage Log
- **Where AI helped:** Scaffolding the FastAPI backend, SQL window-function metrics query, multilingual templates (English, Hinglish, Devanagari Hindi, Tamil), vanilla SPA frontend, pytest suite, and GitHub Actions CI/CD workflows.
- **Real issues caught & fixed during live verification:**
  1. **Live TMS Sandbox Schema Audit:** Verified `customer.preferred_language`, exact reason codes (`CUSTOMER_NOT_REACHABLE`, `ADDRESS_ISSUE`, `FUTURE_DELIVERY_REQUESTED`), `payment_mode: "PREPAID_PENDING"`, and live serviceable pincodes (`400013`, `110033`, `560034` vs. unserviceable `560001`).
  2. **Gemini Model & Log Hygiene:** Migrated to `gemini-3.5-flash-lite` and switched auth to `x-goog-api-key` headers while silencing `httpx` `INFO` logs.
  3. **Serverless Cold-Start DB Init & Async Teardown:** Converted `get_db()` to an `async def` generator (fixing `anyio.NoEventLoopError` under ASGI→WSGI bridges) and added thread-safe lazy `ensure_db()` initialization so Vercel serverless invocations auto-create tables even if ASGI `lifespan` is skipped.
  4. **Vercel `pyproject.toml` Dependency Resolution:** Populated `[project] dependencies` in `pyproject.toml` alongside `[tool.vercel] entrypoint = "app:app"` so Vercel's Python runtime installs all packages cleanly.
  5. **GitHub Actions Node 24 Migration (`@v7`) & Clean-Runner Dependencies:** Upgraded `actions/checkout`, `actions/setup-python`, and `actions/setup-node` to `@v7` after Node 20 runner removal, and added `werkzeug==3.1.3` to CI test dependencies.
