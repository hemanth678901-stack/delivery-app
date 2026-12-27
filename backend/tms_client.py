"""Resilient Dellivery TMS Sandbox client with token-bucket rate limiting, retries, and idempotent writes."""
from __future__ import annotations

import datetime as dt
import email.utils
import hashlib
import json
import logging
import random
import threading
import time
from typing import Any

import httpx
from sqlalchemy.orm import Session

from backend.config import get_settings
from backend.models import WriteIntent
from backend.pii import scrub_pii

logger = logging.getLogger(__name__)
USER_AGENT = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"


def make_idempotency_key(awb: str, action: str, payload: dict[str, Any]) -> str:
    """Deterministic SHA-256 idempotency key from canonical AWB + action + normalized payload."""
    canonical_payload = json.dumps(payload or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    raw = f"{awb.strip().upper()}|{action.strip().lower()}|{canonical_payload}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_retry_after(header_val: str | None, default_seconds: float = 2.0) -> float:
    """Parse HTTP Retry-After header (supports both integer/float seconds and HTTP-date)."""
    if not header_val:
        return default_seconds
    val = header_val.strip()
    try:
        return max(0.0, float(val))
    except ValueError:
        pass
    try:
        parsed_dt = email.utils.parsedate_to_datetime(val)
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=dt.timezone.utc)
        delta = (parsed_dt - dt.datetime.now(dt.timezone.utc)).total_seconds()
        return max(0.0, delta)
    except Exception:
        return default_seconds


class TokenBucket:
    """Thread-safe token bucket per API key to stay safely under 30 req/min (<25 req/min)."""

    def __init__(self, rate_per_minute: float = 24.0, capacity: float = 8.0) -> None:
        self.rate_per_sec = rate_per_minute / 60.0
        self.capacity = capacity
        self.tokens = capacity
        self.last_refill = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, sleep_fn=time.sleep) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self.last_refill
                self.tokens = min(self.capacity, self.tokens + elapsed * self.rate_per_sec)
                self.last_refill = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return
                wait_time = (1.0 - self.tokens) / self.rate_per_sec
            sleep_fn(wait_time)


class TMSClientError(Exception):
    def __init__(self, message: str, status_code: int | None = None, body: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class TMSClient:
    """Production TMS HTTP client with rate limiting, retries, pagination, and crash-safe idempotency."""

    _buckets_lock = threading.Lock()
    _buckets: dict[str, TokenBucket] = {}

    def __init__(
        self,
        base_url: str | None = None,
        http_client: httpx.Client | None = None,
        max_retries: int = 4,
        base_backoff: float = 0.4,
        rate_per_minute: float = 24.0,
        sleep_fn=time.sleep,
    ) -> None:
        self.base_url = (base_url or get_settings().tms_base_url).rstrip("/")
        self._client = http_client or httpx.Client(timeout=20.0)
        self._owns_client = http_client is None
        self.max_retries = max_retries
        self.base_backoff = base_backoff
        self.rate_per_minute = rate_per_minute
        self.sleep_fn = sleep_fn

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _get_bucket(self, api_key: str) -> TokenBucket:
        key_hash = hashlib.sha256((api_key or "anon").encode("utf-8")).hexdigest()[:16]
        with self._buckets_lock:
            bucket = self._buckets.get(key_hash)
            if bucket is None:
                bucket = TokenBucket(rate_per_minute=self.rate_per_minute)
                self._buckets[key_hash] = bucket
            return bucket

    def _request(
        self,
        method: str,
        path: str,
        api_key: str | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        headers = {"User-Agent": USER_AGENT}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        bucket = self._get_bucket(api_key or "anon")
        last_error: Exception | None = None

        for attempt in range(1, self.max_retries + 2):
            bucket.acquire(sleep_fn=self.sleep_fn)
            try:
                resp = self._client.request(
                    method,
                    f"{self.base_url}{path}",
                    headers=headers,
                    params=params,
                    json=json_body,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt <= self.max_retries:
                    delay = self.base_backoff * (2 ** (attempt - 1)) + random.uniform(0.05, 0.25)
                    logger.warning("TMS network error on %s %s (attempt %d): %s", method, path, attempt, type(exc).__name__)
                    self.sleep_fn(delay)
                    continue
                raise TMSClientError(f"Network error calling {method} {path}: {exc}") from exc

            if resp.status_code == 429:
                retry_after = parse_retry_after(resp.headers.get("Retry-After"), default_seconds=2.0)
                if attempt <= self.max_retries:
                    logger.warning("TMS 429 on %s %s; sleeping %.2fs", method, path, retry_after)
                    self.sleep_fn(retry_after)
                    continue
                raise TMSClientError(f"Rate limited (429) on {method} {path}", status_code=429, body=resp.text)

            if resp.status_code >= 500:
                last_error = TMSClientError(
                    f"TMS {resp.status_code} on {method} {path}", status_code=resp.status_code, body=resp.text
                )
                if attempt <= self.max_retries:
                    delay = self.base_backoff * (2 ** (attempt - 1)) + random.uniform(0.05, 0.25)
                    logger.warning("TMS %d on %s %s (attempt %d); retrying in %.2fs", resp.status_code, method, path, attempt, delay)
                    self.sleep_fn(delay)
                    continue
                raise last_error

            if resp.status_code >= 400:
                raise TMSClientError(
                    f"TMS {resp.status_code} on {method} {path}: {scrub_pii(resp.text[:300])}",
                    status_code=resp.status_code,
                    body=resp.text,
                )

            if not resp.text.strip():
                return {"ok": True}
            try:
                return resp.json()
            except ValueError:
                return {"raw": resp.text}

        if last_error:
            raise last_error
        raise TMSClientError(f"Failed request {method} {path}")

    # ---------- Read & Sandbox Endpoints ----------

    def create_sandbox_tenant(self, name: str) -> dict[str, Any]:
        return self._request("POST", "/v1/sandbox/tenants", json_body={"name": name})

    def create_sandbox_ndr(
        self, api_key: str, reason_code: str, language: str, customer_name: str
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/sandbox/ndr",
            api_key=api_key,
            json_body={
                "reason_code": reason_code,
                "language": language,
                "customer_name": customer_name,
            },
        )

    def list_ndrs(
        self, api_key: str, status: str | None = "open", awb: str | None = None, per_page: int = 50, max_items: int | None = None
    ) -> list[dict[str, Any]]:
        """Fetch all paginated NDR records until next_page is null."""
        all_items: list[dict[str, Any]] = []
        page = 1
        while True:
            params: dict[str, Any] = {"page": page, "per_page": per_page}
            if status:
                params["status"] = status
            if awb:
                params["awb"] = awb
            data = self._request("GET", "/v1/ndr", api_key=api_key, params=params)
            items = data.get("items") or data.get("data") or data.get("ndrs") or data.get("events") or []
            if isinstance(items, list):
                all_items.extend(items)
            next_page = data.get("next_page")
            if not next_page or awb or (max_items is not None and len(all_items) >= max_items):
                break
            page = int(next_page) if isinstance(next_page, (int, str)) and str(next_page).isdigit() else page + 1
        return all_items

    def get_shipment(self, api_key: str, awb: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/shipments/{awb}", api_key=api_key)

    def check_pincode(self, api_key: str, pincode: str) -> dict[str, Any]:
        """Live serviceability check; fail-closed if 404 or unserviceable."""
        try:
            data = self._request("GET", f"/v1/pincodes/{pincode}", api_key=api_key)
        except TMSClientError as exc:
            if exc.status_code == 404:
                return {"pincode": pincode, "serviceable": False, "reason": "not_found"}
            raise
        serviceable = data.get("serviceable")
        if serviceable is None:
            serviceable = data.get("is_serviceable")
        if serviceable is None:
            serviceable = bool(data.get("delivery_available", False))
        return {
            "pincode": pincode,
            "serviceable": bool(serviceable),
            "city": data.get("city"),
            "state": data.get("state"),
            "raw": data,
        }

    def register_webhook(self, api_key: str, url: str) -> dict[str, Any]:
        return self._request("POST", "/v1/webhooks", api_key=api_key, json_body={"url": url})

    # ---------- Crash-Safe Idempotent Writes ----------

    def _reconcile_shipment(
        self, api_key: str, awb: str, action: str, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        """
        Inspect GET /v1/shipments/{awb} after an uncertain 5xx/dropped-response write
        to check whether the write already succeeded on the TMS side.
        """
        try:
            shipment = self.get_shipment(api_key, awb)
        except Exception:
            return None

        blob = json.dumps(shipment, sort_keys=True).lower()
        status_str = str(shipment.get("status") or shipment.get("shipment", {}).get("status") or "").lower()

        if action == "reattempt":
            target_date = str(payload.get("date", "")).lower()
            target_slot = str(payload.get("slot", "")).lower()
            if target_date and target_date in blob and (not target_slot or target_slot in blob):
                return {"reconciled": True, "shipment": shipment}
        elif action == "address":
            target_pin = str(payload.get("pincode", "")).lower()
            target_line1 = str(payload.get("line1", "")).lower()
            if target_pin and target_pin in blob and (not target_line1 or target_line1[:12] in blob):
                return {"reconciled": True, "shipment": shipment}
        elif action == "payment-mode":
            if "prepaid" in blob:
                return {"reconciled": True, "shipment": shipment}
        elif action == "rto":
            if "rto" in status_str or '"rto"' in blob:
                return {"reconciled": True, "shipment": shipment}
        elif action == "opt-out":
            if shipment.get("opted_out") is True or '"opted_out": true' in blob or '"event": "opt_out"' in blob:
                return {"reconciled": True, "shipment": shipment}
        return None

    def execute_idempotent_write(
        self,
        db: Session,
        tenant_hash: str,
        api_key: str,
        awb: str,
        action: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Persist write intent with deterministic SHA-256 Idempotency-Key before calling TMS.
        Reuses exact same key on retry and reconciles via GET /v1/shipments/{awb} if dropped.
        """
        action_paths = {
            "reattempt": f"/v1/shipments/{awb}/reattempt",
            "address": f"/v1/shipments/{awb}/address",
            "payment-mode": f"/v1/shipments/{awb}/payment-mode",
            "rto": f"/v1/shipments/{awb}/rto",
            "opt-out": f"/v1/shipments/{awb}/opt-out",
        }
        if action not in action_paths:
            raise ValueError(f"Unsupported TMS write action: {action}")

        idem_key = make_idempotency_key(awb, action, payload)
        intent = db.query(WriteIntent).filter(WriteIntent.idempotency_key == idem_key).first()

        if intent and intent.status == "succeeded":
            return {
                "idempotency_key": idem_key,
                "deduplicated": True,
                "response": json.loads(intent.response_json or "{}"),
            }

        if not intent:
            intent = WriteIntent(
                idempotency_key=idem_key,
                tenant_hash=tenant_hash,
                awb=awb,
                action=action,
                payload_json=json.dumps(payload, sort_keys=True),
                status="pending",
                attempts=0,
            )
            db.add(intent)
            db.commit()

        intent.attempts += 1
        db.commit()

        try:
            resp = self._request(
                "POST",
                action_paths[action],
                api_key=api_key,
                json_body=payload,
                idempotency_key=idem_key,
            )
            intent.status = "succeeded"
            intent.response_json = json.dumps(resp)
            intent.last_error = None
            db.commit()
            return {"idempotency_key": idem_key, "deduplicated": False, "response": resp}
        except TMSClientError as exc:
            # Uncertain outcome on 5xx / timeout -> reconcile against live shipment state
            if exc.status_code is None or exc.status_code >= 500:
                reconciled = self._reconcile_shipment(api_key, awb, action, payload)
                if reconciled:
                    intent.status = "succeeded"
                    intent.response_json = json.dumps(reconciled)
                    intent.last_error = f"Reconciled after error: {exc}"
                    db.commit()
                    return {"idempotency_key": idem_key, "reconciled": True, "response": reconciled}

            intent.status = "failed"
            intent.last_error = scrub_pii(str(exc))[:500]
            db.commit()
            raise
