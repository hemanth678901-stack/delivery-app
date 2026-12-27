"""Application configuration loaded from environment variables."""
from __future__ import annotations

import os
import urllib.parse
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    database_url: str
    gemini_api_key: str
    gemini_model: str
    tms_base_url: str
    tms_default_api_key: str
    eval_mode: bool
    port: int
    log_level: str


def _normalize_db_url(url: str) -> str:
    """
    Normalize Postgres URLs to use psycopg v3 and safely URL-encode passwords
    that contain unescaped '@' or '#' characters (common in Supabase passwords).
    """
    if not url or url.startswith("sqlite"):
        return url

    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://") :]
    elif url.startswith("postgresql://") and "+psycopg" not in url:
        url = "postgresql+psycopg://" + url[len("postgresql://") :]

    # Safely encode unescaped special chars in userinfo if present
    scheme_sep = "://"
    if scheme_sep in url:
        scheme, rest = url.split(scheme_sep, 1)
        if "@" in rest:
            userinfo, hostpart = rest.rsplit("@", 1)
            if ":" in userinfo:
                user, raw_pw = userinfo.split(":", 1)
                # Only quote if not already percent-encoded
                if any(ch in raw_pw for ch in ("@", "#", " ", "/", "?")):
                    raw_pw = urllib.parse.quote(raw_pw, safe="")
                url = f"{scheme}://{user}:{raw_pw}@{hostpart}"

    if "supabase.co" in url or "supabase.com" in url:
        if "sslmode=" not in url:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}sslmode=require"
    return url


def get_settings() -> Settings:
    raw_db = os.getenv("DATABASE_URL", "sqlite:///./local_dev.db").strip()
    return Settings(
        database_url=_normalize_db_url(raw_db),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip(),
        tms_base_url=os.getenv("TMS_BASE_URL", "https://d2fx6o52qv8n2b.cloudfront.net").rstrip("/"),
        tms_default_api_key=os.getenv("TMS_DEFAULT_API_KEY", "").strip(),
        eval_mode=os.getenv("EVAL_MODE", "true").lower() in ("1", "true", "yes"),
        port=int(os.getenv("PORT", "8080")),
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
    )
