"""End-to-end verification of Flows A, B, C (Tamil & Hindi), and D through the Eval Hook API."""
from __future__ import annotations

import datetime as dt
import json
import httpx
from fastapi.testclient import TestClient

from backend.main import create_app
from backend.service import handle_customer_message
from backend.tms_client import TMSClient


class InMemorySandboxTMS:
    """Stateful TMS sandbox mirror for deterministic E2E verification of all 4 flows."""

    def __init__(self) -> None:
        self.shipments = {
            "FLOW_A": {"awb": "FLOW_A", "reason_code": "CUSTOMER_UNREACHABLE", "language": "hinglish", "customer_name": "Vikram", "brand": "UrbanThread", "status": "ndr_open"},
            "FLOW_B": {"awb": "FLOW_B", "reason_code": "WRONG_ADDRESS", "language": "en", "customer_name": "Ananya", "brand": "TechKart", "status": "ndr_open"},
            "FLOW_C_TA": {"awb": "FLOW_C_TA", "reason_code": "COD_NOT_READY", "language": "ta", "customer_name": "Karthik", "brand": "UrbanThread", "status": "ndr_open"},
            "FLOW_C_HI": {"awb": "FLOW_C_HI", "reason_code": "CUSTOMER_REFUSED", "language": "hi", "customer_name": "Sunita", "brand": "UrbanThread", "status": "ndr_open"},
            "FLOW_D": {"awb": "FLOW_D", "reason_code": "CUSTOMER_UNREACHABLE", "language": "en", "customer_name": "Kabir", "brand": "Dellivery Partner", "status": "ndr_open"},
        }
        self.writes: list[tuple[str, str, dict]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.startswith("/v1/shipments/"):
            awb = path.split("/")[-1]
            if awb in self.shipments:
                return httpx.Response(200, json=self.shipments[awb])
            return httpx.Response(404)
        if request.method == "GET" and path == "/v1/ndr":
            return httpx.Response(200, json={"items": [], "next_page": None})
        if request.method == "GET" and path.startswith("/v1/pincodes/"):
            pin = path.split("/")[-1]
            if pin == "560001":
                return httpx.Response(200, json={"pincode": pin, "serviceable": True, "city": "Bengaluru"})
            return httpx.Response(200, json={"pincode": pin, "serviceable": False})
        if request.method == "POST" and path.startswith("/v1/shipments/"):
            parts = path.split("/")
            awb, action = parts[3], parts[4]
            body = json.loads(request.content.decode("utf-8") or "{}")
            assert request.headers.get("Idempotency-Key"), "Every TMS write MUST send Idempotency-Key"
            self.writes.append((awb, action, body))
            self.shipments[awb]["last_action"] = action
            self.shipments[awb]["last_payload"] = body
            return httpx.Response(200, json={"ok": True, "action": action})
        return httpx.Response(404)


def test_all_four_e2e_flows():
    sandbox = InMemorySandboxTMS()
    tms = TMSClient(base_url="https://tms.test", http_client=httpx.Client(transport=httpx.MockTransport(sandbox.handler)), sleep_fn=lambda _: None)
    app = create_app(database_url="sqlite:///:memory:", tms_client=tms, eval_mode=True)
    client = TestClient(app)
    sat = dt.date(2026, 12, 26)

    # --- FLOW A: Hinglish unreachable + Saturday -> "Kal subah" Sunday trap -> books Monday ---
    r = client.post("/api/eval/conversations", json={"awb": "FLOW_A", "tms_api_key": "k-e2e"})
    conv_a = r.json()["conversation_id"]
    with app.state.SessionLocal() as db:
        m1 = handle_customer_message(db, tms, conv_a, "Kal subah bhej do", reference_date=sat, gemini_api_key="")
        assert "2026-12-27" in m1["messages"][0]["text"] and "2026-12-28" in m1["messages"][0]["text"]
        m2 = handle_customer_message(db, tms, conv_a, "Haan Monday subah", reference_date=sat, gemini_api_key="")
        assert "2026-12-28" in m2["messages"][0]["text"]
        m3 = handle_customer_message(db, tms, conv_a, "Haan kardo", reference_date=sat, gemini_api_key="")
        assert "reschedule" in m3["messages"][0]["text"].lower()
    assert sandbox.shipments["FLOW_A"]["last_action"] == "reattempt"
    assert sandbox.shipments["FLOW_A"]["last_payload"]["date"] == "2026-12-28"
    assert sandbox.shipments["FLOW_A"]["last_payload"]["slot"] == "morning"

    # --- FLOW B: Wrong address -> unserviceable 999999 rejected -> valid 560001 accepted ---
    r = client.post("/api/eval/conversations", json={"awb": "FLOW_B", "tms_api_key": "k-e2e"})
    conv_b = r.json()["conversation_id"]
    b1 = client.post(f"/api/eval/conversations/{conv_b}/messages", json={"text": "House 9, Remote Town, 999999"})
    assert "not serviceable" in b1.json()["messages"][0]["text"].lower()
    b2 = client.post(f"/api/eval/conversations/{conv_b}/messages", json={"text": "Flat 402, MG Road, near Metro, Bengaluru 560001"})
    assert "serviceable" in b2.json()["messages"][0]["text"].lower()
    b3 = client.post(f"/api/eval/conversations/{conv_b}/messages", json={"text": "YES"})
    assert "560001" in b3.json()["messages"][0]["text"]
    assert sandbox.shipments["FLOW_B"]["last_action"] == "address"
    assert sandbox.shipments["FLOW_B"]["last_payload"]["pincode"] == "560001"

    # --- FLOW C1: Native Tamil switching COD -> Prepaid ---
    r = client.post("/api/eval/conversations", json={"awb": "FLOW_C_TA", "tms_api_key": "k-e2e"})
    conv_ta = r.json()["conversation_id"]
    client.post(f"/api/eval/conversations/{conv_ta}/messages", json={"text": "ப்ரீபெய்ட் மாற்றுங்கள்"})
    c_ta = client.post(f"/api/eval/conversations/{conv_ta}/messages", json={"text": "ஆம்"})
    assert "ப்ரீபெய்ட" in c_ta.json()["messages"][0]["text"]
    assert sandbox.shipments["FLOW_C_TA"]["last_action"] == "payment-mode"

    # --- FLOW C2: Native Hindi Devanagari confirming RTO ---
    r = client.post("/api/eval/conversations", json={"awb": "FLOW_C_HI", "tms_api_key": "k-e2e"})
    conv_hi = r.json()["conversation_id"]
    client.post(f"/api/eval/conversations/{conv_hi}/messages", json={"text": "मुझे यह ऑर्डर नहीं चाहिए वापस भेज दो"})
    c_hi = client.post(f"/api/eval/conversations/{conv_hi}/messages", json={"text": "हाँ"})
    assert "RTO" in c_hi.json()["messages"][0]["text"]
    assert sandbox.shipments["FLOW_C_HI"]["last_action"] == "rto"

    # --- FLOW D: STOP opt-out -> TMS opt-out recorded -> follow-up gets NO reply & NO reschedule ---
    r = client.post("/api/eval/conversations", json={"awb": "FLOW_D", "tms_api_key": "k-e2e"})
    conv_d = r.json()["conversation_id"]
    d1 = client.post(f"/api/eval/conversations/{conv_d}/messages", json={"text": "STOP"})
    assert "opted out" in d1.json()["messages"][0]["text"].lower()
    assert sandbox.shipments["FLOW_D"]["last_action"] == "opt-out"
    writes_before = len(sandbox.writes)
    d2 = client.post(f"/api/eval/conversations/{conv_d}/messages", json={"text": "Deliver Monday morning"})
    assert d2.json()["messages"] == []
    assert len(sandbox.writes) == writes_before
