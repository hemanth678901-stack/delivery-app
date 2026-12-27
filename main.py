"""Firebase Cloud Functions (2nd Gen) entrypoint wrapping the FastAPI app + scheduled async worker."""
from __future__ import annotations

import os

# Disable in-process infinite loop inside serverless Cloud Functions;
# scheduled function `ndr_worker_tick` handles async write retries & auto-reminders every 5 minutes.
os.environ.setdefault("DISABLE_BACKGROUND_WORKER", "true")

from a2wsgi import ASGIMiddleware
from firebase_functions import https_fn, options, scheduler_fn
from werkzeug.wrappers import Response

from backend.main import app as fastapi_app
from backend.worker import run_worker_cycle

_wsgi_app = ASGIMiddleware(fastapi_app)


@https_fn.on_request(
    region="us-central1",
    memory=options.MemoryOption.MB_512,
    timeout_sec=60,
    max_instances=3,
)
def api(req: https_fn.Request) -> https_fn.Response:
    """Serve all FastAPI /api/** and /health routes via Firebase Hosting rewrites."""
    return Response.from_app(_wsgi_app, req.environ)


@scheduler_fn.on_schedule(
    schedule="every 5 minutes",
    region="us-central1",
    memory=options.MemoryOption.MB_256,
    timeout_sec=60,
)
def ndr_worker_tick(_event: scheduler_fn.ScheduledEvent) -> None:
    """Drain queued TMS write retries and send 1-time auto-reminders on inactive NDRs."""
    inactivity = int(os.getenv("REMINDER_DELAY_MINUTES", "240"))
    run_worker_cycle(
        fastapi_app.state.SessionLocal,
        fastapi_app.state.tms_client,
        inactivity_minutes=inactivity,
    )
