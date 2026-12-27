"""FastAPI application serving Eval Hooks, Ops Console APIs, and static SPA frontend."""
from __future__ import annotations

import logging
import os
import uuid
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.config import get_settings
from backend.db import create_session_factory
from backend.models import BrandConfig, Conversation, Message, TimelineEvent, WriteIntent
from backend.pii import scrub_pii
from backend.service import (
    compute_ops_metrics,
    handle_customer_message,
    record_timeline,
    send_polite_reminder,
    start_or_resume_conversation,
    sync_live_ndrs,
)
from backend.worker import background_worker_loop, run_worker_cycle
from backend.tms_client import TMSClient, TMSClientError

settings = get_settings()
logging.basicConfig(level=getattr(logging, settings.log_level, logging.INFO))
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("dellivery-ndr")


class StartEvalConversationRequest(BaseModel):
    awb: str = Field(..., min_length=1)
    tms_api_key: str = Field(..., min_length=1)


class SendMessageRequest(BaseModel):
    text: str = Field(..., min_length=1)


class CreateDemoNdrRequest(BaseModel):
    reason_code: str = "CUSTOMER_UNREACHABLE"
    language: str = "hinglish"
    customer_name: str = "Aarav Sharma"
    brand: str = "Dellivery Partner"
    tms_api_key: str | None = None
    use_live_tms: bool = False


class HumanTakeoverRequest(BaseModel):
    enabled: bool


class OperatorMessageRequest(BaseModel):
    text: str = Field(..., min_length=1)


class BrandConfigUpdateRequest(BaseModel):
    tone: str | None = None
    allow_prepaid_switch: bool | None = None
    supported_languages: str | None = None
    max_reminders: int | None = None


def create_app(
    database_url: str | None = None,
    tms_client: TMSClient | None = None,
    eval_mode: bool | None = None,
) -> FastAPI:
    from contextlib import asynccontextmanager
    from backend.db import init_db, make_engine
    from sqlalchemy.orm import sessionmaker

    cfg = get_settings()
    engine = make_engine(database_url or cfg.database_url)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    import threading
    _init_lock = threading.Lock()
    _db_ready = False

    def ensure_db() -> None:
        nonlocal _db_ready
        if _db_ready:
            return
        with _init_lock:
            if not _db_ready:
                init_db(engine)
                _db_ready = True

    if database_url is not None:
        ensure_db()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        import asyncio
        ensure_db()
        worker_task = None
        if os.getenv("DISABLE_BACKGROUND_WORKER", "false").lower() not in ("1", "true", "yes"):
            interval = int(os.getenv("WORKER_INTERVAL_SECONDS", "30"))
            inactivity = int(os.getenv("REMINDER_DELAY_MINUTES", "240"))
            worker_task = asyncio.create_task(
                background_worker_loop(SessionLocal, client, interval_seconds=interval, inactivity_minutes=inactivity)
            )
        try:
            yield
        finally:
            if worker_task:
                worker_task.cancel()
                try:
                    await worker_task
                except asyncio.CancelledError:
                    pass

    client = tms_client or TMSClient(base_url=cfg.tms_base_url)
    is_eval_mode = cfg.eval_mode if eval_mode is None else eval_mode

    app = FastAPI(title="Dellivery NDR Rescue", version="1.0.0", lifespan=lifespan)
    app.state.engine = engine
    app.state.SessionLocal = SessionLocal
    app.state.tms_client = client
    app.state.eval_mode = is_eval_mode

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    async def get_db():
        ensure_db()
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "eval_mode": app.state.eval_mode}

    # ---------- Required Eval Hook Endpoints (EXACT paths & schemas) ----------

    @app.post("/api/eval/conversations")
    def eval_start_conversation(req: StartEvalConversationRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
        if not app.state.eval_mode:
            raise HTTPException(status_code=403, detail="EVAL_MODE is disabled")
        try:
            return start_or_resume_conversation(
                db=db,
                tms_client=app.state.tms_client,
                awb=req.awb.strip(),
                tms_api_key=req.tms_api_key.strip(),
            )
        except TMSClientError as exc:
            logger.error("TMS error starting conversation for %s: %s", req.awb, scrub_pii(str(exc)))
            raise HTTPException(status_code=exc.status_code or 502, detail=str(exc))

    @app.post("/api/eval/conversations/{conversation_id}/messages")
    def eval_send_message(
        conversation_id: str, req: SendMessageRequest, db: Session = Depends(get_db)
    ) -> dict[str, Any]:
        if not app.state.eval_mode:
            raise HTTPException(status_code=403, detail="EVAL_MODE is disabled")
        try:
            return handle_customer_message(
                db=db,
                tms_client=app.state.tms_client,
                conversation_id=conversation_id,
                text=req.text,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="Conversation not found")
        except TMSClientError as exc:
            logger.error("TMS write error on %s: %s", conversation_id, scrub_pii(str(exc)))
            raise HTTPException(status_code=exc.status_code or 502, detail=str(exc))

    # ---------- Sandbox / Simulator Endpoints for UI ----------

    @app.post("/api/sandbox/create-ndr")
    def create_sandbox_ndr_and_start(req: CreateDemoNdrRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
        """
        Creates a test NDR (against live TMS sandbox if key is configured & requested,
        or cleanly in local simulator mode so evaluators can test end-to-end immediately).
        """
        api_key = (req.tms_api_key or cfg.tms_default_api_key or "").strip()
        if req.use_live_tms and api_key:
            try:
                created = app.state.tms_client.create_sandbox_ndr(
                    api_key=api_key,
                    reason_code=req.reason_code,
                    language=req.language,
                    customer_name=req.customer_name,
                )
                awb = created.get("awb") or created.get("shipment", {}).get("awb")
                if not awb:
                    raise HTTPException(status_code=502, detail="TMS did not return an AWB")
                res = start_or_resume_conversation(db, app.state.tms_client, awb, api_key)
                return {"mode": "live_tms", "awb": awb, **res}
            except TMSClientError as exc:
                raise HTTPException(status_code=exc.status_code or 502, detail=f"Live TMS error: {exc}")

        awb = f"DLV{uuid.uuid4().hex[:8].upper()}"
        demo_meta = {
            "awb": awb,
            "reason_code": req.reason_code,
            "language": req.language,
            "customer_name": req.customer_name,
            "brand": req.brand,
            "payment_mode": "cod",
        }
        res = start_or_resume_conversation(
            db=db,
            tms_client=app.state.tms_client,
            awb=awb,
            tms_api_key="DEMO_LOCAL",
            demo_metadata=demo_meta,
        )
        return {"mode": "simulator", "awb": awb, **res}

    @app.post("/api/conversations/{conversation_id}/messages")
    def simulator_send_message(
        conversation_id: str, req: SendMessageRequest, db: Session = Depends(get_db)
    ) -> dict[str, Any]:
        try:
            return handle_customer_message(
                db=db,
                tms_client=app.state.tms_client,
                conversation_id=conversation_id,
                text=req.text,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="Conversation not found")

    @app.post("/api/conversations/{conversation_id}/reminder")
    def trigger_reminder(conversation_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
        try:
            return send_polite_reminder(db, conversation_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="Conversation not found")

    # ---------- Ops Console Endpoints (M5 & G2) ----------

    @app.get("/api/ops/metrics")
    def ops_metrics(db: Session = Depends(get_db)) -> dict[str, Any]:
        return compute_ops_metrics(db)

    @app.get("/api/ops/conversations")
    def ops_list_conversations(
        status: str | None = Query(default=None),
        reason_code: str | None = Query(default=None),
        language: str | None = Query(default=None),
        brand: str | None = Query(default=None),
        db: Session = Depends(get_db),
    ) -> list[dict[str, Any]]:
        q = db.query(Conversation)
        if status:
            q = q.filter(Conversation.status == status)
        if reason_code:
            q = q.filter(Conversation.reason_code == reason_code)
        if language:
            q = q.filter(Conversation.language == language)
        if brand:
            q = q.filter(Conversation.brand == brand)
        convs = q.order_by(Conversation.updated_at.desc()).limit(200).all()
        return [
            {
                "id": c.id,
                "awb": c.awb,
                "reason_code": c.reason_code,
                "language": c.language,
                "brand": c.brand,
                "customer_name": c.customer_name,
                "status": c.status,
                "outcome": c.outcome,
                "human_takeover": c.human_takeover,
                "opted_out": c.opted_out,
                "reminder_sent": c.reminder_sent,
                "created_at": c.created_at.isoformat() + "Z",
                "updated_at": c.updated_at.isoformat() + "Z",
                "resolved_at": c.resolved_at.isoformat() + "Z" if c.resolved_at else None,
            }
            for c in convs
        ]

    @app.get("/api/ops/conversations/{conversation_id}")
    def ops_get_conversation(conversation_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
        c = db.get(Conversation, conversation_id)
        if not c:
            raise HTTPException(status_code=404, detail="Conversation not found")
        msgs = (
            db.query(Message)
            .filter(Message.conversation_id == c.id)
            .order_by(Message.created_at.asc())
            .all()
        )
        timeline = (
            db.query(TimelineEvent)
            .filter(TimelineEvent.tenant_hash == c.tenant_hash, TimelineEvent.awb == c.awb)
            .order_by(TimelineEvent.created_at.asc())
            .all()
        )
        return {
            "id": c.id,
            "awb": c.awb,
            "reason_code": c.reason_code,
            "language": c.language,
            "brand": c.brand,
            "customer_name": c.customer_name,
            "status": c.status,
            "outcome": c.outcome,
            "human_takeover": c.human_takeover,
            "opted_out": c.opted_out,
            "messages": [
                {"id": m.id, "sender": m.sender, "text": m.text, "created_at": m.created_at.isoformat() + "Z"}
                for m in msgs
            ],
            "timeline": [
                {
                    "id": t.id,
                    "event_type": t.event_type,
                    "summary": t.summary,
                    "created_at": t.created_at.isoformat() + "Z",
                }
                for t in timeline
            ],
        }

    @app.post("/api/ops/conversations/{conversation_id}/takeover")
    def ops_toggle_takeover(
        conversation_id: str, req: HumanTakeoverRequest, db: Session = Depends(get_db)
    ) -> dict[str, Any]:
        c = db.get(Conversation, conversation_id)
        if not c:
            raise HTTPException(status_code=404, detail="Conversation not found")
        c.human_takeover = req.enabled
        db.commit()
        record_timeline(
            db,
            c.tenant_hash,
            c.awb,
            "human_takeover",
            f"Human takeover {'ENABLED (AI paused)' if req.enabled else 'DISABLED (AI resumed)'}",
            dedup_key=f"takeover:{c.id}:{req.enabled}:{c.updated_at.isoformat()}",
        )
        return {"id": c.id, "human_takeover": c.human_takeover}

    @app.post("/api/ops/conversations/{conversation_id}/operator-message")
    def ops_send_operator_message(
        conversation_id: str, req: OperatorMessageRequest, db: Session = Depends(get_db)
    ) -> dict[str, Any]:
        c = db.get(Conversation, conversation_id)
        if not c:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if c.opted_out:
            raise HTTPException(status_code=400, detail="Customer opted out via STOP")
        msg = Message(conversation_id=c.id, sender="operator", text=req.text.strip())
        db.add(msg)
        db.commit()
        record_timeline(
            db,
            c.tenant_hash,
            c.awb,
            "operator_message",
            "Ops agent sent manual reply",
            dedup_key=f"op_msg:{msg.id}",
        )
        return {"id": msg.id, "sender": "operator", "text": msg.text, "created_at": msg.created_at.isoformat() + "Z"}

    @app.get("/api/ops/brands")
    def ops_list_brands(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
        brands = db.query(BrandConfig).order_by(BrandConfig.brand_name.asc()).all()
        return [
            {
                "brand_name": b.brand_name,
                "tone": b.tone,
                "allow_prepaid_switch": b.allow_prepaid_switch,
                "supported_languages": b.supported_languages,
                "max_reminders": b.max_reminders,
            }
            for b in brands
        ]

    @app.put("/api/ops/brands/{brand_name}")
    def ops_update_brand(
        brand_name: str, req: BrandConfigUpdateRequest, db: Session = Depends(get_db)
    ) -> dict[str, Any]:
        b = db.get(BrandConfig, brand_name)
        if not b:
            b = BrandConfig(brand_name=brand_name)
            db.add(b)
        if req.tone is not None:
            b.tone = req.tone
        if req.allow_prepaid_switch is not None:
            b.allow_prepaid_switch = req.allow_prepaid_switch
        if req.supported_languages is not None:
            b.supported_languages = req.supported_languages
        if req.max_reminders is not None:
            b.max_reminders = req.max_reminders
        db.commit()
        return {
            "brand_name": b.brand_name,
            "tone": b.tone,
            "allow_prepaid_switch": b.allow_prepaid_switch,
            "supported_languages": b.supported_languages,
            "max_reminders": b.max_reminders,
        }


    # ---------- Webhooks, Live TMS Sync & Async Worker Controls ----------

    @app.post("/api/webhooks/tms")
    def tms_webhook_receiver(payload: dict[str, Any], db: Session = Depends(get_db)) -> dict[str, Any]:
        """Receive live TMS ndr.created webhook events idempotently."""
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        awb = str(data.get("awb") or "").strip()
        if not awb:
            raise HTTPException(status_code=400, detail="Missing awb in webhook payload")
        api_key = (cfg.tms_default_api_key or "DEMO_LOCAL").strip()
        res = start_or_resume_conversation(
            db=db,
            tms_client=app.state.tms_client,
            awb=awb,
            tms_api_key=api_key,
            demo_metadata=data,
        )
        return {"received": True, "awb": awb, **res}

    @app.post("/api/ops/sync-ndrs")
    def ops_sync_live_ndrs(
        limit: int = Query(default=15, ge=1, le=50),
        tms_api_key: str | None = Query(default=None),
        db: Session = Depends(get_db),
    ) -> dict[str, Any]:
        """Pull open NDRs from live TMS Sandbox into the Ops Console (deduplicated per AWB)."""
        key = (tms_api_key or cfg.tms_default_api_key or "").strip()
        if not key:
            raise HTTPException(status_code=400, detail="TMS_DEFAULT_API_KEY not configured")
        try:
            return sync_live_ndrs(db=db, tms_client=app.state.tms_client, api_key=key, limit=limit)
        except TMSClientError as exc:
            raise HTTPException(status_code=exc.status_code or 502, detail=str(exc))

    @app.get("/api/ops/queue")
    def ops_queue_status(db: Session = Depends(get_db)) -> dict[str, Any]:
        queued = db.query(WriteIntent).filter(WriteIntent.status == "queued").count()
        succeeded = db.query(WriteIntent).filter(WriteIntent.status == "succeeded").count()
        failed = db.query(WriteIntent).filter(WriteIntent.status == "failed").count()
        return {"queued": queued, "succeeded": succeeded, "failed": failed}

    @app.post("/api/ops/worker/run-once")
    def ops_run_worker_once(inactivity_minutes: int = Query(default=240, ge=0)) -> dict[str, Any]:
        """Trigger one background queue + auto-reminder cycle (also usable by Cloud Scheduler)."""
        ensure_db()
        return run_worker_cycle(SessionLocal, app.state.tms_client, inactivity_minutes=inactivity_minutes)

    # ---------- Static Frontend SPA ----------

    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    if frontend_dir.exists():
        app.mount("/static", StaticFiles(directory=str(frontend_dir)), name="static")

        @app.get("/")
        def serve_index():
            return Response(content=(frontend_dir / "index.html").read_bytes(), media_type="text/html; charset=utf-8")

        @app.get("/styles.css")
        def serve_styles():
            return Response(content=(frontend_dir / "styles.css").read_bytes(), media_type="text/css; charset=utf-8")

        @app.get("/config.js")
        def serve_config_js():
            return Response(content=(frontend_dir / "config.js").read_bytes(), media_type="application/javascript; charset=utf-8")

        @app.get("/app.js")
        def serve_app_js():
            return Response(content=(frontend_dir / "app.js").read_bytes(), media_type="application/javascript; charset=utf-8")

    return app


app = create_app()
