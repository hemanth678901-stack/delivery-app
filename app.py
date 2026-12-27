"""Vercel & ASGI production entrypoint for Dellivery NDR Rescue."""
from __future__ import annotations

import os

# Disable infinite background loop inside serverless invocations;
# trigger worker cycles on demand via POST /api/ops/worker/run-once.
os.environ.setdefault("DISABLE_BACKGROUND_WORKER", "true")

from backend.main import app  # noqa: E402, F401
