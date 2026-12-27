"""Unit & contract tests for TMSClient: idempotency, 500 reconciliation, 429 Retry-After, pagination."""
from __future__ import annotations

import datetime as dt
import email.utils
import json

import httpx
import pytest

from backend.db import create_session_factory
from backend.tms_client import TMSClient, make_idempotency_key, parse_retry_after


def test_parse_retry_after_seconds_and_http_date():
    assert parse_retry_after("5") == 5.0
    assert parse_retry_after("1.5") == 1.5
    future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=30)
    http_date = email.utils.format_datetime(future, usegmt=True)
    parsed = parse_retry_after(http_date)
    assert 20.0 <= parsed <= 35.0


def test_429_retry_after_and_pagination():
    calls = []
    sleeps = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, json={"error": "rate_limited"})
        page = request.url.params.get("page", "1")
        if page == "1":
            return httpx.Response(200, json={"items": [{"awb": "AWB1"}, {"awb": "AWB2"}], "next_page": 2})
        return httpx.Response(200, json={"items": [{"awb": "AWB3"}], "next_page": None})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = TMSClient(base_url="https://tms.test", http_client=http, sleep_fn=lambda s: sleeps.append(s))
    items = client.list_ndrs("test-key", status="open")
    assert [x["awb"] for x in items] == ["AWB1", "AWB2", "AWB3"]
    assert sleeps and sleeps[0] == 1.0


def test_idempotency_key_reused_across_5xx_retries():
    seen_keys = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_keys.append(request.headers.get("Idempotency-Key"))
        if len(seen_keys) < 3:
            return httpx.Response(503, json={"error": "flaky"})
        return httpx.Response(200, json={"ok": True})

    _, SessionLocal = create_session_factory("sqlite:///:memory:")
    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = TMSClient(base_url="https://tms.test", http_client=http, sleep_fn=lambda _: None)

    payload = {"date": "2026-12-28", "slot": "morning", "note": "ok"}
    expected_key = make_idempotency_key("AWB100", "reattempt", payload)

    with SessionLocal() as db:
        res1 = client.execute_idempotent_write(db, "t1", "k1", "AWB100", "reattempt", payload)
        # Second call with same payload must be deduplicated from DB without hitting TMS again
        res2 = client.execute_idempotent_write(db, "t1", "k1", "AWB100", "reattempt", payload)

    assert len(seen_keys) == 3
    assert all(k == expected_key for k in seen_keys)
    assert res1["deduplicated"] is False
    assert res2["deduplicated"] is True


def test_dropped_response_500_reconciles_via_get_shipment():
    """Simulate a dropped 500 after TMS already applied the write; client reconciles cleanly."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/reattempt"):
            return httpx.Response(500, json={"error": "dropped_after_commit"})
        if request.method == "GET" and request.url.path == "/v1/shipments/AWB200":
            return httpx.Response(
                200,
                json={"awb": "AWB200", "status": "rescheduled", "reattempt": {"date": "2026-12-28", "slot": "evening"}},
            )
        return httpx.Response(404)

    _, SessionLocal = create_session_factory("sqlite:///:memory:")
    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = TMSClient(base_url="https://tms.test", http_client=http, max_retries=1, sleep_fn=lambda _: None)

    with SessionLocal() as db:
        res = client.execute_idempotent_write(
            db, "t1", "k1", "AWB200", "reattempt", {"date": "2026-12-28", "slot": "evening", "note": "ok"}
        )
    assert res.get("reconciled") is True


def test_pincode_serviceability_fail_closed():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/560001"):
            return httpx.Response(200, json={"pincode": "560001", "serviceable": True, "city": "Bengaluru"})
        return httpx.Response(404, json={"error": "not_found"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = TMSClient(base_url="https://tms.test", http_client=http, sleep_fn=lambda _: None)
    assert client.check_pincode("k1", "560001")["serviceable"] is True
    assert client.check_pincode("k1", "999999")["serviceable"] is False
