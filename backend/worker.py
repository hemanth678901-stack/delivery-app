"""Lightweight DB-backed Async Write Queue & Auto-Reminder Worker (zero Redis/Celery needed)."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
from typing import Any

from sqlalchemy.orm import Session

from backend.models import Conversation, Message, WriteIntent, utcnow
from backend.service import _mark_ndr_resolved, record_timeline, send_polite_reminder
from backend.tms_client import TMSClient, TMSClientError

logger = logging.getLogger("dellivery-worker")


def process_queued_writes(db: Session, tms_client: TMSClient, batch_size: int = 10) -> dict[str, int]:
    """
    Drain queued WriteIntent rows whose next_retry_at <= now.
    Uses SELECT ... FOR UPDATE SKIP LOCKED on PostgreSQL for safe multi-instance concurrency.
    """
    now = utcnow()
    q = (
        db.query(WriteIntent)
        .filter(
            WriteIntent.status == "queued",
            (WriteIntent.next_retry_at.is_(None)) | (WriteIntent.next_retry_at <= now),
        )
        .order_by(WriteIntent.created_at.asc())
        .limit(batch_size)
    )
    if db.bind and db.bind.dialect.name == "postgresql":
        q = q.with_for_update(skip_locked=True)

    intents = q.all()
    succeeded = 0
    rescheduled = 0
    failed = 0

    for intent in intents:
        conv = (
            db.query(Conversation)
            .filter(Conversation.tenant_hash == intent.tenant_hash, Conversation.awb == intent.awb)
            .first()
        )
        if not conv or conv.tms_api_key == "DEMO_LOCAL":
            intent.status = "succeeded"
            db.commit()
            succeeded += 1
            continue

        payload = json.loads(intent.payload_json or "{}")
        try:
            res = tms_client.execute_idempotent_write(
                db=db,
                tenant_hash=intent.tenant_hash,
                api_key=conv.tms_api_key,
                awb=intent.awb,
                action=intent.action,
                payload=payload,
            )
            outcome_map = {
                "reattempt": "reattempt",
                "address": "address_updated",
                "payment-mode": "prepaid",
                "rto": "rto",
                "opt-out": "opted_out",
            }
            _mark_ndr_resolved(db, conv, outcome_map.get(intent.action, "reattempt"))
            record_timeline(
                db,
                intent.tenant_hash,
                intent.awb,
                "async_write_succeeded",
                f"Background worker completed TMS {intent.action} (key={res['idempotency_key'][:12]})",
                dedup_key=f"async_ok:{intent.idempotency_key}",
            )
            succeeded += 1
        except TMSClientError as exc:
            if intent.attempts < intent.max_attempts and (exc.status_code is None or exc.status_code >= 500 or exc.status_code == 429):
                backoff_sec = min(30 * (2 ** min(intent.attempts, 5)), 900)
                intent.status = "queued"
                intent.next_retry_at = utcnow() + dt.timedelta(seconds=backoff_sec)
                db.commit()
                rescheduled += 1
            else:
                intent.status = "failed"
                db.commit()
                record_timeline(
                    db,
                    intent.tenant_hash,
                    intent.awb,
                    "async_write_failed",
                    f"Background worker exhausted retries for TMS {intent.action}",
                    dedup_key=f"async_fail:{intent.idempotency_key}",
                )
                failed += 1

    return {"processed": len(intents), "succeeded": succeeded, "rescheduled": rescheduled, "failed": failed}


def process_auto_reminders(
    db: Session, inactivity_minutes: int = 240, batch_size: int = 25
) -> dict[str, int]:
    """
    Automatically send 1 polite reminder to open conversations that have received no customer reply
    after `inactivity_minutes` (default: 4 hours). Respects opt-out, human takeover, and max_reminders.
    """
    cutoff = utcnow() - dt.timedelta(minutes=inactivity_minutes)
    convs = (
        db.query(Conversation)
        .filter(
            Conversation.status == "open",
            Conversation.opted_out.is_(False),
            Conversation.human_takeover.is_(False),
            Conversation.reminder_sent.is_(False),
            Conversation.updated_at <= cutoff,
        )
        .order_by(Conversation.updated_at.asc())
        .limit(batch_size)
        .all()
    )

    sent_count = 0
    skipped_count = 0
    for conv in convs:
        # Only remind if customer has not replied yet (or last message was from bot)
        last_msg = (
            db.query(Message)
            .filter(Message.conversation_id == conv.id)
            .order_by(Message.created_at.desc())
            .first()
        )
        if last_msg and last_msg.sender == "customer":
            skipped_count += 1
            continue
        res = send_polite_reminder(db, conv.id)
        if res.get("sent"):
            sent_count += 1
        else:
            skipped_count += 1

    return {"checked": len(convs), "reminders_sent": sent_count, "skipped": skipped_count}


def run_worker_cycle(
    session_factory, tms_client: TMSClient, inactivity_minutes: int = 240
) -> dict[str, Any]:
    """Execute one complete non-blocking worker cycle (write queue + auto reminders)."""
    with session_factory() as db:
        writes = process_queued_writes(db, tms_client)
        reminders = process_auto_reminders(db, inactivity_minutes=inactivity_minutes)
        queued_remaining = db.query(WriteIntent).filter(WriteIntent.status == "queued").count()
    return {
        "writes": writes,
        "reminders": reminders,
        "queued_remaining": queued_remaining,
    }


async def background_worker_loop(
    session_factory,
    tms_client: TMSClient,
    interval_seconds: int = 30,
    inactivity_minutes: int = 240,
) -> None:
    """In-process asyncio background loop started in FastAPI lifespan."""
    while True:
        try:
            await asyncio.to_thread(run_worker_cycle, session_factory, tms_client, inactivity_minutes)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Background worker cycle error: %s", type(exc).__name__)
        await asyncio.sleep(interval_seconds)
