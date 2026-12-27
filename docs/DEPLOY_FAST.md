# Fast Deployment Guide (Firebase Spark Kept Free, Excluding Render)

Firebase's **Spark** plan supports static **Firebase Hosting** (`frontend/`) at $0, but cannot deploy Python Cloud Functions (`main.py`), which require the **Blaze** plan.

`backend/main.py` serves the full WhatsApp Simulator & Ops Console UI (`/`), all Round 2 Eval Hook endpoints (`/api/eval/conversations`, `/api/eval/conversations/{id}/messages`), `/health`, and the in-process async worker (`background_worker_loop`) from a **single HTTPS URL**.

## Option 1 (Fastest $0 / No Credit Card): Hugging Face Spaces
Hugging Face builds the included `Dockerfile` in the cloud (no local Docker needed) and gives you a direct HTTPS URL (`https://<username>-<space-name>.hf.space`) with a 48-hour sleep window on Free CPU Basic.

1. Create a new **Space** on [huggingface.co/spaces](https://huggingface.co/spaces) → choose **Docker** (Blank) → **CPU basic (Free)** → Public.
2. Upload/push the project files (including `Dockerfile`, `requirements.txt`, `backend/`, `frontend/`, `main.py` — never `.env`).
3. In Space **Settings → Variables and secrets**, add secrets:
   - `DATABASE_URL`: your Supabase Postgres Session Pooler URL (recommended for persistence across rebuilds)
   - `GEMINI_API_KEY`: your Google AI Studio key
   - `TMS_DEFAULT_API_KEY`: your Dellivery TMS sandbox key
4. Wait ~2 minutes for the build, verify `GET https://<username>-<space-name>.hf.space/health` returns `{"ok": true, "eval_mode": true}`, and submit that URL.

## Option 2 (Fastest Direct GitHub Deploy via Procfile): Railway or Koyeb
Both auto-detect `requirements.txt` and `Procfile` (`web: uvicorn backend.main:app --host 0.0.0.0 --port ${PORT:-8080}`) directly from your GitHub repo:
- **Railway**: Connect GitHub repo → add `DATABASE_URL`, `GEMINI_API_KEY`, `TMS_DEFAULT_API_KEY`, `EVAL_MODE=true` → Generate Domain. Uses a $5 trial credit (30 days), then $5/month Hobby plan.
- **Koyeb**: Connect GitHub repo → Python buildpack uses `Procfile` → add the same env vars → Deploy. Free tier includes 1 web service (may require card verification).

## Optional: Also Host the Frontend on Firebase Hosting (Spark, $0)
If you want a `.web.app` UI URL while keeping Firebase on Spark:
1. Edit `frontend/config.js` and set:
   ```js
   window.DELLIVERY_API_BASE = "https://<your-backend-host>";
   ```
2. In PowerShell from the repo root:
   ```powershell
   firebase login
   firebase use --add
   firebase deploy --only hosting
   ```
3. Automated Round 2 Eval Hooks (`POST /api/eval/conversations`) must still target your backend URL, because Firebase Spark Hosting serves static files only.
