# StreamCut

Single-column automated clipping app. FastAPI + ffmpeg, local Whisper captions, no third-party AI APIs.
Frontend is one file: `app/static/index.html` (Tailwind CDN + vanilla JS, no build step).

## Run
```bash
pip install -r requirements.txt     # needs ffmpeg installed
uvicorn app.main:app --reload
```
Open http://localhost:8000 (`#/app` is the dashboard).

## How it maps to `clipper.py` (unmodified)
- `POST /api/clip-job` takes a `username` (Twitch name, stream link, past-video link) or a `file`. Empty or invalid input returns a 400 with a clear message.
- Live Twitch: `clipper.monitor_capture` (chat spikes) + streamlink recording. YouTube/Kick live: audio-loudness spikes via `app/live.py`.
- Uploads and past videos: `app/jobs.py` pipeline using `SpikeDetector`, `ClipWriter` (subclassed as `JobClipWriter`).
- Clips: `GET /api/jobs/{id}`, `/download` (zip), `/clips/{name}`; `POST /api/jobs/{id}/stop`.
- Clipping package: 50 slots at $22 per slot, shown on the page. `SLOTS_TAKEN` (env) sets how many are sold, so the page shows remaining / 50. Display only: nothing charges for or enforces slots.

## Premade packs
Put real clips (mp4/mov/webm/mkv) in `premade_packs/starter_pack_20/`, `intermediate_pack_48/`, `expert_pack_100/`.
A pack is only purchasable once its folder holds the advertised count (`PACKS_ALLOW_PARTIAL=1` overrides). Locked previews are blurred thumbnails; files and zip are served only after unlock.
Set `PACKS_DIR` to use another location (e.g. a mounted volume).

## Accounts, plans and credits (Whop)
Every browser gets an anonymous account (signed `sc_uid` cookie). Adding an email links Whop purchases to it. Plans: `free`, `pro`, `agency`. One clip costs one credit.
- Free: 5 credits, uploads and past-video links, 3 clips per job, 30-minute videos. Pro and Agency add live-stream monitoring, bigger jobs and monthly credits. Credit packs add credits.
- `POST /api/clip-job` enforces this: no credits or a live link on Free returns 402, the clip count is capped to the plan and the balance, and each finished clip spends a credit. A live session stops by itself at zero.
- Buy buttons send people to `WHOP_CHECKOUT_URL_*` with `?email=` added. `POST /webhook/whop` verifies the Whop signature (`WHOP_WEBHOOK_SECRET`) and handles `membership.went_valid` (upgrade + monthly credits), `membership.went_invalid` (back to Free) and `payment.succeeded` (credit packs, premade packs, renewal credits). See `.env.example` and `DEPLOY.md`.
- Accounts are stored in SQLite under `DATA_DIR`. There are no passwords: whoever has the browser cookie has the account, and an email can be linked to only one account.

## Policies
Privacy Policy and Final-Sale / No-Refund Policy are modals (also `/privacy`, `/final-sale`). They are draft text: get legal review. Set `SUPPORT_EMAIL` to show a contact address.

## Env vars
`WHOP_*` (see `.env.example`), `FREE_CREDITS`, `PRO_MONTHLY_CREDITS`, `AGENCY_MONTHLY_CREDITS`, `SLOTS_TAKEN`, `ACCESS_CODE`, `DATA_DIR`, `JOB_TTL_HOURS`(6), `MAX_UPLOAD_MB`(500), `MAX_VIDEO_MINUTES`(240), `MAX_QUEUED_JOBS`(5), `MAX_LIVE_HOURS`(4), `MAX_LIVE_JOBS`(2), `MAX_RECORDING_MB`(6000), `LIVE_QUALITY`, `TWITCH_IRC_USERNAME`/`TWITCH_IRC_TOKEN`, `SECRET_KEY`, `PUBLIC_BASE_URL`, `PACKS_DIR`, `PACKS_ALLOW_PARTIAL`, `SUPPORT_EMAIL`.

## Limits
Single worker, in-memory job state, ephemeral disk. No rate limiting. See `DEPLOY.md`.
