FROM python:3.12-slim

# ffmpeg/ffprobe: clipping. fonts-liberation: libass needs a real font for the "Arial" captions style.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg fonts-liberation fontconfig \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Optional: bake a caption model into the image so the first job does not have to download it.
# Needs internet access during the build. Use "tiny" or "base" on small servers; "small" needs about 1 GB of RAM.
ARG WHISPER_PRELOAD=small
RUN python -c "from faster_whisper import WhisperModel; WhisperModel('${WHISPER_PRELOAD}', device='cpu', compute_type='int8')"

COPY . .
ENV PORT=8000 DATA_DIR=/tmp/clipper PACKS_DIR=/app/premade_packs
EXPOSE 8000
# --proxy-headers: behind Render/Railway the app sees https, so cookies and links are right.
# One worker on purpose: job state lives in memory and videos are processed one at a time.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --proxy-headers --forwarded-allow-ips=*"]
