"""Core NDR Rescue orchestration, state machine, timeline, and SQL window-function metrics."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import statistics
from typing import Any

from sqlalchemy import text as sql_text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.llm_agent import (
    build_opener,
    detect_language,
    extract_turn_with_gemini,
    normalize_lang,
    normalize_reason_code,
    render_reply,
)
from backend.models import (
    BrandConfig,
    Conversation,
    Message,
    NdrEvent,
    TimelineEvent,
    WriteIntent,
    utcnow,
)
from backend.pii import enforce_output_guardrail, scrub_pii
from backend.rules import (
    is_opt_out,
    parse_date_from_text,
    parse_slot,
    today_ist,
    validate_reattempt_date,
)
from backend.tms_client import TMSClient, TMSClientError


def hash_tenant(api_key: str) -> str:
    return hashlib.sha256((api_key or "demo").encode("utf-8")).hexdigest()[:16]


def record_timeline(
    db: Session,
    tenant_hash: str,
    awb: str,
    event_type: str,
    summary: str,
    dedup_key: str,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Append an immutable, deduplicated timeline event for an AWB."""
    existing = (
        db.query(TimelineEvent)
        .filter(
            TimelineEvent.tenant_hash == tenant_hash,
            TimelineEvent.awb == awb,
            TimelineEvent.dedup_key == dedup_key,
        )
        .first()
    )
    if existing:
        return
    ev = TimelineEvent(
        tenant_hash=tenant_hash,
        awb=awb,
        event_type=event_type,
        summary=scrub_pii(summary),
        metadata_json=json.dumps(metadata or {}, sort_keys=True),
        dedup_key=dedup_key,
    )
    db.add(ev)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()


def _extract_shipment_metadata(raw_shipment: dict[str, Any], raw_ndr: dict[str, Any] | None = None) -> dict[str, Any]:
    """Defensively parse live TMS shipment/NDR payload fields."""
    ship = raw_shipment.get("shipment") if isinstance(raw_shipment.get("shipment"), dict) else raw_shipment
    ndr = raw_ndr or {}
    if not ndr and isinstance(raw_shipment.get("ndr"), dict):
        ndr = raw_shipment["ndr"]
    if not ndr and isinstance(ship.get("ndr"), dict):
        ndr = ship["ndr"]

    ndr_customer = ndr.get("customer") if isinstance(ndr.get("customer"), dict) else {}
    ship_customer = ship.get("customer") if isinstance(ship.get("customer"), dict) else {}
    customer = {**ship_customer, **ndr_customer}
    timeline_detail = None
    tl = ship.get("timeline")
    if isinstance(tl, list) and tl and isinstance(tl[-1], dict):
        timeline_detail = tl[-1].get("detail")
    reason_code = normalize_reason_code(
        ndr.get("reason_code")
        or ship.get("reason_code")
        or ship.get("ndr_reason")
        or raw_shipment.get("reason_code")
        or timeline_detail
        or "CUSTOMER_UNREACHABLE"
    )
    language = normalize_lang(
        customer.get("preferred_language")
        or ndr.get("preferred_language")
        or ndr.get("language")
        or customer.get("language")
        or ship.get("language")
        or raw_shipment.get("language")
        or "en"
    )
    customer_name = (
        ndr.get("customer_name")
        or customer.get("name")
        or ship.get("customer_name")
        or raw_shipment.get("customer_name")
        or "Customer"
    )
    customer_phone = (
        customer.get("phone")
        or ship.get("customer_phone")
        or ndr.get("customer_phone")
    )
    brand = (
        ship.get("brand")
        or ship.get("merchant_name")
        or ship.get("seller")
        or ndr.get("brand")
        or "Dellivery Partner"
    )
    payment_mode = str(ship.get("payment_mode") or ndr.get("payment_mode") or "cod").lower()
    cod_amount = ship.get("cod_amount") or ndr.get("cod_amount")
    return {
        "reason_code": reason_code,
        "language": language,
        "customer_name": str(customer_name),
        "customer_phone": str(customer_phone) if customer_phone else None,
        "brand": str(brand),
        "payment_mode": payment_mode,
        "cod_amount": int(cod_amount) if isinstance(cod_amount, (int, float)) else None,
    }


def _get_brand_config(db: Session, brand_name: str) -> BrandConfig:
    cfg = db.get(BrandConfig, brand_name)
    if cfg:
        return cfg
    default_cfg = db.get(BrandConfig, "Dellivery Partner")
    if default_cfg:
        return default_cfg
    return BrandConfig(
        brand_name=brand_name,
        tone="friendly_concise",
        allow_prepaid_switch=True,
        supported_languages="en,hinglish,hi,ta",
        max_reminders=1,
    )


def start_or_resume_conversation(
    db: Session,
    tms_client: TMSClient,
    awb: str,
    tms_api_key: str,
    demo_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Create or resume a conversation for (tenant, awb).
    Deduplicated by (tenant_hash, awb) so repeated eval calls never corrupt state.
    """
    tenant_hash = hash_tenant(tms_api_key)
    existing = (
        db.query(Conversation)
        .filter(Conversation.tenant_hash == tenant_hash, Conversation.awb == awb)
        .first()
    )
    if existing:
        first_bot = (
            db.query(Message)
            .filter(Message.conversation_id == existing.id, Message.sender == "bot")
            .order_by(Message.created_at.asc())
            .first()
        )
        msgs = [{"text": first_bot.text}] if first_bot else []
        return {"conversation_id": existing.id, "messages": msgs}

    if demo_metadata is not None:
        meta = _extract_shipment_metadata(demo_metadata, demo_metadata)
    else:
        raw_shipment: dict[str, Any] = {}
        raw_ndr: dict[str, Any] | None = None
        try:
            raw_shipment = tms_client.get_shipment(tms_api_key, awb)
        except TMSClientError:
            raw_shipment = {}
        try:
            ndrs = tms_client.list_ndrs(tms_api_key, status=None, awb=awb)
            if ndrs:
                raw_ndr = ndrs[0]
        except TMSClientError:
            raw_ndr = None
        if not raw_shipment and not raw_ndr:
            raise TMSClientError(f"Shipment/NDR not found for AWB {awb}", status_code=404)
        meta = _extract_shipment_metadata(raw_shipment, raw_ndr)

    brand_cfg = _get_brand_config(db, meta["brand"])

    conv = Conversation(
        tenant_hash=tenant_hash,
        awb=awb,
        tms_api_key=tms_api_key,
        reason_code=meta["reason_code"],
        language=meta["language"],
        brand=meta["brand"],
        customer_name=meta["customer_name"],
        customer_phone=meta["customer_phone"],
        payment_mode=meta["payment_mode"],
        cod_amount=meta["cod_amount"],
        status="open",
    )
    db.add(conv)
    db.flush()

    ndr_event = NdrEvent(
        tenant_hash=tenant_hash,
        awb=awb,
        reason_code=meta["reason_code"],
        status="open",
        language=meta["language"],
        brand=meta["brand"],
    )
    db.add(ndr_event)
    db.commit()

    record_timeline(
        db,
        tenant_hash,
        awb,
        "ndr_received",
        f"NDR opened ({meta['reason_code']}) for {meta['brand']} in {meta['language']}",
        dedup_key=f"ndr_received:{conv.id}",
        metadata={"reason_code": meta["reason_code"], "language": meta["language"]},
    )

    opener = build_opener(
        reason_code=meta["reason_code"],
        language=meta["language"],
        awb=awb,
        brand=meta["brand"],
        allow_prepaid=brand_cfg.allow_prepaid_switch,
    )
    msg = Message(conversation_id=conv.id, sender="bot", text=opener)
    db.add(msg)
    db.commit()

    record_timeline(
        db,
        tenant_hash,
        awb,
        "opener_sent",
        f"Sent reason-specific opener ({meta['reason_code']}, {meta['language']})",
        dedup_key=f"opener_sent:{conv.id}",
    )

    return {"conversation_id": conv.id, "messages": [{"text": opener}]}


def _add_bot_reply(db: Session, conv: Conversation, reply: str, event_type: str = "bot_reply") -> list[dict[str, str]]:
    safe_reply, was_blocked = enforce_output_guardrail(reply, conv.language)
    msg = Message(conversation_id=conv.id, sender="bot", text=safe_reply)
    db.add(msg)
    db.commit()
    record_timeline(
        db,
        conv.tenant_hash,
        conv.awb,
        event_type,
        "Guardrail rewrote unsafe reply" if was_blocked else f"Bot replied ({conv.language})",
        dedup_key=f"{event_type}:{msg.id}",
    )
    return [{"text": safe_reply}]


def _mark_ndr_resolved(db: Session, conv: Conversation, outcome: str) -> None:
    now = utcnow()
    conv.status = "opted_out" if outcome == "opted_out" else "resolved"
    conv.outcome = outcome
    conv.resolved_at = now
    conv.pending_action_json = None
    db.add(
        NdrEvent(
            tenant_hash=conv.tenant_hash,
            awb=conv.awb,
            reason_code=conv.reason_code,
            status="closed",
            language=conv.language,
            brand=conv.brand,
            outcome=outcome,
            created_at=now,
            resolved_at=now,
        )
    )
    db.commit()


def _execute_pending_write(
    db: Session,
    tms_client: TMSClient,
    conv: Conversation,
    pending: dict[str, Any],
    is_demo_local: bool = False,
) -> dict[str, Any]:
    action = pending["action"]
    payload = pending["payload"]

    if is_demo_local:
        # Local demo mode when user hasn't configured a live TMS key yet
        return {"idempotency_key": f"demo-{conv.awb}-{action}", "demo": True, "response": {"ok": True}}

    record_timeline(
        db,
        conv.tenant_hash,
        conv.awb,
        "tms_write_attempted",
        f"Executing idempotent TMS write: {action}",
        dedup_key=f"tms_attempt:{conv.id}:{action}:{json.dumps(payload, sort_keys=True)}",
        metadata={"action": action},
    )
    try:
        result = tms_client.execute_idempotent_write(
            db=db,
            tenant_hash=conv.tenant_hash,
            api_key=conv.tms_api_key,
            awb=conv.awb,
            action=action,
            payload=payload,
        )
        record_timeline(
            db,
            conv.tenant_hash,
            conv.awb,
            "tms_write_succeeded",
            f"TMS {action} succeeded (idempotency={result['idempotency_key'][:12]})",
            dedup_key=f"tms_success:{result['idempotency_key']}",
            metadata={"action": action, "idempotency_key": result["idempotency_key"]},
        )
        return result
    except TMSClientError as exc:
        if exc.status_code is None or exc.status_code >= 500 or exc.status_code == 429:
            from backend.tms_client import make_idempotency_key
            idem_key = make_idempotency_key(conv.awb, action, payload)
            intent = db.query(WriteIntent).filter(WriteIntent.idempotency_key == idem_key).first()
            if intent:
                intent.status = "queued"
                intent.next_retry_at = utcnow() + dt.timedelta(seconds=15)
                db.commit()
            record_timeline(
                db,
                conv.tenant_hash,
                conv.awb,
                "tms_write_queued",
                f"TMS busy ({exc.status_code or 'timeout'}); queued {action} for async retry",
                dedup_key=f"tms_queued:{idem_key}",
            )
            return {"idempotency_key": idem_key, "queued": True, "response": {}}
        raise


def handle_customer_message(
    db: Session,
    tms_client: TMSClient,
    conversation_id: str,
    text: str,
    reference_date: dt.date | None = None,
    gemini_api_key: str | None = None,
) -> dict[str, Any]:
    """
    Process a customer WhatsApp reply:
    opt-out -> human takeover -> PII scrub -> Gemini extraction -> business rules -> confirm or TMS write-back.
    """
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise KeyError(f"Conversation not found: {conversation_id}")

    is_demo_local = conv.tms_api_key == "DEMO_LOCAL"
    inbound = Message(conversation_id=conv.id, sender="customer", text=text)
    db.add(inbound)
    db.commit()

    record_timeline(
        db,
        conv.tenant_hash,
        conv.awb,
        "customer_message",
        f"Customer replied: {scrub_pii(text, [conv.customer_name])[:140]}",
        dedup_key=f"cust_msg:{inbound.id}",
    )

    # 1. Permanently opted-out suppression (M6)
    if conv.opted_out:
        return {"messages": []}

    # 2. Immediate STOP / opt-out handling (M6)
    if is_opt_out(text):
        conv.language = detect_language(text, fallback=conv.language)
        if not is_demo_local:
            tms_client.execute_idempotent_write(
                db=db,
                tenant_hash=conv.tenant_hash,
                api_key=conv.tms_api_key,
                awb=conv.awb,
                action="opt-out",
                payload={},
            )
        conv.opted_out = True
        _mark_ndr_resolved(db, conv, "opted_out")
        record_timeline(
            db,
            conv.tenant_hash,
            conv.awb,
            "opted_out",
            "Customer opted out via STOP; TMS opt-out recorded",
            dedup_key=f"opted_out:{conv.id}",
        )
        reply = render_reply("opted_out", conv.language)
        return {"messages": _add_bot_reply(db, conv, reply, event_type="opt_out_ack")}

    # 3. Human takeover pauses automated AI replies (M5)
    if conv.human_takeover:
        return {"messages": []}

    pending = json.loads(conv.pending_action_json) if conv.pending_action_json else None
    has_confirm_pending = bool(pending and pending.get("awaiting_confirm"))
    ref_date = reference_date or today_ist()

    prior_msgs = (
        db.query(Message)
        .filter(Message.conversation_id == conv.id, Message.id != inbound.id)
        .order_by(Message.created_at.desc())
        .limit(6)
        .all()
    )
    recent_history = [{"sender": m.sender, "text": m.text} for m in reversed(prior_msgs)]
    turn, _ = extract_turn_with_gemini(
        raw_customer_text=text,
        customer_name=conv.customer_name,
        current_language=conv.language,
        reason_code=conv.reason_code,
        has_pending_action=has_confirm_pending,
        reference_date=ref_date,
        gemini_api_key=gemini_api_key,
        recent_history=recent_history,
    )
    conv.language = turn.language
    db.commit()

    # 4. Abuse / refusal polite close (M3)
    if turn.intent == "abuse":
        conv.status = "closed"
        conv.pending_action_json = None
        db.commit()
        record_timeline(
            db,
            conv.tenant_hash,
            conv.awb,
            "closed_polite",
            "Closed conversation politely after abusive/hostile message",
            dedup_key=f"closed_abuse:{inbound.id}",
        )
        return {"messages": _add_bot_reply(db, conv, render_reply("polite_close", conv.language))}

    # 5. Explicit confirmation before TMS write-back (M3 + M4)
    if has_confirm_pending and turn.intent == "confirm_yes":
        _execute_pending_write(db, tms_client, conv, pending, is_demo_local=is_demo_local)
        action = pending["action"]
        payload = pending["payload"]
        if action == "reattempt":
            _mark_ndr_resolved(db, conv, "reattempt")
            reply = render_reply("done_reattempt", conv.language, date=payload["date"], slot=payload["slot"])
        elif action == "address":
            _mark_ndr_resolved(db, conv, "address_updated")
            reply = render_reply(
                "done_address",
                conv.language,
                line1=payload["line1"],
                city=payload["city"],
                pincode=payload["pincode"],
            )
        elif action == "payment-mode":
            _mark_ndr_resolved(db, conv, "prepaid")
            reply = render_reply("done_prepaid", conv.language)
        else:
            _mark_ndr_resolved(db, conv, "rto")
            reply = render_reply("done_rto", conv.language)
        return {"messages": _add_bot_reply(db, conv, reply, event_type="resolved")}

    if has_confirm_pending and turn.intent == "confirm_no":
        conv.pending_action_json = None
        conv.status = "open"
        db.commit()
        return {"messages": _add_bot_reply(db, conv, render_reply("confirm_cancelled", conv.language))}

    # Handle partial reattempt follow-up (e.g. customer confirmed proposed Monday or gave missing slot/date)
    if pending and pending.get("action") == "reattempt" and not pending.get("awaiting_confirm"):
        if turn.intent == "confirm_yes" and pending.get("suggested_date"):
            turn.intent = "reattempt"
            turn.entities["date"] = pending["suggested_date"]
            if pending.get("slot") and not turn.entities.get("slot"):
                turn.entities["slot"] = pending["slot"]

    # 6. Reattempt flow (with IST today..today+3 & NEVER Sunday validation)
    if turn.intent == "reattempt":
        raw_date = turn.entities.get("date")
        slot = turn.entities.get("slot") or parse_slot(text) or (pending.get("slot") if pending and pending.get("action") == "reattempt" else None)
        target_date: dt.date | None = None
        if raw_date:
            try:
                target_date = dt.date.fromisoformat(str(raw_date))
            except ValueError:
                target_date = parse_date_from_text(text, reference_date=ref_date)
        else:
            target_date = parse_date_from_text(text, reference_date=ref_date)

        if not target_date and pending and pending.get("action") == "reattempt" and pending.get("date"):
            target_date = dt.date.fromisoformat(pending["date"])

        if target_date:
            ok, reason, suggested = validate_reattempt_date(target_date, reference_date=ref_date)
            if not ok:
                conv.pending_action_json = json.dumps(
                    {
                        "action": "reattempt",
                        "awaiting_confirm": False,
                        "suggested_date": suggested.isoformat() if suggested else None,
                        "slot": slot,
                    }
                )
                db.commit()
                if reason == "sunday_not_allowed":
                    slot_hint = f"({slot})" if slot else "(morning/afternoon/evening)"
                    reply = render_reply(
                        "sunday_reject",
                        conv.language,
                        bad_date=target_date.isoformat(),
                        suggested_date=suggested.isoformat() if suggested else "",
                        slot_hint=slot_hint,
                    )
                else:
                    reply = render_reply(
                        "date_out_of_window",
                        conv.language,
                        suggested_date=suggested.isoformat() if suggested else "",
                    )
                return {"messages": _add_bot_reply(db, conv, reply, event_type="date_rejected")}

            if not slot:
                conv.pending_action_json = json.dumps(
                    {"action": "reattempt", "awaiting_confirm": False, "date": target_date.isoformat()}
                )
                db.commit()
                return {"messages": _add_bot_reply(db, conv, render_reply("ask_slot", conv.language, date=target_date.isoformat()))}

            # Both valid date and slot -> ask explicit confirmation before write
            payload = {"date": target_date.isoformat(), "slot": slot, "note": f"Customer confirmed via WhatsApp ({conv.language})"}
            conv.pending_action_json = json.dumps({"action": "reattempt", "awaiting_confirm": True, "payload": payload})
            conv.status = "pending_confirmation"
            db.commit()
            return {
                "messages": _add_bot_reply(
                    db, conv, render_reply("confirm_reattempt", conv.language, date=payload["date"], slot=payload["slot"])
                )
            }

        if slot:
            conv.pending_action_json = json.dumps({"action": "reattempt", "awaiting_confirm": False, "slot": slot})
            db.commit()
            return {"messages": _add_bot_reply(db, conv, render_reply("ask_date", conv.language, slot=slot))}

    # 7. Address update flow (Bonus #1: Live pincode serviceability check, fail-closed!)
    if turn.intent == "address":
        pincode = str(turn.entities.get("pincode") or "").strip()
        if not pincode or len(pincode) != 6 or not pincode.isdigit():
            return {"messages": _add_bot_reply(db, conv, render_reply("pincode_missing", conv.language))}

        if is_demo_local:
            serviceable = pincode not in ("999999", "000000", "111111")
            pin_info = {"pincode": pincode, "serviceable": serviceable, "city": turn.entities.get("city") or "Bengaluru"}
        else:
            try:
                pin_info = tms_client.check_pincode(conv.tms_api_key, pincode)
            except TMSClientError:
                # Fail-closed on unverified pincode
                pin_info = {"pincode": pincode, "serviceable": False}

        record_timeline(
            db,
            conv.tenant_hash,
            conv.awb,
            "pincode_checked",
            f"Pincode {pincode} serviceable={pin_info['serviceable']}",
            dedup_key=f"pin_check:{inbound.id}:{pincode}",
            metadata={"pincode": pincode, "serviceable": pin_info["serviceable"]},
        )

        if not pin_info["serviceable"]:
            return {
                "messages": _add_bot_reply(
                    db, conv, render_reply("pincode_unserviceable", conv.language, pincode=pincode), event_type="pincode_rejected"
                )
            }

        payload = {
            "line1": str(turn.entities.get("line1") or "Updated address"),
            "landmark": str(turn.entities.get("landmark") or "Near main road"),
            "city": str(pin_info.get("city") or turn.entities.get("city") or "Bengaluru"),
            "pincode": pincode,
        }
        conv.pending_action_json = json.dumps({"action": "address", "awaiting_confirm": True, "payload": payload})
        conv.status = "pending_confirmation"
        db.commit()
        return {
            "messages": _add_bot_reply(
                db,
                conv,
                render_reply(
                    "confirm_address",
                    conv.language,
                    pincode=pincode,
                    line1=payload["line1"],
                    landmark=payload["landmark"],
                    city=payload["city"],
                ),
            )
        }

    # 8. Switch COD -> Prepaid (respects G2 BrandConfig)
    if turn.intent == "prepaid":
        brand_cfg = _get_brand_config(db, conv.brand)
        if not brand_cfg.allow_prepaid_switch:
            return {"messages": _add_bot_reply(db, conv, render_reply("prepaid_not_allowed", conv.language))}
        payload = {"mode": "prepaid"}
        conv.pending_action_json = json.dumps({"action": "payment-mode", "awaiting_confirm": True, "payload": payload})
        conv.status = "pending_confirmation"
        db.commit()
        return {"messages": _add_bot_reply(db, conv, render_reply("confirm_prepaid", conv.language))}

    # 9. RTO / Cancel flow
    if turn.intent == "rto":
        payload = {"reason": str(turn.entities.get("reason") or "customer_requested_rto")}
        conv.pending_action_json = json.dumps({"action": "rto", "awaiting_confirm": True, "payload": payload})
        conv.status = "pending_confirmation"
        db.commit()
        return {"messages": _add_bot_reply(db, conv, render_reply("confirm_rto", conv.language))}

    return {"messages": _add_bot_reply(db, conv, render_reply("clarify", conv.language))}


def send_polite_reminder(db: Session, conversation_id: str) -> dict[str, Any]:
    """Send at most 1 polite reminder on no-reply (M3)."""
    conv = db.get(Conversation, conversation_id)
    if not conv:
        raise KeyError("Conversation not found")
    brand_cfg = _get_brand_config(db, conv.brand)
    if conv.opted_out or conv.human_takeover or conv.status in ("resolved", "opted_out", "closed"):
        return {"sent": False, "reason": "conversation_inactive_or_opted_out"}
    if conv.reminder_sent or brand_cfg.max_reminders < 1:
        return {"sent": False, "reason": "reminder_limit_reached"}

    reply = render_reply("reminder", conv.language, brand=conv.brand, awb=conv.awb)
    conv.reminder_sent = True
    db.commit()
    msgs = _add_bot_reply(db, conv, reply, event_type="reminder_sent")
    return {"sent": True, "messages": msgs}


def compute_ops_metrics(db: Session, tenant_hash: str | None = None) -> dict[str, Any]:
    """
    M5 Data Integrity: Compute real-time Ops metrics using SQL window functions
    (ROW_NUMBER() OVER (PARTITION BY awb ORDER BY created_at DESC, id DESC))
    so duplicate NDR events NEVER double-count shipments or inflate rescued %.
    """
    where_clause = "WHERE ne.tenant_hash = :tenant_hash" if tenant_hash else ""
    params = {"tenant_hash": tenant_hash} if tenant_hash else {}

    query = sql_text(f"""
        WITH ranked_ndrs AS (
            SELECT
                ne.awb,
                ne.tenant_hash,
                ne.reason_code,
                ne.language,
                ne.brand,
                ne.status AS ndr_status,
                ne.outcome AS ndr_outcome,
                ne.created_at AS latest_event_at,
                ne.resolved_at AS ndr_resolved_at,
                ROW_NUMBER() OVER (
                    PARTITION BY ne.tenant_hash, ne.awb
                    ORDER BY ne.created_at DESC, ne.id DESC
                ) AS rn
            FROM ndr_events ne
            {where_clause}
        ),
        first_ndr AS (
            SELECT
                tenant_hash,
                awb,
                MIN(created_at) AS first_created_at
            FROM ndr_events
            GROUP BY tenant_hash, awb
        ),
        outbound_counts AS (
            SELECT
                c.tenant_hash,
                c.awb,
                COUNT(m.id) AS outbound_msgs
            FROM conversations c
            LEFT JOIN messages m
                ON m.conversation_id = c.id
                AND m.sender IN ('bot', 'operator')
            GROUP BY c.tenant_hash, c.awb
        )
        SELECT
            r.awb,
            r.reason_code,
            r.language,
            r.brand,
            COALESCE(c.status, r.ndr_status) AS effective_status,
            COALESCE(c.outcome, r.ndr_outcome) AS effective_outcome,
            COALESCE(o.outbound_msgs, 0) AS outbound_msgs,
            f.first_created_at,
            COALESCE(c.resolved_at, r.ndr_resolved_at) AS effective_resolved_at
        FROM ranked_ndrs r
        LEFT JOIN first_ndr f
            ON f.tenant_hash = r.tenant_hash AND f.awb = r.awb
        LEFT JOIN conversations c
            ON c.tenant_hash = r.tenant_hash AND c.awb = r.awb
        LEFT JOIN outbound_counts o
            ON o.tenant_hash = r.tenant_hash AND o.awb = r.awb
        WHERE r.rn = 1
    """)

    rows = db.execute(query, params).mappings().all()
    total = len(rows)
    contacted = 0
    resolved = 0
    rescued = 0
    rto_count = 0
    opted_out = 0
    resolve_durations: list[float] = []
    by_reason: dict[str, dict[str, int]] = {}
    by_language: dict[str, dict[str, int]] = {}

    for r in rows:
        if r["outbound_msgs"] > 0:
            contacted += 1
        outcome = r["effective_outcome"]
        status = r["effective_status"]
        is_resolved = status in ("resolved", "opted_out", "closed") or outcome is not None
        is_rescued = outcome in ("reattempt", "address_updated", "prepaid")
        if is_resolved:
            resolved += 1
        if is_rescued:
            rescued += 1
        if outcome == "rto":
            rto_count += 1
        if outcome == "opted_out":
            opted_out += 1

        rc = r["reason_code"]
        by_reason.setdefault(rc, {"total": 0, "rescued": 0})
        by_reason[rc]["total"] += 1
        if is_rescued:
            by_reason[rc]["rescued"] += 1

        lang = r["language"]
        by_language.setdefault(lang, {"total": 0, "rescued": 0})
        by_language[lang]["total"] += 1
        if is_rescued:
            by_language[lang]["rescued"] += 1

        if r["effective_resolved_at"] and r["first_created_at"]:
            t_start = r["first_created_at"]
            t_end = r["effective_resolved_at"]
            if isinstance(t_start, str):
                t_start = dt.datetime.fromisoformat(t_start)
            if isinstance(t_end, str):
                t_end = dt.datetime.fromisoformat(t_end)
            diff = (t_end - t_start).total_seconds()
            if diff >= 0:
                resolve_durations.append(diff)

    rescued_pct = round((rescued / total) * 100.0, 1) if total else 0.0
    median_sec = round(statistics.median(resolve_durations), 1) if resolve_durations else 0.0

    return {
        "total_shipments": total,
        "contacted": contacted,
        "resolved": resolved,
        "rescued": rescued,
        "rto": rto_count,
        "opted_out": opted_out,
        "rescued_pct": rescued_pct,
        "estimated_savings_inr_low": rescued * 150,
        "estimated_savings_inr_high": rescued * 200,
        "estimated_savings_inr": rescued * 175,
        "median_time_to_resolve_sec": median_sec,
        "by_reason": by_reason,
        "by_language": by_language,
    }


def sync_live_ndrs(
    db: Session, tms_client: TMSClient, api_key: str, limit: int = 20
) -> dict[str, int]:
    """Fetch open NDRs from live TMS and create/resume conversations idempotently."""
    items = tms_client.list_ndrs(api_key=api_key, status="open", per_page=min(limit, 50), max_items=limit)
    subset = items[:limit]
    tenant_hash = hash_tenant(api_key)
    synced = 0
    skipped = 0
    for ndr in subset:
        awb = ndr.get("awb")
        if not awb:
            skipped += 1
            continue
        exists = (
            db.query(Conversation)
            .filter(Conversation.tenant_hash == tenant_hash, Conversation.awb == awb)
            .first()
        )
        if exists:
            skipped += 1
            continue
        start_or_resume_conversation(
            db=db,
            tms_client=tms_client,
            awb=awb,
            tms_api_key=api_key,
            demo_metadata=ndr,
        )
        synced += 1
    return {"total_fetched": len(subset), "synced": synced, "skipped": skipped}
