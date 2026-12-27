# 20-Minute AI Walkthrough Prep — Dellivery NDR Rescue

## 1. Explaining a Wrong Reschedule to Dellivery's Ops Head
- **Root-Cause Auditability:** Open the shipment in the **Ops Console** -> inspect the immutable **Per-AWB Timeline** (`ndr_received` -> `customer_message` -> `tms_write_attempted` -> `tms_write_succeeded` with the exact SHA-256 `Idempotency-Key`).
- **How We Prevent It:**
  1. **Explicit Confirmation Gate:** The bot never writes to `/reattempt` until the customer explicitly replies YES/हाँ/ஆம் to the exact echoed date + slot.
  2. **Deterministic IST Validation:** Even if the LLM extracts Sunday when a customer says "tomorrow" on Saturday, `backend/rules.py` deterministically rejects Sunday and proposes Monday.
  3. **Human Takeover:** For any disputed AWB, Ops clicks **Human Takeover** (pauses AI immediately) and sends a manual correction directly in the same thread.

## 2. Key Scoping & Engineering Trade-Offs
- **Python Rules > Pure LLM Autonomy:** LLMs are great at Hinglish/Hindi/Tamil intent extraction, but terrible at strict calendar/policy guarantees. Keeping date math, pincode serviceability (fail-closed), brand prepaid toggles, PII masking, and refund blocking in deterministic Python makes safety testable via `pytest`.
- **SQL `ROW_NUMBER()` over App-Level Counters:** Storing append-only `ndr_events` and deduplicating at query time via window functions guarantees Ops KPIs never drift or double-count when webhooks or pollers replay the same AWB.
- **No Docker / No Heavy JS Build Step:** Plain FastAPI + `Procfile` + vanilla HTML/CSS/JS keeps cold starts under 2 seconds on Cloud Run free tier (`--min-instances=0`) and simplifies debugging.

## 3. Week-1 Production Rollout KPIs
- **Safety & Reliability (Day 1–2):** 0% PII leakage in logs/prompts, 100% `"STOP"` suppression compliance, <1% TMS write failure rate after retries + reconciliation.
- **Operational Impact (Day 3–7):** Contacted-to-replied %, Rescued % (deduplicated unique AWBs), Median time-to-resolve (<5 min target), Human Takeover rate (<10% target), and net ₹ saved (`rescued * ₹175 - AI cost`).

## 4. Real Bugs Caught & Fixed During Build/Testing
1. **Live TMS Probe Finding:** `GET /` and `GET /health` succeeded (`200`), revealing the exact endpoint contract, while `POST /v1/sandbox/tenants` returned `500 INTERNAL` during our probe window. Kept `scripts/probe_tms.py` ready to re-verify as soon as a live tenant key is issued.
2. **SQLite `:memory:` Multi-Thread Bug:** FastAPI `TestClient` ran on a worker thread that couldn't see tables created on the main thread; fixed via SQLAlchemy `StaticPool`.
3. **Tamil Morphological Suffix:** Verified native Tamil grammar (`ப்ரீபெய்டாக`) in E2E tests alongside native Hindi Devanagari.
