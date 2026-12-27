"""SQLAlchemy ORM models for Dellivery NDR Rescue."""
from __future__ import annotations

import datetime as dt
import uuid
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, relationship


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def new_id() -> str:
    return uuid.uuid4().hex


class Base(DeclarativeBase):
    pass


class NdrEvent(Base):
    """Append-only NDR event log (multiple NDRs per AWB are expected and deduped in SQL)."""

    __tablename__ = "ndr_events"

    id = Column(String(64), primary_key=True, default=new_id)
    tenant_hash = Column(String(64), nullable=False, index=True)
    awb = Column(String(64), nullable=False, index=True)
    reason_code = Column(String(64), nullable=False)
    status = Column(String(32), nullable=False, default="open")
    language = Column(String(32), nullable=False, default="en")
    brand = Column(String(128), nullable=False, default="Dellivery Partner")
    outcome = Column(String(64), nullable=True)  # reattempt | address_updated | prepaid | rto | opted_out | None
    attempt_number = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, nullable=False, default=utcnow, index=True)
    resolved_at = Column(DateTime, nullable=True)


class Conversation(Base):
    """One active/resumable conversation per (tenant_hash, awb)."""

    __tablename__ = "conversations"
    __table_args__ = (UniqueConstraint("tenant_hash", "awb", name="uq_conv_tenant_awb"),)

    id = Column(String(64), primary_key=True, default=new_id)
    tenant_hash = Column(String(64), nullable=False, index=True)
    awb = Column(String(64), nullable=False, index=True)
    tms_api_key = Column(Text, nullable=False)
    reason_code = Column(String(64), nullable=False)
    language = Column(String(32), nullable=False, default="en")
    brand = Column(String(128), nullable=False, default="Dellivery Partner")
    customer_name = Column(String(128), nullable=False, default="Customer")
    customer_phone = Column(String(64), nullable=True)
    payment_mode = Column(String(32), nullable=False, default="cod")
    cod_amount = Column(Integer, nullable=True)
    status = Column(String(32), nullable=False, default="open")  # open | pending_confirmation | resolved | opted_out | closed
    outcome = Column(String(64), nullable=True)
    pending_action_json = Column(Text, nullable=True)
    human_takeover = Column(Boolean, nullable=False, default=False)
    opted_out = Column(Boolean, nullable=False, default=False)
    reminder_sent = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=utcnow)
    updated_at = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    resolved_at = Column(DateTime, nullable=True)

    messages = relationship("Message", back_populates="conversation", order_by="Message.created_at")


class Message(Base):
    """Individual chat message in a conversation."""

    __tablename__ = "messages"

    id = Column(String(64), primary_key=True, default=new_id)
    conversation_id = Column(String(64), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    sender = Column(String(32), nullable=False)  # bot | customer | operator | system
    text = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, default=utcnow, index=True)

    conversation = relationship("Conversation", back_populates="messages")


class TimelineEvent(Base):
    """Deduplicated, immutable per-AWB audit timeline."""

    __tablename__ = "timeline_events"
    __table_args__ = (UniqueConstraint("tenant_hash", "awb", "dedup_key", name="uq_timeline_dedup"),)

    id = Column(String(64), primary_key=True, default=new_id)
    tenant_hash = Column(String(64), nullable=False, index=True)
    awb = Column(String(64), nullable=False, index=True)
    event_type = Column(String(64), nullable=False)
    summary = Column(Text, nullable=False)
    metadata_json = Column(Text, nullable=True)
    dedup_key = Column(String(128), nullable=False)
    created_at = Column(DateTime, nullable=False, default=utcnow, index=True)


class WriteIntent(Base):
    """Crash-safe idempotency log for every TMS write-back."""

    __tablename__ = "write_intents"

    id = Column(String(64), primary_key=True, default=new_id)
    idempotency_key = Column(String(128), nullable=False, unique=True, index=True)
    tenant_hash = Column(String(64), nullable=False, index=True)
    awb = Column(String(64), nullable=False, index=True)
    action = Column(String(64), nullable=False)
    payload_json = Column(Text, nullable=False)
    status = Column(String(32), nullable=False, default="pending")  # pending | succeeded | failed
    attempts = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=10)
    next_retry_at = Column(DateTime, nullable=True, index=True)
    last_error = Column(Text, nullable=True)
    response_json = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)
    updated_at = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)


class BrandConfig(Base):
    """Per-brand messaging and action policy configuration (G2)."""

    __tablename__ = "brand_configs"

    brand_name = Column(String(128), primary_key=True)
    tone = Column(String(64), nullable=False, default="friendly_concise")
    allow_prepaid_switch = Column(Boolean, nullable=False, default=True)
    supported_languages = Column(String(128), nullable=False, default="en,hinglish,hi,ta")
    max_reminders = Column(Integer, nullable=False, default=1)
    updated_at = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
