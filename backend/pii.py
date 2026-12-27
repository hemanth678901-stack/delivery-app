"""Deterministic PII scrubbing and output safety guardrails (M6)."""
from __future__ import annotations

import re
from typing import Iterable

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
# Matches +91 98765 43210, 91-9876543210, 09876543210, 9876543210, and general 10-13 digit phone strings
PHONE_RE = re.compile(
    r"(?:(?:\+?\d{1,3}[\s.-]?)?(?:\(?0?\d{2,5}\)?[\s.-]?)?\d{5}[\s.-]?\d{5}\b)|(?:\b[6-9]\d{9}\b)"
)

# Hard output guardrail: never promise refunds, discounts, cashback, coupons, or freebies
FORBIDDEN_PROMISE_PATTERNS = [
    re.compile(r"\b(refund|cashback|discount|coupon|voucher|freebie|free\s+gift|waive\s+(?:the\s+)?fee|compensat\w*|money\s*back)\b", re.IGNORECASE),
    re.compile(r"(रिफंड|छूट|डिस्काउंट|कैशबैक|मुफ्त|फ्री\s*गिफ्ट|पैसे\s*वापस)", re.IGNORECASE),
    re.compile(r"(பணம்\s*திரும்ப|தள்ளுபடி|இலவச|கேஷ்பேக்|கூப்பன்)", re.IGNORECASE),
]

GUARDRAIL_FALLBACKS = {
    "en": "I can help reschedule delivery, update your address, switch payment to prepaid, or cancel the shipment. For refunds or billing requests, please contact the seller's support team directly.",
    "hinglish": "Main delivery reschedule, address update, prepaid switch, ya cancel karne mein madad kar sakta hoon. Refund ya discount ke liye kripya seller support se sampark karein.",
    "hi": "मैं डिलीवरी रीशेड्यूल करने, पता अपडेट करने, प्रीपेड में बदलने या ऑर्डर रद्द करने में मदद कर सकता हूँ। रिफंड या छूट के लिए कृपया विक्रेता की सहायता टीम से संपर्क करें।",
    "ta": "டெலிவரி நேரத்தை மாற்ற, முகவரியை புதுப்பிக்க, ப்ரீபெய்டுக்கு மாற்ற அல்லது ஆர்டரை ரத்து செய்ய என்னால் உதவ முடியும். பணம் திரும்பப் பெறுதல் அல்லது தள்ளுபடிக்கு விற்பனையாளரின் ஆதரவு குழுவைத் தொடர்பு கொள்ளவும்.",
}


def scrub_pii(text: str, customer_names: Iterable[str] = ()) -> str:
    """Deterministically mask emails, phone numbers, and known customer names."""
    if not text:
        return text
    masked = EMAIL_RE.sub("[EMAIL]", text)
    masked = PHONE_RE.sub("[PHONE]", masked)

    for raw_name in customer_names:
        name = (raw_name or "").strip()
        if not name or name.lower() in ("customer", "user", "sir", "madam"):
            continue
        # Mask full name first, then individual tokens >= 3 chars
        parts = [name] + [p for p in re.split(r"\s+", name) if len(p) >= 3]
        for part in sorted(set(parts), key=len, reverse=True):
            pattern = re.compile(r"\b" + re.escape(part) + r"\b", re.IGNORECASE)
            masked = pattern.sub("[NAME]", masked)
    return masked


def enforce_output_guardrail(reply_text: str, language: str = "en") -> tuple[str, bool]:
    """
    Block/rewrite any outbound reply that promises refunds, discounts, cashback, or freebies.
    Returns (safe_text, was_blocked).
    """
    if not reply_text:
        return reply_text, False
    for pat in FORBIDDEN_PROMISE_PATTERNS:
        if pat.search(reply_text):
            lang = language if language in GUARDRAIL_FALLBACKS else "en"
            return GUARDRAIL_FALLBACKS[lang], True
    return reply_text, False
