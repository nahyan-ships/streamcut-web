# StreamCut: run locally and deploy

## Run locally
```bash
# 1. install ffmpeg (needed for cutting + captions)
#    macOS:   brew install ffmpeg
#    Ubuntu:  sudo apt install ffmpeg fonts-liberation
#    Windows: winget install ffmpeg

# 2. from the project folder
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 3. start
uvicorn app.main:app --reload --port 8000
# open http://localhost:8000
```
Optional env vars: `ACCESS_CODE`, `MAX_UPLOAD_MB` (500), `MAX_VIDEO_MINUTES` (240), `JOB_TTL_HOURS` (6), `MAX_QUEUED_JOBS` (5), `DATA_DIR`.

## Push to GitHub
```bash
git init && git add . && git commit -m "StreamCut"
git branch -M main
git remote add origin https://github.com/YOU/streamcut.git
git push -u origin main
```

## Deploy on Render
1. Dashboard -> New -> Blueprint -> pick the repo (it reads `render.yaml`), or New -> Web Service -> Runtime: Docker.
2. Pick a plan with at least 1-2 GB RAM (Starter or higher). The free 512 MB tier is too small for the `small` caption model.
3. Set `ACCESS_CODE` in Environment so strangers can't use your CPU.
4. Deploy. Health check is `/healthz`.

## Deploy on Railway
```bash
npm i -g @railway/cli
railway login
railway init
railway up
```
Or in the dashboard: New Project -> Deploy from GitHub repo (it uses the Dockerfile and `railway.json`). Add `ACCESS_CODE` under Variables, then Settings -> Networking -> Generate Domain.

## Notes
- Run a single worker: job state is in memory.
- Disk is ephemeral; results are deleted after `JOB_TTL_HOURS`.
- Build-time `ARG WHISPER_PRELOAD=base` pre-downloads a caption model; use `--build-arg WHISPER_PRELOAD=` to skip.

## Production checklist
- Set `SECRET_KEY` (random), `WHOP_WEBHOOK_SECRET`, the `WHOP_CHECKOUT_URL_*` and `WHOP_IDS_*` values (see `.env.example`), `PUBLIC_BASE_URL` (your https URL), `SUPPORT_EMAIL`.
- Add pack clips: commit them into `premade_packs/` (small packs) or mount a persistent volume and set `PACKS_DIR` to it.
- Run a single worker. Disk is ephemeral unless you mount a volume.
- Have the Privacy and Final-Sale policy text reviewed.

## Troubleshooting 502 / Bad Gateway
- **From the host (the page itself returns 502):** the app is not answering. Check the logs for a crash or "Killed" (out of memory). Use at least 2 GB RAM (Render `standard`), because the caption model plus ffmpeg do not fit in 512 MB. Make sure the service listens on `$PORT` (the Dockerfile does) and `/healthz` returns 200.
- **From the app:** checkout buttons only redirect to your Whop links, so a 502 there means the app itself is down. For webhooks, check the log line `Whop webhook <event>: <result>`; Whop retries on 5xx.

## Whop setup
1. In Whop, create products for Pro, Agency (optional), a credit pack and the premade packs. Copy each checkout link into `WHOP_CHECKOUT_URL_*` and each product or plan id into the matching `WHOP_IDS_*`.
2. Developer dashboard > Webhooks: URL `https://YOUR-DOMAIN/webhook/whop`, events `membership.went_valid`, `membership.went_invalid`, `payment.succeeded`. Put the signing secret (`ws_...`) in `WHOP_WEBHOOK_SECRET`.
3. In each Whop product set the redirect after purchase to `https://YOUR-DOMAIN/?paid=1` so buyers return to the app and see their account update.
4. Mount a persistent volume and set `DATA_DIR` to it. Accounts live in `streamcut.db` there.
