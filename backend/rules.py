"""Business rules: IST date validation (no Sunday), slot parsing, and STOP detection."""
from __future__ import annotations

import datetime as dt
import re
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

STOP_PATTERNS = [
    re.compile(r"^\s*stop\s*[!.?]*\s*$", re.IGNORECASE),
    re.compile(r"^\s*(?:unsubscribe|opt\s*-?\s*out|don'?t\s+message(?:\s+me)?|stop\s+messaging(?:\s+me)?)\s*[!.?]*\s*$", re.IGNORECASE),
    re.compile(r"^\s*(?:मैसेज\s*बंद\s*करो|बंद\s*करो|स्टॉप)\s*[।!.?]*\s*$"),
    re.compile(r"^\s*(?:நிறுத்து|நிறுத்துங்கள்|ஸ்டாப்)\s*[!.?]*\s*$"),
]

WEEKDAY_MAP = {
    "monday": 0, "mon": 0, "somvar": 0, "सोमवार": 0, "திங்கள்": 0,
    "tuesday": 1, "tue": 1, "tues": 1, "mangalvar": 1, "मंगलवार": 1, "செவ்வாய்": 1,
    "wednesday": 2, "wed": 2, "budhvar": 2, "बुधवार": 2, "புதன்": 2,
    "thursday": 3, "thu": 3, "thurs": 3, "guruvar": 3, "गुरुवार": 3, "வியாழன்": 3,
    "friday": 4, "fri": 4, "shukravar": 4, "शुक्रवार": 4, "வெள்ளி": 4,
    "saturday": 5, "sat": 5, "shanivar": 5, "शनिवार": 5, "சனி": 5,
    "sunday": 6, "sun": 6, "ravivar": 6, "रविवार": 6, "ஞாயிறு": 6,
}


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def today_ist(reference_dt: dt.datetime | None = None) -> dt.date:
    ref = reference_dt or now_ist()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=IST)
    else:
        ref = ref.astimezone(IST)
    return ref.date()


def valid_reattempt_dates(reference_date: dt.date | None = None) -> list[dt.date]:
    """Return valid non-Sunday dates from today to today + 3 days in IST."""
    base = reference_date or today_ist()
    dates = []
    for offset in range(0, 4):
        d = base + dt.timedelta(days=offset)
        if d.weekday() != 6:  # 6 == Sunday
            dates.append(d)
    return dates


def next_valid_date_after(target: dt.date, reference_date: dt.date | None = None) -> dt.date | None:
    """If target is Sunday, return Monday if within today..today+3; else nearest valid date."""
    allowed = valid_reattempt_dates(reference_date)
    for d in allowed:
        if d >= target:
            return d
    return allowed[-1] if allowed else None


def validate_reattempt_date(
    target: dt.date, reference_date: dt.date | None = None
) -> tuple[bool, str, dt.date | None]:
    """
    Validate requested reattempt date against IST business rules:
    - Strictly today .. today + 3 days
    - NEVER Sunday (propose Monday instead)
    Returns (is_valid, reason_code, suggested_date).
    """
    base = reference_date or today_ist()
    max_date = base + dt.timedelta(days=3)

    if target.weekday() == 6:
        monday = target + dt.timedelta(days=1)
        suggested = monday if monday <= max_date else next_valid_date_after(base, base)
        return False, "sunday_not_allowed", suggested

    if target < base:
        return False, "past_date", next_valid_date_after(base, base)

    if target > max_date:
        return False, "beyond_window", max_date if max_date.weekday() != 6 else max_date - dt.timedelta(days=1)

    return True, "ok", target


def is_opt_out(text: str) -> bool:
    """Return True if customer message is a standalone STOP / opt-out command."""
    if not text:
        return False
    return any(p.match(text) for p in STOP_PATTERNS)


def parse_slot(text: str) -> str | None:
    """Extract normalized delivery slot (morning|afternoon|evening) across EN/Hinglish/HI/TA."""
    t = text.lower()
    if any(k in t for k in ("morning", "subah", "am", "सुबह", "காலை", "10", "11", "9")):
        if not any(k in t for k in ("pm", "evening", "shaam", "शाम", "மாலை")):
            return "morning"
    if any(k in t for k in ("afternoon", "dopahar", "दोपहर", "மதியம்", "12", "1 pm", "2 pm", "3 pm", "1pm", "2pm", "3pm")):
        return "afternoon"
    if any(k in t for k in ("evening", "shaam", "sham", "शाम", "மாலை", "4 pm", "5 pm", "6 pm", "7 pm", "4pm", "5pm", "6pm", "7pm")):
        return "evening"
    return None


def parse_date_from_text(text: str, reference_date: dt.date | None = None) -> dt.date | None:
    """Parse explicit YYYY-MM-DD, relative terms (today/tomorrow/day after), or weekday names."""
    base = reference_date or today_ist()
    t = text.strip()
    tl = t.lower()

    # 1. Explicit ISO date YYYY-MM-DD
    m = re.search(r"\b(20\d{2})-(\d{2})-(\d{2})\b", t)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass

    # 2. Day after tomorrow (check before tomorrow!)
    if any(k in tl for k in ("day after tomorrow", "parso", "parson")) or "परसों" in t or "நாளை மறுநாள்" in t:
        return base + dt.timedelta(days=2)

    # 3. Tomorrow
    if re.search(r"\b(tomorrow|tmrw|tmr|kal)\b", tl) or "कल" in t or "நாளை" in t:
        return base + dt.timedelta(days=1)

    # 4. Today
    if re.search(r"\b(today|aaj)\b", tl) or "आज" in t or "இன்று" in t:
        return base

    # 5. Named weekday (within next 7 days)
    for word, wd in WEEKDAY_MAP.items():
        if word.isascii():
            found = bool(re.search(rf"\b{re.escape(word)}\b", tl))
        else:
            found = word in t
        if found:
            delta = (wd - base.weekday()) % 7
            return base + dt.timedelta(days=delta)

    return None


def extract_pincode(text: str) -> str | None:
    """Extract a 6-digit Indian pincode (starts with 1-9)."""
    m = re.search(r"\b([1-9]\d{5})\b", text or "")
    return m.group(1) if m else None
