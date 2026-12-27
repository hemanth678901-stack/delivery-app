"""Multi-language NDR Conversation Agent with Gemini structured extraction + deterministic fallback."""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from backend.config import get_settings
from backend.pii import enforce_output_guardrail, scrub_pii
from backend.rules import extract_pincode, parse_date_from_text, parse_slot, today_ist

logger = logging.getLogger(__name__)

# Language detection regexes
DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
TAMIL_RE = re.compile(r"[\u0B80-\u0BFF]")
HINGLISH_WORDS = {
    "kal", "aaj", "parso", "parson", "subah", "shaam", "sham", "dopahar",
    "bhai", "bhaiya", "ji", "haan", "han", "nahi", "nahin", "kardo", "kar",
    "bhej", "bhejo", "ghar", "paise", "paisa", "mera", "meri", "aana",
    "dedo", "cancel", "wapas", "theek", "thik", "kripya", "bahar",
}

YES_PATTERNS = re.compile(
    r"\b(yes|yeah|yep|yup|ok|okay|sure|confirm|confirmed|go ahead|proceed|done|haan|han|hanji|ji|theek hai|thik hai|kar do|kardo|bilkul|sahi)\b"
    r"|(हाँ|जी|ठीक है|पक्का|कर दो|कन्फर्म|सही है)"
    r"|(ஆம்|ஆமா|ஆமாம்|சரி|உறுதி|செய்யுங்கள்)",
    re.IGNORECASE,
)

NO_PATTERNS = re.compile(
    r"\b(no|nope|nah|nahi|nahin|mat|wrong|change|wait|cancel that)\b"
    r"|(नहीं|मत करो|गलत)"
    r"|(இல்லை|வேண்டாம்|தவறு)",
    re.IGNORECASE,
)

ABUSE_PATTERNS = re.compile(
    r"\b(idiot|stupid|scam|fraud|useless|shut up|fuck|shit|bastard|bakwas|pagal|bewakoof|chor)\b",
    re.IGNORECASE,
)

RTO_PATTERNS = re.compile(
    r"\b(cancel|return|rto|don'?t want|do not want|refuse|refused|didn'?t order|did not order|wapas|bhej do wapas|nahi chahiye|nhi chahiye)\b"
    r"|(रद्द|वापस|नहीं चाहिए|कैंसिल|ऑर्डर नहीं किया)"
    r"|(ரத்து|திருப்பி|வேண்டாம்|ஆர்டர் செய்யவில்லை|கேன்சல்)",
    re.IGNORECASE,
)

PREPAID_PATTERNS = re.compile(
    r"\b(prepaid|upi|online|pay online|gpay|phonepe|paytm|card|link|online pay|payment link)\b"
    r"|(प्रीपेड|ऑनलाइन|यूपीआई|लिंक)"
    r"|(ப்ரீபெய்ட்|ஆன்லைன்|யுபிஐ|இணைப்பு)",
    re.IGNORECASE,
)

ADDRESS_PATTERNS = re.compile(
    r"\b(address|landmark|flat|house|floor|sector|block|street|road|nagar|colony|near|opp|opposite|pincode|pin code|pata|jagah)\b"
    r"|(पता|एड्रेस|नजदीक|पास|पिनकोड|मकान|फ्लैट)"
    r"|(முகவரி|அருகில்|பின்கோடு|வீடு|தெரு)",
    re.IGNORECASE,
)


@dataclass
class AgentTurnResult:
    intent: str  # reattempt | address | prepaid | rto | confirm_yes | confirm_no | abuse | unclear
    language: str
    entities: dict[str, Any] = field(default_factory=dict)
    input_tokens: int = 0
    output_tokens: int = 0
    used_llm: bool = False


def normalize_reason_code(raw: str | None) -> str:
    code = (raw or "CUSTOMER_UNREACHABLE").strip().upper().replace("-", "_").replace(" ", "_")
    mapping = {
        "UNREACHABLE": "CUSTOMER_UNREACHABLE",
        "PHONE_UNREACHABLE": "CUSTOMER_UNREACHABLE",
        "NO_ANSWER": "CUSTOMER_UNREACHABLE",
        "CUSTOMER_UNREACHABLE": "CUSTOMER_UNREACHABLE",
        "CUSTOMER_NOT_REACHABLE": "CUSTOMER_UNREACHABLE",
        "NOT_AT_HOME": "CUSTOMER_UNAVAILABLE",
        "CONSIGNEE_UNAVAILABLE": "CUSTOMER_UNAVAILABLE",
        "DOOR_LOCKED": "CUSTOMER_UNAVAILABLE",
        "CUSTOMER_UNAVAILABLE": "CUSTOMER_UNAVAILABLE",
        "INCOMPLETE_ADDRESS": "WRONG_ADDRESS",
        "ADDRESS_NOT_FOUND": "WRONG_ADDRESS",
        "BAD_ADDRESS": "WRONG_ADDRESS",
        "WRONG_ADDRESS": "WRONG_ADDRESS",
        "ADDRESS_ISSUE": "WRONG_ADDRESS",
        "CASH_NOT_READY": "COD_NOT_READY",
        "PAYMENT_ISSUE": "COD_NOT_READY",
        "NO_CASH": "COD_NOT_READY",
        "COD_NOT_READY": "COD_NOT_READY",
        "REFUSED": "CUSTOMER_REFUSED",
        "ORDER_CANCELLED": "CUSTOMER_REFUSED",
        "NOT_ORDERED": "CUSTOMER_REFUSED",
        "CUSTOMER_REFUSED": "CUSTOMER_REFUSED",
        "FUTURE_DELIVERY": "RESCHEDULE_REQUESTED",
        "FUTURE_DELIVERY_REQUESTED": "RESCHEDULE_REQUESTED",
        "RESCHEDULE_REQUESTED": "RESCHEDULE_REQUESTED",
    }
    return mapping.get(code, code)


def detect_language(text: str, fallback: str = "en") -> str:
    """Detect native Tamil, native Hindi (Devanagari), Hinglish, or English."""
    if not text or not text.strip():
        return normalize_lang(fallback)
    if TAMIL_RE.search(text):
        return "ta"
    if DEVANAGARI_RE.search(text):
        return "hi"
    tokens = set(re.findall(r"[a-zA-Z]+", text.lower()))
    if len(tokens & HINGLISH_WORDS) >= 1:
        return "hinglish"
    return normalize_lang(fallback)


def normalize_lang(lang: str | None) -> str:
    l = (lang or "en").strip().lower()
    if l in ("ta", "tamil"):
        return "ta"
    if l in ("hi", "hindi", "devanagari"):
        return "hi"
    if l in ("hinglish", "hi-en", "hi_en"):
        return "hinglish"
    return "en"


def build_opener(
    reason_code: str,
    language: str,
    awb: str,
    brand: str = "Dellivery Partner",
    allow_prepaid: bool = True,
) -> str:
    """Generate a failure-reason-specific opener in English, Hinglish, Hindi, or Tamil."""
    rc = normalize_reason_code(reason_code)
    lang = normalize_lang(language)

    openers: dict[str, dict[str, str]] = {
        "CUSTOMER_UNREACHABLE": {
            "en": f"Hi! We tried reaching you for your {brand} order ({awb}) but couldn't connect. When would you like us to re-attempt delivery (date + morning/afternoon/evening)? Reply STOP to opt out.",
            "hinglish": f"Namaste! Aapke {brand} order ({awb}) ke delivery ke liye call kiya tha par connect nahi ho paya. Aap kis din aur slot (morning/afternoon/evening) mein delivery chahenge? Opt-out ke liye STOP likhein.",
            "hi": f"नमस्ते! आपके {brand} ऑर्डर ({awb}) की डिलीवरी के लिए संपर्क नहीं हो पाया। कृपया बताएं आप किस तारीख और समय (सुबह/दोपहर/शाम) पर डिलीवरी चाहते हैं? मैसेज बंद करने के लिए STOP लिखें।",
            "ta": f"வணக்கம்! உங்கள் {brand} ஆர்டர் ({awb}) டெலிவரிக்காக உங்களைத் தொடர்பு கொள்ள முடியவில்லை. எந்த தேதி மற்றும் நேரத்தில் (காலை/மதியம்/மாலை) மறுமுயற்சி செய்யலாம்? நிறுத்த STOP என அனுப்பவும்.",
        },
        "CUSTOMER_UNAVAILABLE": {
            "en": f"Hi! Our delivery partner visited for your {brand} order ({awb}), but no one was available. Which date and slot (morning/afternoon/evening) works best for a re-attempt? Reply STOP to opt out.",
            "hinglish": f"Namaste! Aapke {brand} order ({awb}) ke liye delivery partner aaye the par koi available nahi tha. Re-attempt ke liye kaunsi date aur slot (morning/afternoon/evening) sahi rahegi? Opt-out ke liye STOP likhein.",
            "hi": f"नमस्ते! आपके {brand} ऑर्डर ({awb}) के लिए डिलीवरी पार्टनर आए थे लेकिन कोई उपलब्ध नहीं था। दोबारा डिलीवरी के लिए कृपया तारीख और समय (सुबह/दोपहर/शाम) बताएं। बंद करने के लिए STOP लिखें।",
            "ta": f"வணக்கம்! உங்கள் {brand} ஆர்டர் ({awb}) டெலிவரிக்கு வந்தபோது யாரும் இல்லை. மறு டெலிவரிக்கு எந்த தேதி மற்றும் நேரம் (காலை/மதியம்/மாலை) வசதியாக இருக்கும்? நிறுத்த STOP என அனுப்பவும்.",
        },
        "WRONG_ADDRESS": {
            "en": f"Hi! We couldn't locate the address for your {brand} order ({awb}). Please share your updated address with landmark, city, and 6-digit pincode so we can deliver it. Reply STOP to opt out.",
            "hinglish": f"Namaste! Aapke {brand} order ({awb}) ka address mil nahi paya. Kripya apna sahi address, landmark, city aur 6-digit pincode share karein. Opt-out ke liye STOP likhein.",
            "hi": f"नमस्ते! आपके {brand} ऑर्डर ({awb}) का पता नहीं मिल पाया। कृपया सही पता, लैंडमार्क, शहर और 6-अंकीय पिनकोड साझा करें। मैसेज बंद करने के लिए STOP लिखें।",
            "ta": f"வணக்கம்! உங்கள் {brand} ஆர்டர் ({awb}) முகவரியைக் கண்டறிய முடியவில்லை. தயவுசெய்து சரியான முகவரி, அடையாளம், நகரம் மற்றும் 6 இலக்க பின்கோடை பகிரவும். நிறுத்த STOP என அனுப்பவும்.",
        },
        "COD_NOT_READY": {
            "en": (
                f"Hi! Delivery for your {brand} COD order ({awb}) couldn't be completed as cash wasn't ready. Would you like to switch to Prepaid/UPI or reschedule delivery (date + slot)? Reply STOP to opt out."
                if allow_prepaid
                else f"Hi! Delivery for your {brand} COD order ({awb}) couldn't be completed as cash wasn't ready. Which date and slot (morning/afternoon/evening) works for a re-attempt? Reply STOP to opt out."
            ),
            "hinglish": (
                f"Namaste! Aapke {brand} COD order ({awb}) par cash ready na hone se delivery nahi ho payi. Kya aap Prepaid/UPI par switch karna chahenge ya naya date aur slot book karein? Opt-out ke liye STOP likhein."
                if allow_prepaid
                else f"Namaste! Aapke {brand} COD order ({awb}) par cash ready na hone se delivery nahi ho payi. Re-attempt ke liye kaunsi date aur slot sahi rahegi? Opt-out ke liye STOP likhein."
            ),
            "hi": (
                f"नमस्ते! आपके {brand} COD ऑर्डर ({awb}) के लिए नकद तैयार न होने के कारण डिलीवरी नहीं हो सकी। क्या आप प्रीपेड/UPI में बदलना चाहेंगे या नई तारीख और समय (सुबह/दोपहर/शाम) चुनना चाहेंगे? बंद करने के लिए STOP लिखें।"
                if allow_prepaid
                else f"नमस्ते! आपके {brand} COD ऑर्डर ({awb}) की डिलीवरी नकद तैयार न होने से नहीं हो सकी। कृपया दोबारा डिलीवरी के लिए तारीख और समय बताएं। बंद करने के लिए STOP लिखें।"
            ),
            "ta": (
                f"வணக்கம்! உங்கள் {brand} COD ஆர்டர் ({awb}) பணம் தயாராக இல்லாததால் டெலிவரி செய்ய முடியவில்லை. ப்ரீபெய்ட்/UPI-க்கு மாற்ற விரும்புகிறீர்களா அல்லது வேறு தேதி மற்றும் நேரம் (காலை/மதியம்/மாலை) வேண்டுமா? நிறுத்த STOP என அனுப்பவும்."
                if allow_prepaid
                else f"வணக்கம்! உங்கள் {brand} COD ஆர்டர் ({awb}) டெலிவரி செய்ய முடியவில்லை. மறு டெலிவரிக்கு எந்த தேதி மற்றும் நேரம் வசதியாக இருக்கும்? நிறுத்த STOP என அனுப்பவும்."
            ),
        },
        "CUSTOMER_REFUSED": {
            "en": f"Hi! Our partner noted your {brand} order ({awb}) was refused at the door. Would you like us to return it to the seller (RTO), or reschedule delivery instead? Reply STOP to opt out.",
            "hinglish": f"Namaste! Aapke {brand} order ({awb}) ki delivery refuse mark hui hai. Kya aap is order ko cancel/return (RTO) karwana chahte hain ya dobara delivery book karein? Opt-out ke liye STOP likhein.",
            "hi": f"नमस्ते! आपके {brand} ऑर्डर ({awb}) को डिलीवरी पर अस्वीकार किया गया है। क्या आप इसे वापस (RTO) भेजना चाहते हैं या दोबारा डिलीवरी शेड्यूल करना चाहते हैं? बंद करने के लिए STOP लिखें।",
            "ta": f"வணக்கம்! உங்கள் {brand} ஆர்டர் ({awb}) டெலிவரி மறுக்கப்பட்டதாகப் பதிவாகியுள்ளது. ஆர்டரை திருப்பி அனுப்ப (RTO) விரும்புகிறீர்களா அல்லது மறு டெலிவரி செய்யலாமா? நிறுத்த STOP என அனுப்பவும்.",
        },
        "RESCHEDULE_REQUESTED": {
            "en": f"Hi! We received your reschedule request for {brand} order ({awb}). Please share your preferred date and slot (morning/afternoon/evening) within the next 3 days (no Sunday deliveries). Reply STOP to opt out.",
            "hinglish": f"Namaste! Aapke {brand} order ({awb}) ke liye reschedule request mili hai. Agle 3 din (Sunday chhodkar) mein apni pasandida date aur slot (morning/afternoon/evening) batayein. Opt-out ke liye STOP likhein.",
            "hi": f"नमस्ते! आपके {brand} ऑर्डर ({awb}) के लिए रीशेड्यूल अनुरोध मिला है। कृपया अगले 3 दिनों में (रविवार को छोड़कर) तारीख और समय (सुबह/दोपहर/शाम) बताएं। बंद करने के लिए STOP लिखें।",
            "ta": f"வணக்கம்! உங்கள் {brand} ஆர்டர் ({awb}) மறுநேர கோரிக்கை கிடைத்தது. அடுத்த 3 நாட்களில் (ஞாயிறு தவிர) விருப்பமான தேதி மற்றும் நேரத்தை (காலை/மதியம்/மாலை) பகிரவும். நிறுத்த STOP என அனுப்பவும்.",
        },
    }

    text = openers.get(rc, openers["CUSTOMER_UNREACHABLE"])[lang]
    safe_text, _ = enforce_output_guardrail(text, lang)
    return safe_text


def _extract_address_fields(text: str) -> dict[str, str]:
    pincode = extract_pincode(text) or ""
    cleaned = re.sub(r"\b[1-9]\d{5}\b", "", text).strip(" ,.-")
    landmark = ""
    m_lm = re.search(r"(?:near|opp\.?|opposite|landmark[:\s]*|behind|beside)\s+([^,\n]+)", cleaned, re.IGNORECASE)
    if m_lm:
        landmark = m_lm.group(1).strip(" ,.-")

    parts = [p.strip() for p in re.split(r"[,\n]+", cleaned) if p.strip()]
    line1 = parts[0] if parts else cleaned[:120]
    city = ""
    if len(parts) >= 2:
        # Last non-landmark part is usually city
        candidate = parts[-1]
        if candidate.lower() != landmark.lower() and len(candidate) <= 40:
            city = candidate
    return {
        "line1": line1[:160],
        "landmark": landmark[:100] or "Near main road",
        "city": city[:60] or "Bengaluru",
        "pincode": pincode,
    }


def _deterministic_extract(
    scrubbed_text: str,
    language: str,
    has_pending_action: bool,
    reference_date: dt.date | None = None,
) -> AgentTurnResult:
    """Deterministic fallback intent & entity extractor across EN, Hinglish, Hindi, and Tamil."""
    t = scrubbed_text.strip()
    if ABUSE_PATTERNS.search(t):
        return AgentTurnResult(intent="abuse", language=language)

    if has_pending_action:
        if YES_PATTERNS.search(t) and not NO_PATTERNS.search(t):
            return AgentTurnResult(intent="confirm_yes", language=language)
        if NO_PATTERNS.search(t) and not (parse_date_from_text(t, reference_date) or extract_pincode(t)):
            return AgentTurnResult(intent="confirm_no", language=language)

    if RTO_PATTERNS.search(t):
        return AgentTurnResult(intent="rto", language=language, entities={"reason": "customer_requested_cancel"})

    if PREPAID_PATTERNS.search(t):
        return AgentTurnResult(intent="prepaid", language=language, entities={"mode": "prepaid"})

    pincode = extract_pincode(t)
    if pincode or (ADDRESS_PATTERNS.search(t) and len(t) > 12):
        addr = _extract_address_fields(t)
        return AgentTurnResult(intent="address", language=language, entities=addr)

    parsed_date = parse_date_from_text(t, reference_date=reference_date)
    parsed_slot = parse_slot(t)
    if parsed_date or parsed_slot:
        return AgentTurnResult(
            intent="reattempt",
            language=language,
            entities={
                "date": parsed_date.isoformat() if parsed_date else None,
                "slot": parsed_slot,
            },
        )

    return AgentTurnResult(intent="unclear", language=language)


def extract_turn_with_gemini(
    raw_customer_text: str,
    customer_name: str,
    current_language: str,
    reason_code: str,
    has_pending_action: bool,
    reference_date: dt.date | None = None,
    gemini_api_key: str | None = None,
    gemini_model: str | None = None,
    http_client: httpx.Client | None = None,
    recent_history: list[dict[str, str]] | None = None,
) -> tuple[AgentTurnResult, str]:
    """
    Scrub PII FIRST, then call Gemini REST API for structured JSON extraction.
    Falls back cleanly to deterministic extraction if GEMINI_API_KEY is missing or API errors.
    Returns (AgentTurnResult, scrubbed_prompt_payload_for_audit).
    """
    settings = get_settings()
    api_key = gemini_api_key if gemini_api_key is not None else settings.gemini_api_key
    model = gemini_model or settings.gemini_model
    detected_lang = detect_language(raw_customer_text, fallback=current_language)

    # M6: Mandatory PII scrubbing BEFORE constructing any LLM prompt
    scrubbed_text = scrub_pii(raw_customer_text, customer_names=[customer_name])
    ref_date = reference_date or today_ist()

    system_prompt = (
        "You are an intent and entity extractor for an Indian logistics NDR WhatsApp assistant. "
        f"Today's date in IST is {ref_date.isoformat()} ({ref_date.strftime('%A')}). "
        f"NDR reason: {reason_code}. Pending confirmation: {has_pending_action}. "
        "Return ONLY valid JSON with keys: "
        '{"intent": "reattempt|address|prepaid|rto|confirm_yes|confirm_no|abuse|unclear", '
        '"language": "en|hinglish|hi|ta", '
        '"date": "YYYY-MM-DD or null", '
        '"slot": "morning|afternoon|evening or null", '
        '"line1": "string or null", "landmark": "string or null", "city": "string or null", "pincode": "6-digit string or null", '
        '"reason": "string or null"}. '
        "ONLY return confirm_yes or confirm_no when Pending confirmation is True; when Pending confirmation is False, always classify the concrete action (reattempt/address/prepaid/rto/abuse/unclear). "
        "If Pending confirmation is True and the latest message is a short affirmative (yes/ok/haan/हाँ/जी/ஆம்/சரி), ALWAYS return intent=confirm_yes. "
        "If customer says tomorrow on Saturday, still extract Sunday's date so the business-rule validator can reject it and propose Monday."
    )
    history_lines = []
    for item in (recent_history or [])[-6:]:
        role = item.get("sender", "user")
        clean_hist = scrub_pii(item.get("text", ""), customer_names=[customer_name])
        history_lines.append(f"{role}: {clean_hist}")
    history_block = ("Recent conversation (PII scrubbed):\n" + "\n".join(history_lines) + "\n\n") if history_lines else ""
    user_payload = f"{history_block}Latest customer message (PII scrubbed): {scrubbed_text}"

    if has_pending_action and len(scrubbed_text.strip()) <= 24:
        if YES_PATTERNS.search(scrubbed_text) and not NO_PATTERNS.search(scrubbed_text):
            return AgentTurnResult(intent="confirm_yes", language=detected_lang), user_payload
        if NO_PATTERNS.search(scrubbed_text) and not YES_PATTERNS.search(scrubbed_text):
            return AgentTurnResult(intent="confirm_no", language=detected_lang), user_payload

    if not api_key or api_key == "your_gemini_api_key_here":
        res = _deterministic_extract(scrubbed_text, detected_lang, has_pending_action, reference_date=ref_date)
        return res, user_payload

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_payload}]}],
        "generationConfig": {
            "temperature": 0.0,
            "responseMimeType": "application/json",
        },
    }

    owns_client = http_client is None
    client = http_client or httpx.Client(timeout=15.0)
    try:
        resp = client.post(url, headers={"x-goog-api-key": api_key}, json=body)
        resp.raise_for_status()
        data = resp.json()
        usage = data.get("usageMetadata") or {}
        in_tok = int(usage.get("promptTokenCount", 0))
        out_tok = int(usage.get("candidatesTokenCount", 0))
        text_out = data["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(text_out)
        intent = str(parsed.get("intent") or "unclear").strip().lower()
        if not has_pending_action and intent in ("confirm_yes", "confirm_no"):
            det = _deterministic_extract(scrubbed_text, detected_lang, False, reference_date=ref_date)
            intent = det.intent
        lang = normalize_lang(parsed.get("language") or detected_lang)
        # Preserve native script detection if Gemini misclassifies Devanagari/Tamil
        if detected_lang in ("hi", "ta"):
            lang = detected_lang
        entities = {
            k: v
            for k, v in parsed.items()
            if k not in ("intent", "language") and v not in (None, "", "null")
        }
        return (
            AgentTurnResult(
                intent=intent,
                language=lang,
                entities=entities,
                input_tokens=in_tok,
                output_tokens=out_tok,
                used_llm=True,
            ),
            user_payload,
        )
    except Exception as exc:
        logger.warning("Gemini extraction failed (%s); using deterministic fallback", type(exc).__name__)
        res = _deterministic_extract(scrubbed_text, detected_lang, has_pending_action, reference_date=ref_date)
        return res, user_payload
    finally:
        if owns_client:
            client.close()


# ---------- Localized Response Templates ----------

def render_reply(template_key: str, language: str, **kwargs: Any) -> str:
    lang = normalize_lang(language)
    templates: dict[str, dict[str, str]] = {
        "sunday_reject": {
            "en": "We don't deliver on Sundays ({bad_date}). Would Monday ({suggested_date}) {slot_hint} work instead?",
            "hinglish": "Sunday ({bad_date}) ko delivery nahi hoti hai. Kya Monday ({suggested_date}) {slot_hint} sahi rahega?",
            "hi": "रविवार ({bad_date}) को डिलीवरी नहीं होती है। क्या सोमवार ({suggested_date}) {slot_hint} ठीक रहेगा?",
            "ta": "ஞாயிற்றுக்கிழமை ({bad_date}) டெலிவரி இல்லை. திங்கட்கிழமை ({suggested_date}) {slot_hint} சரியாக இருக்குமா?",
        },
        "date_out_of_window": {
            "en": "Re-attempts can only be booked from today up to 3 days ahead (excluding Sunday). Would {suggested_date} work?",
            "hinglish": "Re-attempt sirf aaj se agle 3 din (Sunday chhodkar) ke andar book ho sakta hai. Kya {suggested_date} sahi rahega?",
            "hi": "दोबारा डिलीवरी केवल आज से अगले 3 दिनों के भीतर (रविवार छोड़कर) बुक हो सकती है। क्या {suggested_date} ठीक रहेगा?",
            "ta": "மறு டெலிவரி இன்று முதல் அடுத்த 3 நாட்களுக்குள் (ஞாயிறு தவிர) மட்டுமே பதிவு செய்ய முடியும். {suggested_date} சரியாக இருக்குமா?",
        },
        "ask_slot": {
            "en": "Got it for {date}. Which time slot works best: morning, afternoon, or evening?",
            "hinglish": "{date} ke liye note kar liya. Kaunsa slot sahi rahega: morning, afternoon ya evening?",
            "hi": "{date} के लिए नोट कर लिया है। कृपया समय चुनें: सुबह (morning), दोपहर (afternoon), या शाम (evening)?",
            "ta": "{date} குறித்துக்கொண்டோம். எந்த நேரம் வசதியாக இருக்கும்: காலை, மதியம், அல்லது மாலை?",
        },
        "ask_date": {
            "en": "Got the {slot} slot. Which date works best (between today and the next 3 days, excluding Sunday)?",
            "hinglish": "{slot} slot note kar liya. Kaunsi date sahi rahegi (aaj se agle 3 din, Sunday chhodkar)?",
            "hi": "{slot} स्लॉट नोट कर लिया। कौन सी तारीख ठीक रहेगी (आज से अगले 3 दिन, रविवार छोड़कर)?",
            "ta": "{slot} நேரம் குறித்துக்கொண்டோம். எந்த தேதி வசதியாக இருக்கும் (அடுத்த 3 நாட்களில், ஞாயிறு தவிர)?",
        },
        "confirm_reattempt": {
            "en": "Please confirm: reschedule delivery for {date} ({slot})? Reply YES to confirm or NO to change.",
            "hinglish": "Confirm karein: kya main {date} ({slot}) ke liye delivery reschedule kar doon? YES ya NO likhein.",
            "hi": "कृपया पुष्टि करें: क्या हम {date} ({slot}) के लिए डिलीवरी रीशेड्यूल करें? पुष्टि के लिए हाँ (YES) लिखें।",
            "ta": "தயவுசெய்து உறுதிப்படுத்தவும்: {date} ({slot}) அன்று டெலிவரி மறுமுயற்சி செய்யலாமா? உறுதி செய்ய ஆம் (YES) என அனுப்பவும்.",
        },
        "done_reattempt": {
            "en": "Confirmed! Your delivery is rescheduled for {date} ({slot}).",
            "hinglish": "Done! Aapki delivery {date} ({slot}) ke liye reschedule ho gayi hai.",
            "hi": "पुष्टि हो गई! आपकी डिलीवरी {date} ({slot}) के लिए रीशेड्यूल कर दी गई है।",
            "ta": "உறுதி செய்யப்பட்டது! உங்கள் டெலிவரி {date} ({slot}) அன்று மறுநேரம் செய்யப்பட்டுள்ளது.",
        },
        "pincode_missing": {
            "en": "Please include your 6-digit pincode along with your updated address so we can verify serviceability.",
            "hinglish": "Kripya naye address ke saath apna 6-digit pincode bhi bhejein taaki hum serviceability check kar sakein.",
            "hi": "कृपया नए पते के साथ अपना 6-अंकीय पिनकोड भी भेजें ताकि हम सेवा उपलब्धता जांच सकें।",
            "ta": "சேவை கிடைக்குமா என சரிபார்க்க, புதிய முகவரியுடன் உங்கள் 6 இலக்க பின்கோடையும் அனுப்பவும்.",
        },
        "pincode_unserviceable": {
            "en": "Sorry, pincode {pincode} is currently not serviceable. Please share an alternate serviceable address and pincode, or let us know if you'd like to return the order.",
            "hinglish": "Maaf kijiye, pincode {pincode} par abhi delivery serviceable nahi hai. Kripya koi aur serviceable address aur pincode bhejein, ya order return (RTO) ke liye batayein.",
            "hi": "क्षमा करें, पिनकोड {pincode} पर अभी डिलीवरी उपलब्ध नहीं है। कृपया कोई अन्य पिनकोड और पता साझा करें, या ऑर्डर वापस करने के लिए बताएं।",
            "ta": "மன்னிக்கவும், பின்கோடு {pincode} தற்போது சேவைக்கு உட்பட்டதல்ல. தயவுசெய்து வேறு பின்கோடு மற்றும் முகவரியை பகிரவும், அல்லது ஆர்டரை திருப்பி அனுப்ப தெரிவிக்கவும்.",
        },
        "confirm_address": {
            "en": "Pincode {pincode} is serviceable! Confirm updating address to: {line1}, {landmark}, {city} - {pincode}? Reply YES to confirm.",
            "hinglish": "Pincode {pincode} serviceable hai! Confirm karein naya address: {line1}, {landmark}, {city} - {pincode}? YES likhein.",
            "hi": "पिनकोड {pincode} पर सेवा उपलब्ध है! कृपया नया पता पुष्टि करें: {line1}, {landmark}, {city} - {pincode}? हाँ (YES) लिखें।",
            "ta": "பின்கோடு {pincode} சேவைக்கு உட்பட்டது! புதிய முகவரியை உறுதிப்படுத்தவும்: {line1}, {landmark}, {city} - {pincode}? ஆம் (YES) என அனுப்பவும்.",
        },
        "done_address": {
            "en": "Your delivery address has been updated to {line1}, {city} - {pincode}.",
            "hinglish": "Aapka naya delivery address ({line1}, {city} - {pincode}) update ho gaya hai.",
            "hi": "आपका नया डिलीवरी पता ({line1}, {city} - {pincode}) अपडेट कर दिया गया है।",
            "ta": "உங்கள் புதிய டெலிவரி முகவரி ({line1}, {city} - {pincode}) புதுப்பிக்கப்பட்டது.",
        },
        "prepaid_not_allowed": {
            "en": "Prepaid switching isn't enabled for this brand. Would you like to reschedule your COD delivery instead (date + slot)?",
            "hinglish": "Is brand ke liye prepaid switch available nahi hai. Kya aap COD delivery ke liye naya date aur slot book karna chahenge?",
            "hi": "इस ब्रांड के लिए प्रीपेड स्विच उपलब्ध नहीं है। क्या आप COD डिलीवरी के लिए नई तारीख और समय चुनना चाहेंगे?",
            "ta": "இந்த பிராண்டிற்கு ப்ரீபெய்ட் மாற்றம் இல்லை. COD டெலிவரிக்கு வேறு தேதி மற்றும் நேரம் பதிவு செய்யலாமா?",
        },
        "confirm_prepaid": {
            "en": "Please confirm: switch your order from COD to Prepaid? Reply YES to confirm.",
            "hinglish": "Confirm karein: kya main aapka order COD se Prepaid par switch kar doon? YES likhein.",
            "hi": "कृपया पुष्टि करें: क्या आपका ऑर्डर COD से प्रीपेड में बदल दें? पुष्टि के लिए हाँ (YES) लिखें।",
            "ta": "தயவுசெய்து உறுதிப்படுத்தவும்: உங்கள் ஆர்டரை COD-லிருந்து ப்ரீபெய்டுக்கு மாற்றலாமா? ஆம் (YES) என அனுப்பவும்.",
        },
        "done_prepaid": {
            "en": "Done! Your payment mode has been switched to Prepaid.",
            "hinglish": "Done! Aapka payment mode Prepaid par switch ho gaya hai.",
            "hi": "पुष्टि हो गई! आपका भुगतान मोड प्रीपेड में बदल दिया गया है।",
            "ta": "உறுதி செய்யப்பட்டது! உங்கள் கட்டண முறை ப்ரீபெய்டாக மாற்றப்பட்டது.",
        },
        "confirm_rto": {
            "en": "Please confirm: cancel and return this shipment to the seller (RTO)? Reply YES to confirm.",
            "hinglish": "Confirm karein: kya aap is shipment ko cancel aur return (RTO) karwana chahte hain? YES likhein.",
            "hi": "कृपया पुष्टि करें: क्या आप इस शिपमेंट को रद्द करके वापस (RTO) भेजना चाहते हैं? हाँ (YES) लिखें।",
            "ta": "தயவுசெய்து உறுதிப்படுத்தவும்: இந்த ஆர்டரை ரத்து செய்து திருப்பி அனுப்ப (RTO) வேண்டுமா? ஆம் (YES) என அனுப்பவும்.",
        },
        "done_rto": {
            "en": "Understood. We've initiated return to seller (RTO) for your shipment. Thank you for letting us know.",
            "hinglish": "Theek hai, aapke shipment ka return (RTO) initiate kar diya gaya hai. Dhanyavaad.",
            "hi": "ठीक है, आपके शिपमेंट की वापसी (RTO) शुरू कर दी गई है। जानकारी देने के लिए धन्यवाद।",
            "ta": "புரிந்தது. உங்கள் ஆர்டரை திருப்பி அனுப்பும் (RTO) செயல்முறை தொடங்கப்பட்டுள்ளது. நன்றி.",
        },
        "opted_out": {
            "en": "You've been opted out of WhatsApp delivery updates for this shipment. We won't send further automated messages.",
            "hinglish": "Aapko is shipment ke WhatsApp updates se opt-out kar diya gaya hai. Ab koi automated message nahi aayega.",
            "hi": "आपको इस शिपमेंट के व्हाट्सएप अपडेट से हटा दिया गया है। अब कोई स्वचालित संदेश नहीं भेजा जाएगा।",
            "ta": "இந்த ஆர்டருக்கான வாட்ஸ்அப் அறிவிப்புகளிலிருந்து நீங்கள் விலக்கப்பட்டுள்ளீர்கள். இனி தானியங்கி செய்திகள் வராது.",
        },
        "polite_close": {
            "en": "I understand and apologize for the inconvenience. I'm closing this chat now—please reach out to the seller if you need further help.",
            "hinglish": "Aapki pareshani ke liye maafi chahte hain. Main yeh chat close kar raha hoon—aage madad ke liye seller support se sampark karein.",
            "hi": "असुविधा के लिए क्षमा चाहते हैं। मैं यह चैट बंद कर रहा हूँ—अधिक सहायता के लिए कृपया विक्रेता से संपर्क करें।",
            "ta": "சிரமத்திற்கு வருந்துகிறோம். இந்த உரையாடலை இப்போது மூடுகிறோம்—மேலும் உதவிக்கு விற்பனையாளரைத் தொடர்பு கொள்ளவும்.",
        },
        "reminder": {
            "en": "Just a quick reminder about your {brand} order ({awb}): please share a preferred delivery date & slot, updated address, or let us know if you'd like to cancel. Reply STOP to opt out.",
            "hinglish": "Aapke {brand} order ({awb}) ke liye ek chhota reminder: kripya naya delivery date & slot, sahi address, ya cancel karne ke liye batayein. Opt-out ke liye STOP likhein.",
            "hi": "आपके {brand} ऑर्डर ({awb}) के लिए एक अनुस्मारक: कृपया नई तारीख और समय, सही पता, या रद्द करने की जानकारी दें। बंद करने के लिए STOP लिखें।",
            "ta": "உங்கள் {brand} ஆர்டர் ({awb}) குறித்த நினைவூட்டல்: விருப்பமான தேதி & நேரம், புதிய முகவரி அல்லது ரத்து செய்ய தெரிவிக்கவும். நிறுத்த STOP என அனுப்பவும்.",
        },
        "clarify": {
            "en": "Could you please share your preferred delivery date & slot (morning/afternoon/evening), updated address with 6-digit pincode, or reply if you'd like Prepaid or cancellation?",
            "hinglish": "Kripya apni pasandida delivery date aur slot (morning/afternoon/evening), 6-digit pincode ke saath naya address, ya Prepaid/cancel ke liye batayein.",
            "hi": "कृपया अपनी पसंदीदा डिलीवरी तारीख और समय (सुबह/दोपहर/शाम), 6-अंकीय पिनकोड के साथ नया पता, या प्रीपेड/रद्द करने के लिए बताएं।",
            "ta": "தயவுசெய்து விருப்பமான தேதி & நேரம் (காலை/மதியம்/மாலை), 6 இலக்க பின்கோடுடன் புதிய முகவரி, அல்லது ப்ரீபெய்ட்/ரத்து விருப்பத்தைப் பகிரவும்.",
        },
        "confirm_cancelled": {
            "en": "No problem! What would you like to change—date/slot, address, payment mode, or cancel?",
            "hinglish": "Koi baat nahi! Aap kya badalna chahenge—date/slot, address, payment mode, ya cancel?",
            "hi": "कोई बात नहीं! आप क्या बदलना चाहेंगे—तारीख/समय, पता, भुगतान मोड, या ऑर्डर रद्द करना?",
            "ta": "பரவாயில்லை! எதை மாற்ற விரும்புகிறீர்கள்—தேதி/நேரம், முகவரி, கட்டண முறை, அல்லது ரத்து?",
        },
    }
    raw = templates[template_key][lang].format(**kwargs)
    safe, _ = enforce_output_guardrail(raw, lang)
    return safe
