"""Live-stream monitoring: record a stream with streamlink and cut captioned 9:16 clips while it runs.

Reuses clipper.py: SpikeDetector, ClipWriter (through jobs.JobClipWriter), wait_for_recording,
stop_recording, media_duration and, for Twitch, monitor_capture (chat-spike detection).
YouTube and Kick have no chat feed here, so those streams use the loudness of the recording as the
activity signal, scored the same way the upload mode scores a video.
"""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from queue import Empty, SimpleQueue
import re
import shutil
from statistics import median
import subprocess
import sys
from threading import Event, Lock, Thread
import time
from urllib.parse import parse_qs, urlparse

import numpy as np

import clipper
from app import jobs
from app.jobs import JobError

QUALITY = os.environ.get("LIVE_QUALITY", "720p60,720p,best")
# config.json's spike_multiplier is tuned for Twitch chat counts. Loudness is steadier, so live
# audio detection never goes below this multiplier (otherwise it would fire every minute).
AUDIO_MIN_MULTIPLIER = float(os.environ.get("AUDIO_MIN_SPIKE_MULTIPLIER", "1.6"))
SAMPLE_RATE = 8000

_stops = {}
_stops_lock = Lock()


# ---------- turning what the user typed into a safe stream address ----------

def _clean_host(host):
    host = (host or "").lower()
    for prefix in ("www.", "m."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return host


class PastVideo(JobError):
    """The address is a recorded video or clip, not a live stream. It goes down the upload path instead."""

    def __init__(self, url):
        super().__init__("That is a past video, not a live stream.")
        self.url = url


def youtube_is_live(url):
    """Ask yt-dlp whether a YouTube watch link is live (or about to be) or a finished video."""
    try:
        result = subprocess.run([sys.executable, "-m", "yt_dlp", "--dump-single-json", "--no-playlist", "--skip-download", url],
                                capture_output=True, text=True, timeout=40, stdin=subprocess.DEVNULL)
        status = (json.loads(result.stdout).get("live_status") or "")
    except (subprocess.SubprocessError, ValueError, OSError):
        raise JobError("Could not check that YouTube link. Make sure it is public, then try again.")
    return status in ("is_live", "is_upcoming")


def parse_live_target(text):
    """Return (platform, url, twitch_channel_or_None, label). Only twitch, kick and youtube are accepted,
    and the address handed to streamlink is rebuilt from validated parts, never passed through."""
    text = (text or "").strip()
    if not text:
        raise JobError("Enter a stream link or a Twitch channel name.")
    if not re.search(r"[/.:]", text):  # a bare channel name means Twitch
        name = text.lstrip("@").lower()
        if not clipper.CHANNEL_PATTERN.fullmatch(name):
            raise JobError("Enter a Twitch channel name (letters, numbers, underscores) or a full stream link.")
        return "twitch", f"https://www.twitch.tv/{name}", name, f"twitch.tv/{name}"
    if "://" not in text:
        text = "https://" + text
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https"):
        raise JobError("Enter a link that starts with http:// or https://")
    host = _clean_host(parsed.hostname)
    parts = [part for part in parsed.path.split("/") if part]

    if host == "clips.twitch.tv" and parts:
        raise PastVideo(f"https://clips.twitch.tv/{parts[0]}")

    if host == "twitch.tv":
        if not parts or parts[0].lower() in {"directory", "downloads", "p", "settings"}:
            raise JobError("Enter a Twitch username or a link like twitch.tv/username.")
        if parts[0].lower() in {"videos", "video"} or "clip" in [p.lower() for p in parts[1:2]]:
            raise PastVideo(f"https://www.twitch.tv/{'/'.join(parts)}")
        name = parts[0].lower()
        if not clipper.CHANNEL_PATTERN.fullmatch(name):
            raise JobError("That Twitch channel name looks invalid.")
        return "twitch", f"https://www.twitch.tv/{name}", name, f"twitch.tv/{name}"

    if host == "kick.com":
        if parts[:1] in (["video"], ["videos"]) and len(parts) > 1:
            raise PastVideo(f"https://kick.com/{'/'.join(parts)}")
        if not parts or parts[0].lower() in {"video", "videos", "clips", "categories", "browse"}:
            raise JobError("Paste a Kick channel link such as kick.com/channelname.")
        name = parts[0]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
            raise JobError("That Kick channel name looks invalid.")
        return "kick", f"https://kick.com/{name}", None, f"kick.com/{name}"

    if host in ("youtube.com", "youtu.be"):
        video = None
        if host == "youtu.be" and parts:
            video = parts[0]
        elif parts[:1] == ["watch"]:
            video = (parse_qs(parsed.query).get("v") or [""])[0]
        elif parts[:1] == ["live"] and len(parts) > 1:
            video = parts[1]
        if video is not None:
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
                raise JobError("That YouTube link looks invalid.")
            if not youtube_is_live(f"https://www.youtube.com/watch?v={video}"):
                raise PastVideo(f"https://www.youtube.com/watch?v={video}")
            return "youtube", f"https://www.youtube.com/watch?v={video}", None, f"youtube.com/watch?v={video}"
        if parts and re.fullmatch(r"@[\w.\-]{1,60}", parts[0]):
            return "youtube", f"https://www.youtube.com/{parts[0]}/live", None, f"youtube.com/{parts[0]}"
        if len(parts) >= 2 and parts[0] == "channel" and re.fullmatch(r"UC[\w-]{22}", parts[1]):
            return "youtube", f"https://www.youtube.com/channel/{parts[1]}/live", None, f"youtube.com/channel/{parts[1]}"
        raise JobError("Paste a YouTube live link, or a channel link like youtube.com/@name.")

    raise JobError("Live monitoring supports YouTube, Twitch and Kick links.")


# ---------- audio activity signal (YouTube / Kick) ----------

class AudioFollower(Thread):
    """Reads the audio of a recording that is still being written and reports one RMS value per bucket."""

    def __init__(self, file, bucket_seconds, out):
        super().__init__(daemon=True)
        self.file, self.bucket_seconds, self.out = file, bucket_seconds, out
        self.process = None

    def run(self):
        command = [
            "ffmpeg", "-v", "quiet", "-nostdin", "-follow", "1", "-i", f"file:{self.file}", "-vn",
            "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-flush_packets", "1", "pipe:1",
        ]
        try:
            self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                            **clipper.child_process_options())
        except OSError:
            return
        size = SAMPLE_RATE * 2 * self.bucket_seconds
        buffer, index = bytearray(), 0
        while True:
            data = self.process.stdout.read(16000)
            if not data:
                return
            buffer += data
            while len(buffer) >= size:
                samples = np.frombuffer(bytes(buffer[:size]), dtype="<i2").astype(np.float64)
                del buffer[:size]
                self.out.put((index, float(np.sqrt(np.mean(samples ** 2)))))
                index += 1

    def close(self):
        if self.process and self.process.poll() is None:
            self.process.kill()


def monitor_audio(process, file, config, writer, stop, report):
    """Counterpart of clipper.monitor_capture for streams without chat: the activity count for each
    bucket is the recording's loudness, with 100 meaning a typical bucket."""
    interval = config["bucket_seconds"]
    scores = SimpleQueue()
    follower = AudioFollower(file, interval, scores)
    follower.start()
    detector = clipper.SpikeDetector({**config, "spike_multiplier": max(config["spike_multiplier"], AUDIO_MIN_MULTIPLIER)})
    recent = deque(maxlen=60)
    pending = deque()
    next_probe = 0.0

    def submit_ready(pool, recorded):
        while pending and recorded >= pending[0][0] + config["clip_length"]:
            offset, score, occurred = pending.popleft()
            pool.submit(writer.create, file, offset, score, occurred)

    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            while not stop.is_set() and process.poll() is None:
                try:
                    index, rms = scores.get(timeout=0.5)
                except Empty:
                    index = None
                if index is not None:
                    reference = max(median(recent), 1.0) if recent else None
                    score = round(100 * rms / reference) if reference else 100
                    recent.append(rms)
                    end = (index + 1) * interval
                    threshold, triggered = detector.observe(end, score)
                    report(level=score, threshold=threshold)
                    if triggered:
                        center = end - interval / 2 + config["chat_offset_seconds"]
                        offset = max(0.0, center - config["pre_roll_seconds"])
                        pending.append((offset, score, datetime.now(timezone.utc)))
                        report(event=f"Loud moment spotted (activity {score}). Waiting for the full clip window.")
                if pending and time.monotonic() >= next_probe:
                    submit_ready(pool, clipper.media_duration(file))
                    next_probe = time.monotonic() + 2
        finally:
            follower.close()
            clipper.stop_recording(process)
            if pending:
                submit_ready(pool, clipper.media_duration(file))


# ---------- the live session ----------

def _streamlink(url, file):
    return subprocess.Popen([
        sys.executable, "-m", "streamlink", "--retry-streams", str(clipper.POLL_SECONDS),
        "--hls-live-edge", "1", "-o", str(file), url, QUALITY,
    ], stdin=subprocess.DEVNULL, **clipper.child_process_options())


def _run(job_id, platform, url, channel, settings, stop):
    directory = jobs.job_dir(job_id)
    recordings = directory / "recordings"
    recordings.mkdir(exist_ok=True)
    deadline = time.time() + jobs.MAX_LIVE_HOURS * 3600
    state = {"started": None, "file": None}
    finished = Event()

    def event(text):
        jobs.add_event(job_id, text)

    def report(level=None, threshold=None, event=None):
        if level is not None:
            jobs._update(job_id, level=level, threshold=threshold)
        if event:
            jobs.add_event(job_id, event)

    def ticker():
        known = set()
        while not finished.is_set():
            now = time.time()
            if now > deadline and not stop.is_set():
                event(f"Reached the {jobs.MAX_LIVE_HOURS:g}-hour limit for one session. Stopping.")
                stop.set()
            try:
                if state["file"] and state["file"].stat().st_size > jobs.MAX_RECORDING_MB * 1024 * 1024 and not stop.is_set():
                    event("The recording reached the size limit. Stopping.")
                    stop.set()
            except OSError:
                pass
            clips = jobs.clip_list(directory)
            for clip in clips:
                if clip["name"] not in known:
                    known.add(clip["name"])
                    event(f"{clip['name'].replace('_', ' ').replace('.mp4', '').capitalize()} is ready.")
            fields = {"clips": clips}
            if state["started"]:
                fields["recording_seconds"] = int(now - state["started"])
            if stop.is_set():
                fields.update(status="stopping", message="Stopping. Finishing the last clips…")
            jobs._update(job_id, **fields)
            finished.wait(2)

    thread = None
    try:
        config = jobs.build_config(directory, settings)
        guard, charge = settings.get("guard"), settings.get("charge")

        def spend():
            """One credit per finished clip. When the balance reaches zero the session stops by itself."""
            if charge:
                charge()
            if guard and not guard():
                event("You are out of credits, so clipping stopped. Add credits to continue.")
                stop.set()

        writer = jobs.JobClipWriter(directory / "clips", config, on_event=event, guard=guard, charge=spend)
        Thread(target=lambda: _warm(config["whisper_model"]), daemon=True).start()
        username = os.environ.get("TWITCH_IRC_USERNAME", "").strip().lower()
        token = os.environ.get("TWITCH_IRC_TOKEN", "").strip()
        thread = Thread(target=ticker, daemon=True)
        thread.start()
        quick_failures = 0
        while not stop.is_set():
            file = recordings / f"rec_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}.ts"
            jobs._update(job_id, status="waiting", level=None, threshold=None,
                         message=f"Waiting for the stream to go live. Checking every {clipper.POLL_SECONDS} seconds.")
            launched = time.time()
            process = _streamlink(url, file)
            try:
                begun = clipper.wait_for_recording(process, file, stop)
                if begun is not None:
                    quick_failures = 0
                    state["file"], state["started"] = file, time.time()
                    jobs._update(job_id, status="recording", message="Live. Recording and watching for moments.")
                    event("The stream is live. Recording started.")
                    if platform == "twitch":
                        clipper.monitor_capture(process, file, begun, channel, config, writer, stop, username, token)
                    else:
                        monitor_audio(process, file, config, writer, stop, report)
                    state["started"] = None
                    if not stop.is_set():
                        event("The stream ended. Waiting for it to start again.")
                elif not stop.is_set() and time.time() - launched < 20:
                    quick_failures += 1
                    if quick_failures >= 3:
                        raise JobError("Could not open that stream. Check the link and that the platform is reachable.")
            finally:
                clipper.stop_recording(process)
                state["file"] = None
                file.unlink(missing_ok=True)
            if not stop.is_set():
                stop.wait(clipper.POLL_SECONDS)

        finished.set()
        thread.join(timeout=5)
        clips = jobs.clip_list(directory)
        jobs._update(job_id, clips=clips, recording_seconds=None)
        if clips:
            jobs.build_zip(job_id)
            jobs._update(job_id, status="done", percent=100.0, message=f"Stopped. {len(clips)} clip(s) ready to download.")
        else:
            jobs._update(job_id, status="done", percent=100.0, message="Stopped. No clips were made this time.")
    except (JobError, RuntimeError) as error:
        jobs._update(job_id, status="error", error=str(error), message=str(error))
    except Exception as error:
        print(f"Live job {job_id} failed: {error!r}", flush=True)
        jobs._update(job_id, status="error", error="Something went wrong while monitoring. Please try again.", message="Failed.")
    finally:
        finished.set()
        stop.set()
        shutil.rmtree(recordings, ignore_errors=True)
        with _stops_lock:
            _stops.pop(job_id, None)


def _warm(model_name):
    try:
        jobs.get_model(model_name)
    except Exception as error:  # a clip will report the same problem when it needs the model
        print(f"Could not preload the caption model: {error!r}", flush=True)


def start(platform, url, channel, label, settings):
    job_id = jobs.new_job(label, kind="live", platform=platform, signal="chat" if platform == "twitch" else "audio",
                          recording_seconds=None, level=None, threshold=None,
                          max_hours=jobs.MAX_LIVE_HOURS)
    jobs._update(job_id, status="waiting", message="Starting…")
    stop = Event()
    with _stops_lock:
        _stops[job_id] = stop
    Thread(target=_run, args=(job_id, platform, url, channel, settings, stop), daemon=True).start()
    return job_id


def stop_job(job_id):
    with _stops_lock:
        stop = _stops.get(job_id)
    if stop is None:
        return False
    stop.set()
    jobs.add_event(job_id, "Stop requested.")
    return True


def stop_all(wait=6.0):
    """Called at shutdown so no recorder is left running."""
    with _stops_lock:
        events = list(_stops.values())
    for stop in events:
        stop.set()
    end = time.time() + wait
    while time.time() < end and _stops:
        time.sleep(0.2)
