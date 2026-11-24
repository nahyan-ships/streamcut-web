"""StreamCut: FastAPI app that turns live streams and uploaded videos into 9:16 clips, plus a premade clip store."""

import hmac
import json
import os
from pathlib import Path
import re

from fastapi import Cookie, FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from starlette.middleware.sessions import SessionMiddleware

from app import accounts, db, jobs, live, packs, whop

STATIC = Path(__file__).resolve().parent / "static"
ACCESS_CODE = os.environ.get("ACCESS_CODE", "").strip()
SECRET_KEY = os.environ.get("SECRET_KEY", "").strip() or "dev-secret-change-me"
CLIP_NAME = re.compile(r"clip_\d+\.mp4")
JOB_ID = re.compile(r"[0-9a-f]{32}")

app = FastAPI(title="StreamCut", docs_url=None, redoc_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    max_age=60 * 60 * 24 * 7,
    same_site="lax",
    https_only=False,
)
app.include_router(packs.router)
app.include_router(accounts.router)
app.include_router(whop.router)


@app.on_event("shutdown")
def shutdown():
    live.stop_all()  # never leave a recorder running


@app.on_event("startup")
def startup():
    (jobs.DATA_DIR / "jobs").mkdir(parents=True, exist_ok=True)
    jobs.start_cleanup()
    db.init()
    print(f"StreamCut started. Whop webhook secret set: {bool(os.environ.get('WHOP_WEBHOOK_SECRET'))}; "
          f"SECRET_KEY set: {bool(os.environ.get('SECRET_KEY'))}", flush=True)


def _check_code(code):
    if ACCESS_CODE and not hmac.compare_digest(code or "", ACCESS_CODE):
        raise HTTPException(401, "Wrong or missing access code.")


def _job(job_id):
    if not JOB_ID.fullmatch(job_id):
        raise HTTPException(404, "Job not found.")
    snap = jobs.snapshot(job_id)
    if snap is None:
        raise HTTPException(404, "Job not found. It may have expired.")
    return snap


@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC / "index.html").read_text(encoding="utf-8")


@app.get("/privacy", response_class=HTMLResponse)
@app.get("/final-sale", response_class=HTMLResponse)
def policy_pages():
    return (STATIC / "index.html").read_text(encoding="utf-8")  # the page opens the matching policy modal


@app.get("/favicon.png")
def favicon():
    return FileResponse(STATIC / "favicon.png", media_type="image/png")

@app.get("/logo.png")
def logo():
    return FileResponse(STATIC / "logo.png", media_type="image/png")


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/config")
def public_config():
    """Defaults for the settings form, read from config.json, plus server limits."""
    base = json.loads(jobs.BASE_CONFIG.read_text(encoding="utf-8-sig"))
    return {
        "defaults": {k: base[k] for k in ("clip_length", "pre_roll_seconds", "spike_multiplier", "cooldown_seconds", "whisper_model")},
        "whisper_choices": list(jobs.WHISPER_CHOICES),
        "max_upload_mb": jobs.MAX_UPLOAD_MB,
        "max_video_minutes": jobs.MAX_VIDEO_MINUTES,
        "live": {"max_hours": jobs.MAX_LIVE_HOURS, "platforms": ["twitch", "youtube", "kick"], "max_sessions": jobs.MAX_LIVE_JOBS},
        "needs_code": bool(ACCESS_CODE),
        "support_email": os.environ.get("SUPPORT_EMAIL", "").strip(),
        "slots": accounts.slots_info(),
    }


async def _save_upload(file, job_id):
    suffix = Path(file.filename).suffix.lower()
    if suffix not in jobs.ALLOWED_EXTENSIONS:
        raise jobs.JobError("Unsupported file type. Use " + ", ".join(sorted(jobs.ALLOWED_EXTENSIONS)))
    target = jobs.job_dir(job_id) / f"source{suffix}"
    written, limit = 0, jobs.MAX_UPLOAD_MB * 1024 * 1024
    with target.open("wb") as out:
        while chunk := await file.read(1024 * 1024):
            written += len(chunk)
            if written > limit:
                raise jobs.JobError(f"The file is larger than {jobs.MAX_UPLOAD_MB} MB.")
            out.write(chunk)
    if written == 0:
        raise jobs.JobError("That file is empty.")
    return target


@app.post("/api/clip-job")
async def clip_job(
    request: Request,
    response: Response,
    username: str = Form(""),
    file: UploadFile | None = File(None),
    clip_length: int | None = Form(None),
    pre_roll_seconds: int | None = Form(None),
    spike_multiplier: float | None = Form(None),
    cooldown_seconds: int | None = Form(None),
    max_clips: int = Form(20),
    whisper_model: str | None = Form(None),
    x_access_code: str | None = Header(None),
    sc_uid: str | None = Cookie(None),
):
    """The one entry point. A Twitch username or a YouTube / Twitch / Kick link starts watching a live stream;
    a link to a past video, or an uploaded file, is cut after the fact. Both use clipper.py to cut the clips."""
    _check_code(x_access_code)
    user = accounts.user_for(sc_uid, request, response)
    plan = db.PLANS.get(user["plan"], db.PLANS["free"])
    if user["credits"] <= 0:
        raise HTTPException(402, "You are out of credits. Upgrade your plan or buy a credit pack to keep clipping.")
    text = username.strip()
    has_file = file is not None and bool(file.filename)
    if not text and not has_file:
        raise HTTPException(400, "Enter a Twitch username or stream link, or upload a video.")
    if text and has_file:
        raise HTTPException(400, "Use either a username or link, or an upload, not both.")
    if not 1 <= max_clips <= 60:
        raise HTTPException(400, "Max clips must be between 1 and 60.")
    if whisper_model is not None and whisper_model not in jobs.WHISPER_CHOICES:
        raise HTTPException(400, "Unknown caption model.")
    allowed = min(max_clips, plan["max_clips_per_job"], user["credits"])  # one credit per clip
    note = (f"Your {plan['label']} plan allows up to {plan['max_clips_per_job']} clips per job and you have {user['credits']} credits, "
            f"so this job is limited to {allowed}.") if allowed < max_clips else None
    uid = user["id"]
    settings = {
        "user_id": uid, "max_minutes": plan["max_video_minutes"],
        "guard": lambda: db.credits_left(uid) > 0, "charge": lambda: db.consume_credit(uid),
        "clip_length": clip_length, "pre_roll_seconds": pre_roll_seconds, "spike_multiplier": spike_multiplier,
        "cooldown_seconds": cooldown_seconds, "whisper_model": whisper_model, "max_clips": allowed,
    }
    scratch = jobs.DATA_DIR / "check"
    scratch.mkdir(parents=True, exist_ok=True)
    job_id = None
    try:
        jobs.build_config(scratch, settings)  # reject bad settings before anything starts
        past_url = None
        if text:
            try:
                platform, url, channel, label = live.parse_live_target(text)
            except live.PastVideo as video:
                past_url = video.url
            if past_url is None:
                if not plan["live"]:
                    raise HTTPException(402, "Live monitoring is part of the Pro and Agency plans. Free accounts can upload videos or use past-video links.")
                if jobs.active_count("live") >= jobs.MAX_LIVE_JOBS:
                    raise HTTPException(429, "All live slots are in use right now. Try again when a session ends.")
                return {"id": live.start(platform, url, channel, label, settings), "kind": "live", "note": note}
        if jobs.active_count() >= jobs.MAX_QUEUED:
            raise HTTPException(429, "The server is busy. Please try again in a few minutes.")
        if has_file:
            job_id = jobs.new_job(Path(file.filename).name[:80])
            source, kind = await _save_upload(file, job_id), "file"
        else:
            safe_url = jobs.check_url(past_url)
            job_id = jobs.new_job(safe_url[:80])
            source, kind = safe_url, "url"
    except jobs.JobError as error:
        if job_id:
            jobs.delete_job(job_id, force=True)
        raise HTTPException(400, str(error))
    jobs.submit(job_id, kind, source, settings)
    return {"id": job_id, "kind": "video", "note": note}


@app.post("/api/jobs/{job_id}/stop")
def stop_live(job_id: str):
    snap = _job(job_id)
    if snap["kind"] != "live":
        raise HTTPException(400, "Only live sessions can be stopped.")
    live.stop_job(job_id)
    return {"ok": True}


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str):
    snap = _job(job_id)
    snap.pop("created", None)
    snap.pop("finished", None)
    return snap


@app.get("/api/jobs/{job_id}/download")
def download(job_id: str):
    snap = _job(job_id)
    if snap["kind"] == "live":  # a live session can be downloaded at any time: zip what exists now
        try:
            path = jobs.build_zip(job_id)
        except jobs.JobError as error:
            raise HTTPException(409, str(error))
    else:
        path = jobs.job_dir(job_id) / "clips.zip"
        if snap["status"] != "done" or not path.exists():
            raise HTTPException(409, "The clips are not ready yet.")
    return FileResponse(path, media_type="application/zip", filename="vertical_clips.zip")


@app.get("/api/jobs/{job_id}/clips/{name}")
def one_clip(job_id: str, name: str):
    _job(job_id)
    if not CLIP_NAME.fullmatch(name):
        raise HTTPException(404, "Clip not found.")
    path = jobs.job_dir(job_id) / "clips" / name
    if not path.exists():
        raise HTTPException(404, "Clip not found.")
    return FileResponse(path, media_type="video/mp4", filename=name)


@app.delete("/api/jobs/{job_id}")
def remove(job_id: str):
    _job(job_id)
    if not jobs.delete_job(job_id):
        raise HTTPException(409, "That job is still running.")
    return {"ok": True}