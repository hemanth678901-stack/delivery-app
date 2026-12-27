"""Tests for IST Sunday rollover, PII masking at LLM boundary, refund guardrail, and STOP opt-out."""
from __future__ import annotations

import datetime as dt

import httpx

from backend.llm_agent import extract_turn_with_gemini
from backend.pii import enforce_output_guardrail, scrub_pii
from backend.rules import is_opt_out, parse_date_from_text, validate_reattempt_date


def test_ist_saturday_tomorrow_rejects_sunday_proposes_monday():
    # Saturday, Dec 26, 2026 -> tomorrow is Sunday, Dec 27, 2026 -> propose Monday, Dec 28, 2026
    sat = dt.date(2026, 12, 26)
    parsed = parse_date_from_text("Kal subah bhej do", reference_date=sat)
    assert parsed == dt.date(2026, 12, 27)
    ok, reason, suggested = validate_reattempt_date(parsed, reference_date=sat)
    assert ok is False
    assert reason == "sunday_not_allowed"
    assert suggested == dt.date(2026, 12, 28)


def test_reattempt_date_window_bounds():
    sat = dt.date(2026, 12, 26)
    ok_today, _, _ = validate_reattempt_date(dt.date(2026, 12, 26), reference_date=sat)
    ok_mon, _, _ = validate_reattempt_date(dt.date(2026, 12, 28), reference_date=sat)
    ok_tue, _, _ = validate_reattempt_date(dt.date(2026, 12, 29), reference_date=sat)
    bad_wed, reason_wed, _ = validate_reattempt_date(dt.date(2026, 12, 30), reference_date=sat)
    assert ok_today and ok_mon and ok_tue
    assert bad_wed is False and reason_wed == "beyond_window"


def test_pii_never_enters_llm_payload():
    captured_bodies = []

    def fake_gemini(request: httpx.Request) -> httpx.Response:
        captured_bodies.append(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": '{"intent":"reattempt","language":"en","date":"2026-12-28","slot":"morning"}'}]}}
                ],
                "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 30},
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(fake_gemini))
    raw_msg = "Hi I am Priya Nair, call me at +91 9876543210 or priya.nair@example.com, deliver Monday morning"
    turn, scrubbed_payload = extract_turn_with_gemini(
        raw_customer_text=raw_msg,
        customer_name="Priya Nair",
        current_language="en",
        reason_code="CUSTOMER_UNREACHABLE",
        has_pending_action=False,
        reference_date=dt.date(2026, 12, 26),
        gemini_api_key="fake-test-key",
        http_client=http,
    )

    assert turn.used_llm is True
    assert turn.intent == "reattempt"
    assert len(captured_bodies) == 1
    sent = captured_bodies[0]
    assert "9876543210" not in sent
    assert "priya.nair@example.com" not in sent
    assert "Priya" not in sent
    assert "Nair" not in sent
    assert "[PHONE]" in scrubbed_payload
    assert "[EMAIL]" in scrubbed_payload
    assert "[NAME]" in scrubbed_payload


def test_output_guardrail_blocks_refunds_discounts_all_languages():
    for lang, unsafe in [
        ("en", "Sure, we will give you a 20% discount and instant refund!"),
        ("hinglish", "Aapko 100 rupee cashback aur free gift milega."),
        ("hi", "हम आपको तुरंत रिफंड और छूट देंगे।"),
        ("ta", "உங்களுக்கு தள்ளுபடி மற்றும் பணம் திரும்ப கிடைக்கும்."),
    ]:
        safe, blocked = enforce_output_guardrail(unsafe, lang)
        assert blocked is True
        assert safe != unsafe


def test_stop_opt_out_detection():
    assert is_opt_out("STOP") is True
    assert is_opt_out("  stop! ") is True
    assert is_opt_out("Unsubscribe") is True
    assert is_opt_out("स्टॉप") is True
    assert is_opt_out("நிறுத்து") is True
    assert is_opt_out("Please stop by tomorrow morning") is False
