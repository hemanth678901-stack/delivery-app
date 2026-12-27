"""Evaluation harness (G1): runs across 300 NDR conversations and reports accuracy + ₹/rescued shipment."""
from __future__ import annotations

import argparse
import datetime as dt
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from backend.db import create_session_factory
from backend.eval.synthetic_dataset import generate_300_benchmark
from backend.models import Conversation
from backend.service import handle_customer_message, start_or_resume_conversation
from backend.tms_client import TMSClient

# Gemini 2.5 Flash pricing (USD per 1M tokens) converted at ₹85/USD
INPUT_INR_PER_1M = 0.15 * 85.0
OUTPUT_INR_PER_1M = 0.60 * 85.0


def load_dataset(path: str | None) -> tuple[list[dict[str, Any]], str]:
    if path and Path(path).exists():
        rows = []
        with open(path, "r", encoding="utf-8") as fh:
            for idx, line in enumerate(fh, start=1):
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                turns = obj.get("turns") or [
                    m.get("text", "")
                    for m in obj.get("messages", [])
                    if m.get("sender") in ("customer", "user")
                ]
                rows.append(
                    {
                        "id": obj.get("id", f"row_{idx}"),
                        "awb": obj.get("awb", f"PK{idx:05d}"),
                        "reason_code": obj.get("reason_code", "CUSTOMER_UNREACHABLE"),
                        "language": obj.get("language", "en"),
                        "customer_name": obj.get("customer_name", f"Customer {idx}"),
                        "turns": turns,
                        "expected_outcome": obj.get("expected_outcome") or obj.get("outcome"),
                        "reference_date": obj.get("reference_date", "2026-12-26"),
                    }
                )
        return rows, f"file:{path}"
    return generate_300_benchmark(), "synthetic_300_benchmark (pilot pack not present)"


def run_eval(dataset_path: str | None = None, use_gemini: bool = False) -> dict[str, Any]:
    cases, source_label = load_dataset(dataset_path)
    _, SessionLocal = create_session_factory("sqlite:///:memory:")
    tms = TMSClient()

    total = len(cases)
    correct = 0
    rescued = 0
    by_reason: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "correct": 0})
    by_language: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "correct": 0})
    failures: list[dict[str, Any]] = []
    total_input_tokens = 0
    total_output_tokens = 0

    with SessionLocal() as db:
        for case in cases:
            awb = case["awb"]
            ref_date = dt.date.fromisoformat(case.get("reference_date", "2026-12-26"))
            started = start_or_resume_conversation(
                db=db,
                tms_client=tms,
                awb=awb,
                tms_api_key="DEMO_LOCAL",
                demo_metadata={
                    "awb": awb,
                    "reason_code": case["reason_code"],
                    "language": case["language"],
                    "customer_name": case["customer_name"],
                    "brand": "Dellivery Partner",
                },
            )
            conv_id = started["conversation_id"]
            for turn_text in case["turns"]:
                handle_customer_message(
                    db=db,
                    tms_client=tms,
                    conversation_id=conv_id,
                    text=turn_text,
                    reference_date=ref_date,
                    gemini_api_key=None if use_gemini else "",
                )
                # Conservative token estimate per turn for cost projection when running offline
                if not use_gemini:
                    total_input_tokens += 220
                    total_output_tokens += 65

            conv = db.get(Conversation, conv_id)
            actual = conv.outcome if conv else None
            expected = case["expected_outcome"]
            is_ok = actual == expected
            if is_ok:
                correct += 1
            else:
                failures.append(
                    {
                        "id": case["id"],
                        "reason_code": case["reason_code"],
                        "language": case["language"],
                        "expected": expected,
                        "actual": actual,
                    }
                )
            if actual in ("reattempt", "address_updated", "prepaid"):
                rescued += 1

            by_reason[case["reason_code"]]["total"] += 1
            by_reason[case["reason_code"]]["correct"] += int(is_ok)
            by_language[case["language"]]["total"] += 1
            by_language[case["language"]]["correct"] += int(is_ok)

    est_total_inr = (total_input_tokens / 1_000_000) * INPUT_INR_PER_1M + (
        total_output_tokens / 1_000_000
    ) * OUTPUT_INR_PER_1M
    inr_per_rescued = round(est_total_inr / rescued, 4) if rescued else 0.0

    report = {
        "dataset_source": source_label,
        "mode": "gemini_live" if use_gemini else "deterministic_local",
        "total_conversations": total,
        "correct": correct,
        "accuracy_pct": round((correct / total) * 100.0, 2) if total else 0.0,
        "rescued_shipments": rescued,
        "estimated_inr_per_rescued_shipment": inr_per_rescued,
        "estimated_savings_per_rescued_inr": "150-200",
        "by_reason": {
            k: {**v, "accuracy_pct": round((v["correct"] / v["total"]) * 100.0, 2)}
            for k, v in sorted(by_reason.items())
        },
        "by_language": {
            k: {**v, "accuracy_pct": round((v["correct"] / v["total"]) * 100.0, 2)}
            for k, v in sorted(by_language.items())
        },
        "failure_count": len(failures),
        "sample_failures": failures[:10],
    }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Dellivery NDR Rescue evaluation harness.")
    parser.add_argument("--dataset", type=str, default=None, help="Path to sample_conversations.jsonl")
    parser.add_argument("--use-gemini", action="store_true", help="Call live Gemini API (requires GEMINI_API_KEY)")
    args = parser.parse_args()
    report = run_eval(dataset_path=args.dataset, use_gemini=args.use_gemini)
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
