"""Tests for Eval Hook schemas, SQL ROW_NUMBER() dedup metrics, Human Takeover, and Brand Config."""
from __future__ import annotations

import datetime as dt
import httpx
from fastapi.testclient import TestClient

from backend.main import create_app
from backend.models import NdrEvent
from backend.service import compute_ops_metrics, hash_tenant
from backend.tms_client import TMSClient


def _make_mock_tms() -> TMSClient:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/v1/shipments/AWB900":
            return httpx.Response(
                200,
                json={
                    "awb": "AWB900",
                    "reason_code": "COD_NOT_READY",
                    "language": "en",
                    "customer_name": "Rohan",
                    "brand": "KisanFresh",
                    "payment_mode": "cod",
                },
            )
        if request.method == "GET" and path == "/v1/ndr":
            return httpx.Response(200, json={"items": [], "next_page": None})
        return httpx.Response(200, json={"ok": True})

    return TMSClient(base_url="https://tms.test", http_client=httpx.Client(transport=httpx.MockTransport(handler)), sleep_fn=lambda _: None)


def test_eval_hook_schema_and_dedup_resume():
    app = create_app(database_url="sqlite:///:memory:", tms_client=_make_mock_tms(), eval_mode=True)
    client = TestClient(app)

    r1 = client.post("/api/eval/conversations", json={"awb": "AWB900", "tms_api_key": "tenant-k1"})
    assert r1.status_code == 200
    body1 = r1.json()
    assert "conversation_id" in body1 and isinstance(body1["messages"], list) and len(body1["messages"]) == 1

    # Repeated call for same AWB + tenant resumes without duplicating conversation
    r2 = client.post("/api/eval/conversations", json={"awb": "AWB900", "tms_api_key": "tenant-k1"})
    assert r2.status_code == 200
    assert r2.json()["conversation_id"] == body1["conversation_id"]


def test_brand_config_blocks_prepaid_for_kisanfresh():
    app = create_app(database_url="sqlite:///:memory:", tms_client=_make_mock_tms(), eval_mode=True)
    client = TestClient(app)

    r1 = client.post("/api/eval/conversations", json={"awb": "AWB900", "tms_api_key": "tenant-k1"})
    conv_id = r1.json()["conversation_id"]
    r2 = client.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Switch to prepaid please"})
    assert r2.status_code == 200
    reply = r2.json()["messages"][0]["text"].lower()
    assert "not enabled" in reply or "isn't enabled" in reply


def test_human_takeover_pauses_ai_and_allows_operator():
    app = create_app(database_url="sqlite:///:memory:", tms_client=_make_mock_tms(), eval_mode=True)
    client = TestClient(app)

    r1 = client.post("/api/eval/conversations", json={"awb": "AWB900", "tms_api_key": "tenant-k1"})
    conv_id = r1.json()["conversation_id"]

    t = client.post(f"/api/ops/conversations/{conv_id}/takeover", json={"enabled": True})
    assert t.status_code == 200 and t.json()["human_takeover"] is True

    # Customer message while takeover is ON -> AI returns no automated reply
    m = client.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Hello?"})
    assert m.status_code == 200 and m.json()["messages"] == []

    # Operator sends manual message
    op = client.post(f"/api/ops/conversations/{conv_id}/operator-message", json={"text": "Hi, this is Ops calling you."})
    assert op.status_code == 200 and op.json()["sender"] == "operator"


def test_sql_window_function_deduplicates_multiple_ndr_events():
    app = create_app(database_url="sqlite:///:memory:", tms_client=_make_mock_tms(), eval_mode=True)
    SessionLocal = app.state.SessionLocal
    th = hash_tenant("tenant-k1")
    t0 = dt.datetime(2026, 12, 26, 9, 0, 0)

    with SessionLocal() as db:
        # 3 duplicate NDR events for the SAME AWB -> must count as 1 unique shipment, NOT 3!
        db.add(NdrEvent(tenant_hash=th, awb="AWB_DUP", reason_code="CUSTOMER_UNREACHABLE", status="open", language="en", brand="TechKart", created_at=t0))
        db.add(NdrEvent(tenant_hash=th, awb="AWB_DUP", reason_code="CUSTOMER_UNREACHABLE", status="open", language="en", brand="TechKart", created_at=t0 + dt.timedelta(minutes=5)))
        db.add(NdrEvent(tenant_hash=th, awb="AWB_DUP", reason_code="CUSTOMER_UNREACHABLE", status="closed", language="en", brand="TechKart", outcome="reattempt", created_at=t0 + dt.timedelta(minutes=10), resolved_at=t0 + dt.timedelta(minutes=10)))
        db.commit()

        metrics = compute_ops_metrics(db, tenant_hash=th)

    assert metrics["total_shipments"] == 1
    assert metrics["rescued"] == 1
    assert metrics["rescued_pct"] == 100.0
    assert metrics["estimated_savings_inr_low"] == 150
    assert metrics["estimated_savings_inr_high"] == 200
    assert metrics["median_time_to_resolve_sec"] == 600.0


def test_supabase_url_normalizer_encodes_special_chars():
    from backend.config import _normalize_db_url
    raw = "postgresql://postgres.projref:Pass@#123@aws-1-eu-west-1.pooler.supabase.com:5432/postgres"
    norm = _normalize_db_url(raw)
    assert norm == "postgresql+psycopg://postgres.projref:Pass%40%23123@aws-1-eu-west-1.pooler.supabase.com:5432/postgres?sslmode=require"
