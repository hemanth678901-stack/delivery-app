"""Live probe script for the Dellivery TMS Sandbox API."""
from __future__ import annotations

import json
import time
import uuid
import httpx

BASE_URL = "https://d2fx6o52qv8n2b.cloudfront.net"
USER_AGENT = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"


def request_with_retry(client: httpx.Client, method: str, path: str, **kwargs) -> httpx.Response:
    headers = dict(kwargs.pop("headers", {}))
    headers["User-Agent"] = USER_AGENT
    last_exc = None
    for attempt in range(1, 7):
        try:
            resp = client.request(method, f"{BASE_URL}{path}", headers=headers, **kwargs)
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After", "2"))
                print(f"  [429] sleeping {retry_after}s...")
                time.sleep(retry_after)
                continue
            if resp.status_code >= 500:
                delay = min(0.5 * (2 ** (attempt - 1)), 8.0)
                print(f"  [{resp.status_code}] retry {attempt} in {delay:.1f}s...")
                time.sleep(delay)
                continue
            return resp
        except Exception as exc:
            last_exc = exc
            time.sleep(0.5 * attempt)
    if last_exc:
        raise last_exc
    return resp


def main() -> None:
    with httpx.Client(timeout=20.0) as client:
        print("=== 1. POST /v1/sandbox/tenants ===")
        r = request_with_retry(client, "POST", "/v1/sandbox/tenants", json={"name": "dellivery-ndr-probe"})
        print("Status:", r.status_code)
        tenant_data = r.json()
        print(json.dumps(tenant_data, indent=2))

        api_key = (
            tenant_data.get("api_key")
            or tenant_data.get("key")
            or tenant_data.get("token")
            or tenant_data.get("data", {}).get("api_key")
        )
        if not api_key:
            print("Could not extract api_key!")
            return
        auth = {"Authorization": f"Bearer {api_key}"}

        print("\n=== 2. GET /v1/ndr?status=open&page=1&per_page=50 (initial) ===")
        r = request_with_retry(client, "GET", "/v1/ndr?status=open&page=1&per_page=50", headers=auth)
        print("Status:", r.status_code)
        ndr_list = r.json()
        print(json.dumps(ndr_list, indent=2)[:2500])

        print("\n=== 3. POST /v1/sandbox/ndr ===")
        r = request_with_retry(
            client,
            "POST",
            "/v1/sandbox/ndr",
            headers=auth,
            json={"reason_code": "CUSTOMER_UNREACHABLE", "language": "hinglish", "customer_name": "Test Customer"},
        )
        print("Status:", r.status_code)
        print(r.text[:1500])
        created_ndr = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}

        # Extract an AWB from either created_ndr or ndr_list
        awb = created_ndr.get("awb") or created_ndr.get("shipment", {}).get("awb")
        if not awb:
            items = ndr_list.get("items") or ndr_list.get("data") or ndr_list.get("ndrs") or []
            if items:
                awb = items[0].get("awb")

        if awb:
            print(f"\n=== 4. GET /v1/shipments/{awb} ===")
            r = request_with_retry(client, "GET", f"/v1/shipments/{awb}", headers=auth)
            print("Status:", r.status_code)
            print(json.dumps(r.json(), indent=2)[:2500])

            print(f"\n=== 5. GET /v1/ndr?awb={awb} ===")
            r = request_with_retry(client, "GET", f"/v1/ndr?awb={awb}", headers=auth)
            print("Status:", r.status_code)
            print(json.dumps(r.json(), indent=2)[:1500])

        print("\n=== 6. GET /v1/pincodes/560001 ===")
        r = request_with_retry(client, "GET", "/v1/pincodes/560001", headers=auth)
        print("Status:", r.status_code)
        print(r.text[:1000])

        print("\n=== 7. GET /v1/pincodes/999999 ===")
        r = request_with_retry(client, "GET", "/v1/pincodes/999999", headers=auth)
        print("Status:", r.status_code)
        print(r.text[:1000])

        # Also check invalid reason_code to see if API returns allowed enum values
        print("\n=== 8. POST /v1/sandbox/ndr (invalid reason_code check) ===")
        r = request_with_retry(
            client,
            "POST",
            "/v1/sandbox/ndr",
            headers=auth,
            json={"reason_code": "INVALID_PROBE", "language": "en", "customer_name": "Probe"},
        )
        print("Status:", r.status_code)
        print(r.text[:1000])


if __name__ == "__main__":
    main()
