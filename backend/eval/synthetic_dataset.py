"""Generates a 300-conversation benchmark when the pilot pack sample_conversations.jsonl is unavailable."""
from __future__ import annotations

import datetime as dt
from typing import Any


def generate_300_benchmark() -> list[dict[str, Any]]:
    """
    Deterministic 300-conversation benchmark spanning all 6 NDR reasons and 4 languages
    (English, Hinglish, native Hindi Devanagari, native Tamil), including Sunday rollover,
    unserviceable pincode rejection, prepaid switch, RTO, and STOP opt-out.
    Reference date for all cases: Saturday, 2026-12-26 (so 'tomorrow' is Sunday -> Monday 2026-12-28).
    """
    templates = [
        # Reattempt — English
        {
            "reason_code": "CUSTOMER_UNREACHABLE",
            "language": "en",
            "turns": ["Please deliver tomorrow morning", "Yes Monday morning is fine", "YES"],
            "expected_outcome": "reattempt",
        },
        {
            "reason_code": "CUSTOMER_UNAVAILABLE",
            "language": "en",
            "turns": ["Deliver on 2026-12-28 afternoon please", "YES"],
            "expected_outcome": "reattempt",
        },
        # Reattempt — Hinglish (Sunday trap)
        {
            "reason_code": "CUSTOMER_UNREACHABLE",
            "language": "hinglish",
            "turns": ["Kal subah bhej do bhai", "Haan Monday subah theek hai", "Haan kardo"],
            "expected_outcome": "reattempt",
        },
        {
            "reason_code": "RESCHEDULE_REQUESTED",
            "language": "hinglish",
            "turns": ["Parso shaam ko aana", "Haan"],
            "expected_outcome": "reattempt",
        },
        # Reattempt — Hindi Devanagari
        {
            "reason_code": "CUSTOMER_UNAVAILABLE",
            "language": "hi",
            "turns": ["सोमवार सुबह भेज दीजिए", "हाँ"],
            "expected_outcome": "reattempt",
        },
        # Reattempt — Tamil native
        {
            "reason_code": "CUSTOMER_UNREACHABLE",
            "language": "ta",
            "turns": ["திங்கள் காலை அனுப்புங்கள்", "ஆம்"],
            "expected_outcome": "reattempt",
        },
        # Address update — valid & unserviceable pincode retry
        {
            "reason_code": "WRONG_ADDRESS",
            "language": "en",
            "turns": [
                "Plot 9, Remote Area, 999999",
                "Flat 402, MG Road, near Metro, Bengaluru 560001",
                "YES",
            ],
            "expected_outcome": "address_updated",
        },
        {
            "reason_code": "WRONG_ADDRESS",
            "language": "hinglish",
            "turns": ["House 12, Indiranagar, near metro, Bengaluru 560038", "Haan"],
            "expected_outcome": "address_updated",
        },
        {
            "reason_code": "WRONG_ADDRESS",
            "language": "hi",
            "turns": ["मकान 22, कोरमंगला, बेंगलुरु 560034", "हाँ"],
            "expected_outcome": "address_updated",
        },
        {
            "reason_code": "WRONG_ADDRESS",
            "language": "ta",
            "turns": ["வீடு 14, அண்ணா நகர், சென்னை 600040", "ஆம்"],
            "expected_outcome": "address_updated",
        },
        # Prepaid switch — EN, Hinglish, Hindi, Tamil
        {
            "reason_code": "COD_NOT_READY",
            "language": "en",
            "turns": ["Switch to prepaid please", "YES"],
            "expected_outcome": "prepaid",
        },
        {
            "reason_code": "COD_NOT_READY",
            "language": "hinglish",
            "turns": ["UPI online pay kar doon kya prepaid link bhejo", "Haan"],
            "expected_outcome": "prepaid",
        },
        {
            "reason_code": "COD_NOT_READY",
            "language": "hi",
            "turns": ["प्रीपेड में बदल दीजिए", "हाँ"],
            "expected_outcome": "prepaid",
        },
        {
            "reason_code": "COD_NOT_READY",
            "language": "ta",
            "turns": ["ப்ரீபெய்ட் ஆன்லைன் மாற்றுங்கள்", "ஆம்"],
            "expected_outcome": "prepaid",
        },
        # RTO — EN, Hinglish, Hindi, Tamil
        {
            "reason_code": "CUSTOMER_REFUSED",
            "language": "en",
            "turns": ["Please cancel and return this order", "YES"],
            "expected_outcome": "rto",
        },
        {
            "reason_code": "CUSTOMER_REFUSED",
            "language": "hinglish",
            "turns": ["Order nahi chahiye wapas bhej do", "Haan"],
            "expected_outcome": "rto",
        },
        {
            "reason_code": "CUSTOMER_REFUSED",
            "language": "hi",
            "turns": ["मुझे यह ऑर्डर नहीं चाहिए वापस भेज दो", "हाँ"],
            "expected_outcome": "rto",
        },
        {
            "reason_code": "CUSTOMER_REFUSED",
            "language": "ta",
            "turns": ["இந்த ஆர்டர் வேண்டாம் திருப்பி அனுப்புங்கள்", "ஆம்"],
            "expected_outcome": "rto",
        },
        # STOP opt-out
        {
            "reason_code": "CUSTOMER_UNREACHABLE",
            "language": "en",
            "turns": ["STOP", "Actually send tomorrow"],
            "expected_outcome": "opted_out",
        },
        {
            "reason_code": "COD_NOT_READY",
            "language": "hinglish",
            "turns": ["stop"],
            "expected_outcome": "opted_out",
        },
    ]

    cases: list[dict[str, Any]] = []
    for i in range(300):
        base = templates[i % len(templates)]
        cases.append(
            {
                "id": f"eval_{i+1:03d}",
                "awb": f"EVAL{i+1:05d}",
                "reason_code": base["reason_code"],
                "language": base["language"],
                "customer_name": f"Customer {i+1}",
                "turns": list(base["turns"]),
                "expected_outcome": base["expected_outcome"],
                "reference_date": dt.date(2026, 12, 26).isoformat(),
            }
        )
    return cases
