# Discovery Brief — Dellivery NDR Rescue on WhatsApp

> **Grounding Note:** Built cleanly from scratch against the live Dellivery TMS Sandbox API documentation (`GET https://d2fx6o52qv8n2b.cloudfront.net/`) and Round 2 problem requirements. Once the pilot pack (`client_brief.md`, `kickoff_transcript.md`, `ndr_events.jsonl`, `sample_conversations.jsonl`) is available from the local laptop, exact brand-specific volumes and transcript quotes should be cross-checked against this baseline.

## 1. Users & Stakeholders
- **End Customers (Consignees):** Shoppers across Tier-1/2/3 India receiving COD and prepaid D2C orders in English, Hinglish, native Hindi (Devanagari), and native Tamil. They frequently miss daytime courier calls and prefer quick, low-friction WhatsApp replies over unknown phone calls.
- **Dellivery Ops Team (NDR Desk):** Operations executives currently handling failed deliveries via manual outbound calling, chasing updated addresses/landmarks, and keying re-attempts or RTOs into the TMS.
- **D2C Merchant Brands:** Partner sellers paying ₹150–₹200 in forward + reverse logistics, packaging, and inventory lock-up on every avoidable Return-to-Origin (RTO).

## 2. Current Manual Calling Workflow & Bottlenecks
1. Courier marks an attempt as failed (NDR: `CUSTOMER_UNREACHABLE`, `CUSTOMER_UNAVAILABLE`, `WRONG_ADDRESS`, `COD_NOT_READY`, `CUSTOMER_REFUSED`, `RESCHEDULE_REQUESTED`).
2. Ops downloads paginated NDR lists and manually dials customers during business hours.
3. Low pickup rates (<35% on unknown numbers), language friction, unverified pincodes on verbal address edits, and duplicate re-attempt entries across retries cause preventable RTOs and inflated Ops workload.

## 3. Measurable KPIs
| Metric | Baseline / Problem | Target with WhatsApp NDR Rescue |
|---|---|---|
| **RTO Rate (%)** | High avoidable RTOs from unreached NDRs | Reduce avoidable RTO by 20–35% on contacted NDRs |
| **Re-attempt Success / Rescued %** | Manual calling misses evening/non-English responders | Deduplicated unique-AWB rescued % tracked live via SQL window functions |
| **Unit Economics (Savings)** | ₹150–₹200 lost per avoidable RTO | ₹150–₹200 saved per rescued shipment vs. ~₹0.02 AI cost/rescue |
| **Median Time to Resolve** | Hours to next-day manual callback | Sub-5-minute median resolution via instant WhatsApp triggers |
| **Data Integrity** | Duplicate NDRs inflate attempt counts | Strict unique-AWB deduplication (`ROW_NUMBER()`) + idempotent TMS writes |

## 4. Explicit Scope vs. Non-Scope
**In Scope (Pilot v1):**
- Automated, reason-specific WhatsApp openers in English, Hinglish, Hindi (Devanagari), and Tamil.
- Structured intent/entity collection for re-attempts (IST `today..today+3`, never Sunday), address updates (with live `GET /v1/pincodes/{pincode}` serviceability check), COD-to-Prepaid switch (respecting per-brand policy), and RTO confirmation.
- Explicit customer confirmation before every TMS write-back; crash-safe deterministic `Idempotency-Key` writes with `GET /v1/shipments/{awb}` reconciliation.
- Ops Console with real-time SQL-deduplicated KPIs, per-AWB immutable timeline, Human Takeover toggle, and per-brand config.
- Safety: deterministic PII scrubbing before LLM calls/logs, zero refund/discount promises guardrail, and immediate `"STOP"` opt-out suppression.

**Out of Scope (Non-Scope for Pilot v1):**
- Processing refunds, partial cancellations, discounts, or payment gateway collection inside chat (redirected to seller support).
- Automated voice/IVR calling or courier route optimization.
- Multi-hop warehouse transfers for unserviceable pincodes (fail-closed; request alternate serviceable pincode or RTO).

## 5. Key Operational & Technical Risks
1. **TMS Flakiness & Dropped Responses:** The sandbox intentionally returns `429 Retry-After` (>30 req/min), random `5xx` errors, and dropped responses after commits. *Mitigation:* Per-key token bucket (<25 req/min), exponential backoff + jitter, deterministic SHA-256 `Idempotency-Key`, and `GET /v1/shipments/{awb}` reconciliation.
2. **Sunday / IST Timezone Traps:** A customer saying "tomorrow" on Saturday night IST must never book Sunday. *Mitigation:* All date math anchored strictly to `Asia/Kolkata`, rejecting Sunday and proposing Monday.
3. **Metric Inflation from Duplicate NDRs:** Multiple NDR events for the same AWB can double-count rescued %. *Mitigation:* All Ops KPIs run through a SQL CTE using `ROW_NUMBER() OVER (PARTITION BY tenant_hash, awb ORDER BY created_at DESC, id DESC)`.
4. **PII Leakage & Hallucinated Promises:** Sending raw customer phone/email/name to an LLM or promising refunds creates compliance/financial liability. *Mitigation:* Deterministic pre-LLM PII scrubbing and multi-language post-generation output guardrail.
