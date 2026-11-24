"""Record a Twitch stream and caption vertical highlights picked from chat spikes."""

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timezone
import importlib.util
import json
import math
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import secrets
import shutil
import signal
import socket
import ssl
from statistics import median
import subprocess
import sys
from threading import Event, Thread
from time import monotonic
from uuid import uuid4


ROOT = Path(__file__).resolve().parent
CHANNEL_PATTERN = re.compile(r"[a-z0-9_]{1,25}")
CHAT_HOST = "irc.chat.twitch.tv"
POLL_SECONDS = 60
VERTICAL_FILTER = (
    "[0:v]split=2[background][foreground];"
    "[background]scale=360:640:force_original_aspect_ratio=increase,"
    "crop=360:640,setsar=1,boxblur=12:2,scale=1080:1920[bg];"
    "[foreground]scale=1080:1920:force_original_aspect_ratio=decrease:"
    "force_divisible_by=2,setsar=1[fg];"
    "[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p[vertical]"
)


def read_config(path):
    with path.open(encoding="utf-8-sig") as file:
        config = json.load(file)
    for key in ("bucket_seconds", "baseline_buckets", "min_messages",
                "cooldown_seconds", "clip_length", "pre_roll_seconds"):
        if type(config[key]) is not int or config[key] <= 0:
            raise ValueError(f"{key} must be a positive whole number.")
    for key in ("spike_multiplier", "chat_offset_seconds"):
        if type(config[key]) not in (int, float) or not math.isfinite(config[key]):
            raise ValueError(f"{key} must be a finite number.")
    if config["spike_multiplier"] < 1:
        raise ValueError("spike_multiplier must be at least 1.")
    if config["pre_roll_seconds"] >= config["clip_length"]:
        raise ValueError("pre_roll_seconds must be less than clip_length.")
    if not isinstance(config["whisper_model"], str) or not config["whisper_model"].strip():
        raise ValueError("whisper_model must be a model name or local model path.")
    return config


class SpikeDetector:
    def __init__(self, config):
        self.history = deque(maxlen=config["baseline_buckets"])
        self.multiplier = config["spike_multiplier"]
        self.minimum = config["min_messages"]
        self.cooldown = config["cooldown_seconds"]
        self.last_trigger = -math.inf

    def observe(self, timestamp, count):
        baseline = median(self.history) if self.history else None
        threshold = max(self.minimum, math.ceil(self.multiplier * (baseline or 0)))
        self.history.append(count)
        if baseline is None or count < threshold or timestamp - self.last_trigger < self.cooldown:
            return threshold, False
        self.last_trigger = timestamp
        return threshold, True


def chat_stream(channel, stop, events, username, token):
    context = ssl.create_default_context()
    nick = username or f"justinfan{secrets.randbelow(90000000) + 10000000}"
    password = token if token else "SCHMOOPIIE"
    if token and not token.startswith("oauth:"):
        password = "oauth:" + token
    while not stop.is_set():
        joined = False
        try:
            with socket.create_connection((CHAT_HOST, 6697), timeout=8) as connection:
                with context.wrap_socket(connection, server_hostname=CHAT_HOST) as chat:
                    chat.settimeout(1)
                    chat.sendall(f"PASS {password}\r\nNICK {nick}\r\nJOIN #{channel}\r\n".encode())
                    deadline = monotonic() + 15
                    buffer = b""
                    while not stop.is_set():
                        if not joined and monotonic() > deadline:
                            raise OSError("Twitch did not confirm the chat join.")
                        try:
                            data = chat.recv(16384)
                        except socket.timeout:
                            continue
                        if not data:
                            raise OSError("Twitch closed the chat connection.")
                        buffer += data
                        while b"\r\n" in buffer:
                            raw, buffer = buffer.split(b"\r\n", 1)
                            line = raw.decode("utf-8", errors="replace")
                            if line.startswith("PING "):
                                chat.sendall(("PONG " + line[5:] + "\r\n").encode())
                                continue
                            if line.startswith("@"):
                                line = line.partition(" ")[2]
                            if line.startswith(":"):
                                line = line.partition(" ")[2]
                            command = line.split()
                            if not command:
                                continue
                            if command[0] == "RECONNECT":
                                raise OSError("Twitch requested a reconnect.")
                            if command[0] == "NOTICE" and any(
                                reason in line.lower() for reason in
                                ("authentication failed", "improperly formatted auth", "error logging in")
                            ):
                                events.put((monotonic(), "denied"))
                                return
                            if (not joined and command[0] in {"JOIN", "353", "366", "ROOMSTATE"}
                                    and f"#{channel}" in command):
                                joined = True
                                events.put((monotonic(), "joined"))
                            if line.startswith(f"PRIVMSG #{channel} :"):
                                if not joined:
                                    joined = True
                                    events.put((monotonic(), "joined"))
                                events.put((monotonic(), "message"))
        except OSError:
            if not stop.is_set():
                events.put((monotonic(), "disconnected"))
        stop.wait(5)


def media_duration(path):
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=10, check=True,
        )
        duration = float(result.stdout.strip())
        return duration if math.isfinite(duration) and duration > 0 else 0.0
    except (subprocess.SubprocessError, OSError, ValueError):
        return 0.0


def child_process_options():
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def ffmpeg(args, directory):
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args],
        cwd=directory, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=180, **child_process_options(),
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"FFmpeg exited with {result.returncode}.")


def subtitle_time(seconds):
    centiseconds = max(0, round(seconds * 100))
    minutes, remainder = divmod(centiseconds, 6000)
    hours, minutes = divmod(minutes, 60)
    seconds, fraction = divmod(remainder, 100)
    return f"{hours}:{minutes:02}:{seconds:02}.{fraction:02}"


def write_captions(path, segments):
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,Arial,68,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,5,0,2,72,72,260,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    count = 0
    with path.open("w", encoding="utf-8") as file:
        file.write(header)
        for segment in segments:
            words = [word for word in segment.words or [] if word.word.strip()]
            for index in range(0, len(words), 4):
                group = words[index:index + 4]
                phrase = "".join(word.word for word in group).strip()
                phrase = " ".join(phrase.split()).replace("\\", "／").replace("{", "(").replace("}", ")")
                start = group[0].start
                end = max(start + 0.04, group[-1].end)
                file.write(
                    f"Dialogue: 0,{subtitle_time(start)},{subtitle_time(end)},"
                    f"Caption,,0,0,0,,{phrase}\n"
                )
                count += 1
    return count


class ClipWriter:
    def __init__(self, directory, config):
        self.directory = directory
        self.config = config
        self.model = None

    def create(self, source, start, count, spike_time):
        try:
            self._create(source, start, count, spike_time)
        except Exception as error:
            print(f"Could not finish spike at {spike_time.isoformat(timespec='seconds')}: {error}", flush=True)
            return False
        return True

    def _create(self, source, start, count, spike_time):
        length = self.config["clip_length"]
        temporary = self.directory / (".working-" + uuid4().hex)
        temporary.mkdir()
        try:
            ffmpeg([
                "-ss", f"{start:.3f}", "-i", str(source), "-t", str(length),
                "-map", "0:v:0", "-map", "0:a:0?", "-vf", "fps=30",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "17",
                "-c:a", "aac", "-b:a", "160k", "cut.mp4",
            ], temporary)
            cut = temporary / "cut.mp4"
            if media_duration(cut) < length - 0.25:
                raise RuntimeError("The recording did not contain the full clip window.")

            if self.model is None:
                from faster_whisper import WhisperModel
                print(f"Loading Whisper model {self.config['whisper_model']} (first run may download it).", flush=True)
                self.model = WhisperModel(self.config["whisper_model"], device="cpu", compute_type="int8")
            segments, _ = self.model.transcribe(str(cut), beam_size=3, word_timestamps=True, vad_filter=True)
            subtitle_count = write_captions(temporary / "words.ass", segments)
            ffmpeg([
                "-i", "cut.mp4", "-filter_complex", VERTICAL_FILTER + ";[vertical]ass=words.ass[out]",
                "-map", "[out]", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "21", "-c:a", "copy", "-movflags", "+faststart", "finished.mp4",
            ], temporary)
            finished = temporary / "finished.mp4"
            for number in range(1, 1_000_000):
                destination = self.directory / f"clip_{number}.mp4"
                if destination.exists():
                    continue
                reservation = self.directory / f".claim-{number}"
                try:
                    reservation.mkdir()
                except FileExistsError:
                    continue
                try:
                    if destination.exists():
                        continue
                    finished.replace(destination)
                    break
                finally:
                    reservation.rmdir()
            else:
                raise RuntimeError("Too many clips in this output folder.")
            log_path = self.directory / "log.csv"
            with log_path.open("a", encoding="utf-8", newline="") as log:
                writer = csv.writer(log)
                if log.tell() == 0:
                    writer.writerow(("time_utc", "message_count", "file"))
                writer.writerow((spike_time.isoformat(timespec="seconds"), count, destination.name))
            print(f"Saved {destination} ({subtitle_count} caption groups).", flush=True)
        finally:
            shutil.rmtree(temporary)


def wait_for_recording(process, file, stop):
    while not stop.is_set() and process.poll() is None:
        try:
            if file.stat().st_size > 0:
                return monotonic()
        except FileNotFoundError:
            pass
        stop.wait(0.2)
    return None


def stop_recording(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def monitor_capture(process, file, start, channel, config, writer, stop, username, token):
    local_stop = Event()
    events = SimpleQueue()
    thread = Thread(target=chat_stream, args=(channel, local_stop, events, username, token), daemon=True)
    thread.start()
    detector = SpikeDetector(config)
    interval = config["bucket_seconds"]
    boundary = start + interval
    count = 0
    joined_at = math.inf
    next_probe = 0.0
    pending = deque()
    future_event = None

    def submit_ready(pool, recorded):
        while pending and recorded >= pending[0][0] + config["clip_length"]:
            offset, messages, occurred = pending.popleft()
            pool.submit(writer.create, file, offset, messages, occurred)

    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            while not stop.is_set() and process.poll() is None:
                now = monotonic()
                while now >= boundary:
                    while True:
                        if future_event is None:
                            try:
                                future_event = events.get_nowait()
                            except Empty:
                                break
                        event_time, event = future_event
                        if event_time >= boundary:
                            break
                        future_event = None
                        if event == "denied":
                            raise RuntimeError("Twitch rejected IRC sign-in. See the chat section of the README.")
                        if event == "joined":
                            joined_at = event_time
                            print(f"Reading #{channel} chat ({'authenticated' if token else 'anonymous'}).", flush=True)
                        elif event == "disconnected":
                            joined_at = math.inf
                            print("Chat disconnected or unavailable. Retrying.", flush=True)
                        elif event == "message":
                            count += 1

                    if joined_at <= boundary - interval + 0.001:
                        threshold, triggered = detector.observe(boundary, count)
                        print(f"Chat: {count} messages / {interval}s (spike threshold {threshold})", flush=True)
                        if triggered:
                            center = boundary - start - interval / 2 + config["chat_offset_seconds"]
                            offset = max(0.0, center - config["pre_roll_seconds"])
                            occurred = datetime.now(timezone.utc)
                            pending.append((offset, count, occurred))
                            print(f"Spike queued at +{max(0, center):.1f}s.", flush=True)
                    count = 0
                    boundary += interval

                if pending and now >= next_probe:
                    submit_ready(pool, media_duration(file))
                    next_probe = monotonic() + 2
                stop.wait(0.2)
        finally:
            local_stop.set()
            stop_recording(process)
            if pending:
                submit_ready(pool, media_duration(file))
                if pending:
                    print(f"Skipped {len(pending)} spike(s) without a full recorded window.", flush=True)
            print("Finishing queued clips.", flush=True)


def record(channel, config, output, stop, username, token):
    recordings = output / "recordings"
    clips = output / "clips"
    recordings.mkdir(parents=True, exist_ok=True)
    clips.mkdir(parents=True, exist_ok=True)
    writer = ClipWriter(clips, config)
    while not stop.is_set():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        file = recordings / f"rec_{stamp}.ts"
        print(f"Waiting for twitch.tv/{channel}. Offline checks run every {POLL_SECONDS}s.", flush=True)
        process = subprocess.Popen([
            sys.executable, "-m", "streamlink", "--retry-streams", str(POLL_SECONDS),
            "--hls-live-edge", "1", "-o", str(file), f"https://www.twitch.tv/{channel}", "best",
        ], stdin=subprocess.DEVNULL, **child_process_options())
        try:
            start = wait_for_recording(process, file, stop)
            if start is not None:
                print(f"Recording {file}", flush=True)
                monitor_capture(process, file, start, channel, config, writer, stop, username, token)
        finally:
            stop_recording(process)
        if not stop.is_set():
            print(f"Capture exited. Checking again in {POLL_SECONDS}s.", flush=True)
            stop.wait(POLL_SECONDS)


def main():
    if sys.version_info < (3, 10):
        sys.exit("Install Python 3.10 or newer.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("channel", nargs="?", help="Twitch login name, without the URL")
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--output", type=Path, default=ROOT, help="Folder for recordings and clips")
    args = parser.parse_args()
    try:
        config = read_config(args.config)
        channel = (args.channel if args.channel is not None else config.get("channel", "")).strip().lower()
        if not CHANNEL_PATTERN.fullmatch(channel):
            raise ValueError("Enter a Twitch channel name: python clipper.py channel_name")
        username = os.environ.get("TWITCH_IRC_USERNAME", "").strip().lower()
        token = os.environ.get("TWITCH_IRC_TOKEN", "").strip()
        if bool(username) != bool(token) or (username and not CHANNEL_PATTERN.fullmatch(username)):
            raise ValueError("Set both TWITCH_IRC_USERNAME and TWITCH_IRC_TOKEN, or leave both unset.")
        if any(character.isspace() for character in token):
            raise ValueError("TWITCH_IRC_TOKEN cannot contain whitespace.")
        for binary in ("ffmpeg", "ffprobe"):
            if not shutil.which(binary):
                raise ValueError(f"{binary} is missing from PATH. Install a full FFmpeg build.")
        for module in ("streamlink", "faster_whisper"):
            if importlib.util.find_spec(module) is None:
                raise ValueError("Install the dependencies: python -m pip install -r requirements.txt")
        stop = Event()
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        record(channel, config, args.output.resolve(), stop, username, token)
    except (KeyError, OSError, TypeError, ValueError, RuntimeError) as error:
        parser.exit(1, f"Clipper: {error}\n")


if __name__ == "__main__":
    main()
