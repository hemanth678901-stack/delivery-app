"""Database engine, session factory, and default brand seed."""
from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.config import get_settings
from backend.models import Base, BrandConfig

DEFAULT_BRANDS = [
    {
        "brand_name": "Dellivery Partner",
        "tone": "friendly_concise",
        "allow_prepaid_switch": True,
        "supported_languages": "en,hinglish,hi,ta",
        "max_reminders": 1,
    },
    {
        "brand_name": "UrbanThread",
        "tone": "warm_casual",
        "allow_prepaid_switch": True,
        "supported_languages": "en,hinglish,hi,ta",
        "max_reminders": 1,
    },
    {
        "brand_name": "KisanFresh",
        "tone": "polite_direct",
        "allow_prepaid_switch": False,
        "supported_languages": "en,hinglish,hi,ta",
        "max_reminders": 1,
    },
    {
        "brand_name": "TechKart",
        "tone": "professional_concise",
        "allow_prepaid_switch": True,
        "supported_languages": "en,hinglish,hi,ta",
        "max_reminders": 1,
    },
    {"brand_name": "Wakefit", "tone": "warm_helpful", "allow_prepaid_switch": True, "supported_languages": "en,hinglish,hi,ta", "max_reminders": 1},
    {"brand_name": "boAt", "tone": "energetic_concise", "allow_prepaid_switch": True, "supported_languages": "en,hinglish,hi,ta", "max_reminders": 1},
    {"brand_name": "Mamaearth", "tone": "warm_casual", "allow_prepaid_switch": True, "supported_languages": "en,hinglish,hi,ta", "max_reminders": 1},
    {"brand_name": "Plum", "tone": "friendly_concise", "allow_prepaid_switch": True, "supported_languages": "en,hinglish,hi,ta", "max_reminders": 1},
    {"brand_name": "Bewakoof", "tone": "casual_fun", "allow_prepaid_switch": True, "supported_languages": "en,hinglish,hi,ta", "max_reminders": 1},
    {"brand_name": "Snitch", "tone": "modern_concise", "allow_prepaid_switch": True, "supported_languages": "en,hinglish,hi,ta", "max_reminders": 1},
    {"brand_name": "Sugar Cosmetics", "tone": "warm_professional", "allow_prepaid_switch": True, "supported_languages": "en,hinglish,hi,ta", "max_reminders": 1},
    {"brand_name": "The Souled Store", "tone": "casual_friendly", "allow_prepaid_switch": True, "supported_languages": "en,hinglish,hi,ta", "max_reminders": 1},
    {"brand_name": "Lenskart Lite", "tone": "professional_concise", "allow_prepaid_switch": True, "supported_languages": "en,hinglish,hi,ta", "max_reminders": 1},
    {"brand_name": "Bombay Shaving Co", "tone": "polite_direct", "allow_prepaid_switch": False, "supported_languages": "en,hinglish,hi,ta", "max_reminders": 1},
]


def make_engine(database_url: str | None = None):
    url = database_url or get_settings().database_url
    if url == "sqlite:///:memory:":
        return create_engine(
            url,
            future=True,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    return create_engine(url, future=True, pool_pre_ping=True, connect_args=connect_args)


def init_db(engine) -> None:
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    with SessionLocal() as db:
        for item in DEFAULT_BRANDS:
            if not db.get(BrandConfig, item["brand_name"]):
                db.add(BrandConfig(**item))
        db.commit()


def create_session_factory(database_url: str | None = None):
    engine = make_engine(database_url)
    init_db(engine)
    return engine, sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def get_db_session(session_factory) -> Session:
    return session_factory()
