"""Background job runner. Wraps the existing clipper.py pipeline for uploaded files and links."""

import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
from threading import Lock, Thread
import time
from urllib.parse import urlparse
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import zipfile

from clipper import ClipWriter, media_duration, read_config
from app.analysis import loudness_scores, pick_moments

ROOT = Path(__file__).resolve().parent.parent
BASE_CONFIG = ROOT / "config.json"
DATA_DIR = Path(os.environ.get("DATA_DIR", ROOT / "data")).resolve()
JOB_TTL_SECONDS = int(float(os.environ.get("JOB_TTL_HOURS", "6")) * 3600)
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "500"))
MAX_VIDEO_MINUTES = int(os.environ.get("MAX_VIDEO_MINUTES", "240"))
MAX_QUEUED = int(os.environ.get("MAX_QUEUED_JOBS", "5"))
MAX_LIVE_HOURS = float(os.environ.get("MAX_LIVE_HOURS", "4"))      # one live session stops by itself after this
MAX_LIVE_JOBS = int(os.environ.get("MAX_LIVE_JOBS", "2"))          # live sessions running at the same time
MAX_RECORDING_MB = int(os.environ.get("MAX_RECORDING_MB", "6000"))  # stop a live session if its recording grows past this
ALLOWED_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".ts", ".flv"}
WHISPER_CHOICES = ("tiny", "base", "small")
STAGE_RANGES = {"downloading": (0, 20), "analyzing": (20, 30), "clipping": (30, 95), "zipping": (95, 100)}

_jobs = {}
_lock = Lock()
_pool = ThreadPoolExecutor(max_workers=1)  # one video at a time: ffmpeg and Whisper are CPU heavy
_models = {}
_model_lock = Lock()


class JobError(Exception):
    """An error whose message is safe to show to the user."""


class _SharedModel:
    """One Whisper model shared by every job. Transcription is serialised, and the lazy segment
    generator is consumed inside the lock so two jobs never run the model at the same time."""

    def __init__(self, model):
        self._model = model
        self._lock = Lock()

    def transcribe(self, *args, **kwargs):
        with self._lock:
            segments, info = self._model.transcribe(*args, **kwargs)
            return list(segments), info


def get_model(name):
    with _model_lock:
        if name not in _models:
            from faster_whisper import WhisperModel
            _models[name] = _SharedModel(WhisperModel(name, device="cpu", compute_type="int8"))
        return _models[name]


class JobClipWriter(ClipWriter):
    """ClipWriter that remembers the last failure message and reports progress to the UI."""

    last_error = None

    def __init__(self, directory, config, on_event=None, guard=None, charge=None):
        super().__init__(directory, config)
        self.on_event = on_event
        self.guard = guard    # () -> bool: does the account still have credits?
        self.charge = charge  # () -> None: spend one credit for a finished clip

    def create(self, source, start, count, spike_time):
        if self.guard and not self.guard():
            return False
        try:
            if self.on_event:
                minutes, seconds = divmod(int(start + self.config["pre_roll_seconds"]), 60)
                self.on_event(f"Moment found at {minutes}:{seconds:02d}. Cutting a clip…")
            self.model = get_model(self.config["whisper_model"])
            self._create(source, start, count, spike_time)
            if self.charge:
                self.charge()
        except Exception as error:  # same handling as ClipWriter.create, plus remembering the error
            self.last_error = str(error)
            print(f"Could not finish spike at {spike_time.isoformat(timespec='seconds')}: {error}", flush=True)
            if self.on_event:
                self.on_event("A clip could not be finished and was skipped.")
            return False
        return True


def _update(job_id, **fields):
    if fields.get("status") in ("done", "error"):
        fields.setdefault("finished", time.time())
    with _lock:
        job = _jobs.get(job_id)
        if job:
            job.update(fields)


def add_event(job_id, text):
    """Append a line to the job's activity feed (the UI shows the latest ones)."""
    with _lock:
        job = _jobs.get(job_id)
        if job is not None:
            job["events"] = (job["events"] + [{"t": time.time(), "text": text}])[-40:]


def clip_list(directory):
    """Finished clips in a job's clips folder, oldest first."""
    clips = []
    for path in (directory / "clips").glob("clip_*.mp4"):
        match = re.fullmatch(r"clip_(\d+)\.mp4", path.name)
        if match:
            stat = path.stat()
            clips.append((int(match.group(1)), {"name": path.name, "size": stat.st_size, "at": stat.st_mtime}))
    return [clip for _, clip in sorted(clips, key=lambda item: item[0])]


def build_zip(job_id):
    """Zip the clips made so far (plus log.csv). Safe to call while a live session is still running."""
    directory = job_dir(job_id)
    clips = directory / "clips"
    names = [p.name for p in sorted(clips.glob("clip_*.mp4"))]
    if not names:
        raise JobError("There are no clips to download yet.")
    temporary = directory / "clips.zip.tmp"
    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_STORED) as archive:
        for name in names:
            archive.write(clips / name, name)
        if (clips / "log.csv").exists():
            archive.write(clips / "log.csv", "log.csv")
    temporary.replace(directory / "clips.zip")
    return directory / "clips.zip"


def _stage(job_id, stage, fraction, message):
    low, high = STAGE_RANGES[stage]
    _update(job_id, status=stage, percent=round(low + (high - low) * fraction, 1), message=message)


def snapshot(job_id):
    with _lock:
        job = _jobs.get(job_id)
        return dict(job) if job else None


def job_dir(job_id):
    return DATA_DIR / "jobs" / job_id


def active_count(kind=None):
    """Unfinished jobs. kind="live" counts live sessions; None counts uploads and downloads."""
    with _lock:
        return sum(1 for job in _jobs.values() if job["status"] not in ("done", "error")
                   and ((job["kind"] == "live") if kind == "live" else (job["kind"] != "live")))


def new_job(label, kind="upload", **extra):
    job_id = uuid4().hex
    directory = job_dir(job_id)
    (directory / "clips").mkdir(parents=True)
    with _lock:
        _jobs[job_id] = {
            "id": job_id, "status": "queued", "percent": 0.0, "message": "Waiting in the queue.",
            "clips": [], "error": None, "created": time.time(), "label": label, "fallback": False,
            "kind": kind, "events": [], **extra,
        }
    return job_id


def delete_job(job_id, force=False):
    with _lock:
        job = _jobs.get(job_id)
        if job and not force and job["status"] not in ("done", "error"):
            return False
        _jobs.pop(job_id, None)
    shutil.rmtree(job_dir(job_id), ignore_errors=True)
    return True


def cleanup_loop():
    while True:
        time.sleep(600)
        cutoff = time.time() - JOB_TTL_SECONDS
        with _lock:
            old = [i for i, j in _jobs.items() if j.get("finished", j["created"]) < cutoff and j["status"] in ("done", "error")]
        for job_id in old:
            delete_job(job_id)
        jobs_root = DATA_DIR / "jobs"
        if jobs_root.exists():  # folders left over from a previous server run
            for folder in jobs_root.iterdir():
                with _lock:
                    known = folder.name in _jobs
                if not known and folder.stat().st_mtime < cutoff:
                    shutil.rmtree(folder, ignore_errors=True)


def start_cleanup():
    Thread(target=cleanup_loop, daemon=True).start()


# ---------- validation ----------

def check_url(url):
    """Accept only public http(s) URLs. Blocks localhost and private network addresses."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise JobError("Enter a full link that starts with http:// or https://")
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(parsed.hostname, parsed.port or 443)}
    except socket.gaierror:
        raise JobError("That link's host could not be found.")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise JobError("That link points to a private network address.")
    return url.strip()


def build_config(directory, settings):
    """Merge UI settings into a copy of config.json and validate with clipper.read_config."""
    config = json.loads(BASE_CONFIG.read_text(encoding="utf-8-sig"))
    for key in ("clip_length", "pre_roll_seconds", "cooldown_seconds", "spike_multiplier", "whisper_model"):
        if settings.get(key) is not None:
            config[key] = settings[key]
    path = directory / "config.json"
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    try:
        return read_config(path)
    except (KeyError, ValueError, TypeError) as error:
        raise JobError(f"Invalid settings: {error}")


# ---------- pipeline ----------

def _download(job_id, url, directory):
    _stage(job_id, "downloading", 0, "Downloading the video…")
    command = [
        sys.executable, "-m", "yt_dlp", "--no-playlist", "--newline", "--no-warnings",
        "--match-filter", "!is_live", "--max-filesize", f"{MAX_UPLOAD_MB}M",
        "-f", "bv*[height<=1080]+ba/b[height<=1080]/b", "--merge-output-format", "mp4",
        "-o", str(directory / "source.%(ext)s"), url,
    ]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    started = time.time()
    tail = []
    for line in process.stdout:
        tail = (tail + [line.strip()])[-5:]
        match = re.search(r"\[download\]\s+([\d.]+)%", line)
        if match:
            _stage(job_id, "downloading", float(match.group(1)) / 100, f"Downloading the video… {match.group(1)}%")
        if time.time() - started > 1800:
            process.kill()
            raise JobError("The download took longer than 30 minutes and was stopped.")
    if process.wait() != 0:
        raise JobError("Could not download that link. It may be private, too large or not supported. "
                       "If it is a stream that is live right now, use the Live stream option instead. " + (tail[-1] if tail else ""))
    files = [p for p in directory.glob("source.*") if p.suffix not in (".part", ".ytdl")]
    if not files:
        raise JobError("The download finished but no video file was found.")
    return files[0]


def _run(job_id, kind, source, settings):
    directory = job_dir(job_id)
    try:
        config = build_config(directory, settings)
        max_clips = settings["max_clips"]
        if kind == "url":
            source = _download(job_id, source, directory)
        duration = media_duration(source)
        if duration <= 0:
            raise JobError("That file could not be read as a video.")
        limit_minutes = min(MAX_VIDEO_MINUTES, settings.get("max_minutes") or MAX_VIDEO_MINUTES)
        if duration > limit_minutes * 60:
            raise JobError(f"Videos longer than {limit_minutes} minutes are not accepted on your plan.")
        if duration < config["clip_length"]:
            raise JobError(f"The video is {duration:.0f}s long, shorter than the {config['clip_length']}s clip length.")

        _stage(job_id, "analyzing", 0, "Listening for loud moments…")
        scores = loudness_scores(source, config["bucket_seconds"])
        moments, fallback = pick_moments(scores, config, max_clips, duration)
        if not moments:
            raise JobError("No moments could be found in this video.")
        _update(job_id, fallback=fallback)
        _stage(job_id, "analyzing", 1, f"Found {len(moments)} moment(s).")

        writer = JobClipWriter(directory / "clips", config, guard=settings.get("guard"), charge=settings.get("charge"))
        _stage(job_id, "clipping", 0, "Loading the caption model (the first run can take a while)…")
        writer.model = get_model(config["whisper_model"])
        done = 0
        now = datetime.now(timezone.utc)
        for index, (score, start, _) in enumerate(moments, 1):
            _stage(job_id, "clipping", (index - 1) / len(moments), f"Making clip {index} of {len(moments)}…")
            if writer.create(source, start, score, now):
                done += 1
                _update(job_id, clips=clip_list(directory))
        if done == 0:
            raise JobError("No clips could be created. " + (writer.last_error or "You may be out of credits." if settings.get("guard") and not settings["guard"]() else "Check the server log."))

        _stage(job_id, "zipping", 0, "Packing your clips…")
        build_zip(job_id)
        _update(job_id, status="done", percent=100.0, message=f"Done. {done} clip(s) ready.")
    except JobError as error:
        _update(job_id, status="error", error=str(error), message=str(error))
    except Exception as error:  # unexpected: log it, show a generic message
        print(f"Job {job_id} failed: {error!r}", flush=True)
        _update(job_id, status="error", error="Something went wrong while processing. Please try again.", message="Failed.")
    finally:
        for leftover in directory.glob("source.*"):
            leftover.unlink(missing_ok=True)


def submit(job_id, kind, source, settings):
    _pool.submit(_run, job_id, kind, source, settings)
