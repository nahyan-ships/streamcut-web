"""Audio-activity analysis for uploaded videos.

clipper.py picks highlights from Twitch chat spikes. An uploaded file has no chat, so
this module produces the same kind of signal (one integer "activity" count per bucket)
from the loudness of the audio track. The numbers are then fed to the unchanged
SpikeDetector from clipper.py, using the same config.json keys.
"""

import subprocess
from statistics import median

import numpy as np

SAMPLE_RATE = 8000


def loudness_scores(path, bucket_seconds):
    """Return one integer score per bucket. 100 means 'as loud as the median bucket'."""
    samples = SAMPLE_RATE * bucket_seconds
    process = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(path),
         "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    levels = []
    try:
        while True:
            raw = process.stdout.read(samples * 2)
            if len(raw) < samples // 2 * 2 and levels:
                break  # drop a trailing fragment shorter than half a bucket
            if not raw:
                break
            chunk = np.frombuffer(raw[: len(raw) // 2 * 2], dtype=np.int16).astype(np.float64)
            levels.append(float(np.sqrt(np.mean(chunk ** 2))) if len(chunk) else 0.0)
    finally:
        process.stdout.close()
        process.wait()
    if not levels or max(levels) <= 0:
        raise ValueError("The video has no usable audio track, so loud moments cannot be found.")
    reference = max(median(levels), 1e-3)
    return [min(1000, round(100 * level / reference)) for level in levels]


def pick_moments(scores, config, max_clips, duration):
    """Run clipper.SpikeDetector over the scores. Returns [(score, start_seconds, bucket_end)].

    Uses the same centre / pre-roll arithmetic as clipper.monitor_capture. If nothing
    spikes, falls back to the loudest buckets so the user always gets output.
    """
    from clipper import SpikeDetector

    interval = config["bucket_seconds"]
    length = config["clip_length"]
    latest = max(0.0, duration - length)
    detector = SpikeDetector(config)
    found = []
    for index, score in enumerate(scores):
        boundary = (index + 1) * interval
        _, triggered = detector.observe(boundary, score)
        if triggered:
            center = boundary - interval / 2 + config["chat_offset_seconds"]
            start = min(max(0.0, center - config["pre_roll_seconds"]), latest)
            found.append((score, start, boundary))
    used_fallback = False
    if not found:
        used_fallback = True
        taken = []
        for index in sorted(range(len(scores)), key=lambda i: -scores[i]):
            center = (index + 0.5) * interval
            start = min(max(0.0, center - config["pre_roll_seconds"]), latest)
            if all(abs(start - other[1]) >= length for other in taken):
                taken.append((scores[index], start, (index + 1) * interval))
            if len(taken) >= max_clips:
                break
        found = taken
    if len(found) > max_clips:
        found = sorted(found, key=lambda item: -item[0])[:max_clips]
    return sorted(found, key=lambda item: item[1]), used_fallback
