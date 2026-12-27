"""Tests for Async Write Queue, Auto-Reminders, TMS Webhooks, Live Sync, and Multi-Turn Scrubbed Context."""
from __future__ import annotations

import datetime as dt
import httpx
from fastapi.testclient import TestClient

from backend.llm_agent import extract_turn_with_gemini
from backend.main import create_app
from backend.models import Conversation, WriteIntent
from backend.tms_client import TMSClient
from backend.worker import process_auto_reminders, run_worker_cycle


def test_async_write_queue_recovers_after_sustained_tms_503():
    """
    When TMS is down (sustained 503), confirmation does NOT crash with 502;
    it queues the WriteIntent and the background worker completes it with the exact same Idempotency-Key.
    """
    state = {"tms_down": True, "seen_keys": []}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/v1/shipments/AWB_Q1":
            return httpx.Response(200, json={"awb": "AWB_Q1", "reason_code": "CUSTOMER_NOT_REACHABLE", "language": "en", "brand": "Wakefit"})
        if request.method == "GET" and path == "/v1/ndr":
            return httpx.Response(200, json={"items": [], "next_page": None})
        if request.method == "POST" and path.endswith("/reattempt"):
            state["seen_keys"].append(request.headers.get("Idempotency-Key"))
            if state["tms_down"]:
                return httpx.Response(503, json={"error": "outage"})
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    tms = TMSClient(
        base_url="https://tms.test",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_retries=1,
        sleep_fn=lambda _: None,
    )
    app = create_app(database_url="sqlite:///:memory:", tms_client=tms, eval_mode=True)
    client = TestClient(app)

    r1 = client.post("/api/eval/conversations", json={"awb": "AWB_Q1", "tms_api_key": "k-q"})
    conv_id = r1.json()["conversation_id"]
    client.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Deliver 2026-12-28 morning"})
    # Confirm while TMS is down -> should succeed gracefully and queue the write
    r3 = client.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "YES"})
    assert r3.status_code == 200

    q_before = client.get("/api/ops/queue").json()
    assert q_before["queued"] == 1

    # Make next_retry_at due now and bring TMS back online
    with app.state.SessionLocal() as db:
        wi = db.query(WriteIntent).first()
        wi.next_retry_at = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(seconds=5)
        db.commit()

    state["tms_down"] = False
    cycle = run_worker_cycle(app.state.SessionLocal, tms, inactivity_minutes=240)
    assert cycle["writes"]["succeeded"] == 1
    assert cycle["queued_remaining"] == 0
    # Exact same deterministic SHA-256 key reused across initial attempt + async worker retry!
    assert len(set(state["seen_keys"])) == 1


def test_auto_reminders_send_once_and_respect_opt_out_and_takeover():
    app = create_app(database_url="sqlite:///:memory:", eval_mode=True)
    client = TestClient(app)

    c1 = client.post("/api/sandbox/create-ndr", json={"reason_code": "CUSTOMER_NOT_REACHABLE", "language": "en"}).json()["conversation_id"]
    c2 = client.post("/api/sandbox/create-ndr", json={"reason_code": "CUSTOMER_NOT_REACHABLE", "language": "en"}).json()["conversation_id"]
    c3 = client.post("/api/sandbox/create-ndr", json={"reason_code": "CUSTOMER_NOT_REACHABLE", "language": "en"}).json()["conversation_id"]

    # Opt out c2, enable human takeover on c3
    client.post(f"/api/conversations/{c2}/messages", json={"text": "STOP"})
    client.post(f"/api/ops/conversations/{c3}/takeover", json={"enabled": True})

    # Age all conversations by 5 hours
    with app.state.SessionLocal() as db:
        old_time = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(hours=5)
        for cid in (c1, c2, c3):
            conv = db.get(Conversation, cid)
            conv.updated_at = old_time
        db.commit()

        # Cycle 1: ONLY c1 should receive 1 polite reminder
        res1 = process_auto_reminders(db, inactivity_minutes=240)
        assert res1["reminders_sent"] == 1

        # Cycle 2: Nobody should receive a duplicate reminder
        res2 = process_auto_reminders(db, inactivity_minutes=240)
        assert res2["reminders_sent"] == 0


def test_webhook_receiver_and_live_sync_idempotency():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/ndr":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"awb": "SYNC_1", "brand": "Wakefit", "reason_code": "CUSTOMER_NOT_REACHABLE", "customer": {"name": "A", "preferred_language": "hinglish"}},
                        {"awb": "SYNC_2", "brand": "boAt", "reason_code": "ADDRESS_ISSUE", "customer": {"name": "B", "preferred_language": "ta"}},
                    ],
                    "next_page": 2,
                },
            )
        return httpx.Response(200, json={"ok": True})

    tms = TMSClient(base_url="https://tms.test", http_client=httpx.Client(transport=httpx.MockTransport(handler)), sleep_fn=lambda _: None)
    app = create_app(database_url="sqlite:///:memory:", tms_client=tms, eval_mode=True)
    client = TestClient(app)

    # Webhook ndr.created twice -> same conversation_id (idempotent)
    wh1 = client.post("/api/webhooks/tms", json={"event": "ndr.created", "data": {"awb": "WH_001", "brand": "Mamaearth", "reason_code": "COD_NOT_READY", "customer": {"preferred_language": "hi"}}})
    wh2 = client.post("/api/webhooks/tms", json={"event": "ndr.created", "data": {"awb": "WH_001", "brand": "Mamaearth", "reason_code": "COD_NOT_READY", "customer": {"preferred_language": "hi"}}})
    assert wh1.status_code == 200 and wh2.status_code == 200
    assert wh1.json()["conversation_id"] == wh2.json()["conversation_id"]

    # Sync live NDRs twice -> first syncs 2, second skips 2
    s1 = client.post("/api/ops/sync-ndrs?limit=2&tms_api_key=live-k1")
    s2 = client.post("/api/ops/sync-ndrs?limit=2&tms_api_key=live-k1")
    assert s1.status_code == 200 and s1.json()["synced"] == 2
    assert s2.status_code == 200 and s2.json()["synced"] == 0 and s2.json()["skipped"] == 2


def test_multi_turn_history_scrubs_pii_before_gemini():
    captured = []

    def fake_gemini(request: httpx.Request) -> httpx.Response:
        captured.append(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": '{"intent":"reattempt","language":"en","date":"2026-12-28","slot":"evening"}'}]}}],
                "usageMetadata": {"promptTokenCount": 180, "candidatesTokenCount": 40},
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(fake_gemini))
    res, payload = extract_turn_with_gemini(
        raw_customer_text="Actually make it evening instead",
        customer_name="Rohan Verma",
        current_language="en",
        reason_code="CUSTOMER_NOT_REACHABLE",
        has_pending_action=True,
        reference_date=dt.date(2026, 12, 26),
        gemini_api_key="fake-key",
        http_client=http,
        recent_history=[
            {"sender": "customer", "text": "Hi I am Rohan Verma, phone 9876543210, deliver Monday morning"},
            {"sender": "bot", "text": "Confirm Monday 2026-12-28 morning?"},
        ],
    )
    assert res.used_llm is True
    assert "Monday morning" in payload
    assert "9876543210" not in captured[0]
    assert "Rohan" not in captured[0]
    assert "Verma" not in captured[0]


def test_firebase_asgi_to_wsgi_bridge():
    import gc
    import json
    from pathlib import Path
    from a2wsgi import ASGIMiddleware
    from werkzeug.test import Client
    from werkzeug.wrappers import Response

    app = create_app(database_url="sqlite:///:memory:", eval_mode=True)
    client = Client(ASGIMiddleware(app), Response)
    assert client.get("/health").status_code == 200
    assert client.get("/").status_code == 200
    assert client.get("/styles.css").status_code == 200
    assert client.get("/config.js").status_code == 200
    assert client.get("/app.js").status_code == 200
    created = client.post("/api/sandbox/create-ndr", json={"reason_code": "CUSTOMER_NOT_REACHABLE", "language": "hinglish"})
    assert created.status_code == 200 and "conversation_id" in created.get_json()
    assert client.get("/api/ops/metrics").status_code == 200
    gc.collect()

    fb = json.loads((Path(__file__).resolve().parent.parent / "firebase.json").read_text(encoding="utf-8"))
    assert fb["hosting"]["public"] == "frontend"
    assert "functions" not in fb
    assert all("function" not in r for r in fb["hosting"].get("rewrites", []))
