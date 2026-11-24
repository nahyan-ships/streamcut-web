"""Premade clip packs: real files from premade_packs/, locked previews, unlocked by a Whop purchase.

Nothing here is a placeholder. A pack lists the video files actually found in its folder. A locked pack serves
only small blurred thumbnails; the full files and the zip are served once the signed-in account owns the pack
(the Whop webhook, app/whop.py, records the purchase on the account that bought it).
"""

import hashlib
import os
from pathlib import Path
import subprocess
import zipfile

from fastapi import APIRouter, Cookie, Form, HTTPException, Request, Response
from fastapi.responses import FileResponse

from app import accounts, jobs

ROOT = Path(__file__).resolve().parent.parent
PACKS_DIR = Path(os.environ.get("PACKS_DIR", ROOT / "premade_packs"))
CACHE = jobs.DATA_DIR / "packs_cache"

# Display prices live here on the server. What the buyer is actually charged is set in your Whop products.
TIERS = {
    "starter": {"name": "Starter", "dir": "starter_pack_20", "clips": 20, "cents": 500},
    "intermediate": {"name": "Intermediate", "dir": "intermediate_pack_48", "clips": 48, "cents": 1200},
    "expert": {"name": "Expert", "dir": "expert_pack_100", "clips": 100, "cents": 2500},
}
VIDEO_SUFFIXES = {".mp4", ".mov", ".webm", ".mkv"}
PREVIEW_COUNT = 8
ALLOW_PARTIAL = os.environ.get("PACKS_ALLOW_PARTIAL", "").strip() == "1"
FINAL_SALE_NOTE = accounts.FINAL_SALE_NOTE

router = APIRouter()


def _owned(cookie):
    user = accounts.user_or_none(cookie)
    return set(user["packs"]) if user else set()


def _require_unlocked(tier, cookie):
    if tier not in TIERS:
        raise HTTPException(404, "Unknown pack.")
    if tier not in _owned(cookie):
        raise HTTPException(402, "This pack is locked. Unlock it to download the clips.")


# ---------- the files ----------

def pack_files(tier):
    folder = PACKS_DIR / TIERS[tier]["dir"]
    if not folder.is_dir():
        return []
    return sorted(
        (p for p in folder.iterdir() if p.is_file() and not p.is_symlink() and p.suffix.lower() in VIDEO_SUFFIXES),
        key=lambda p: p.name.lower(),
    )


def _purchasable(tier, available):
    return available >= TIERS[tier]["clips"] or (ALLOW_PARTIAL and available > 0)


# ---------- thumbnails ----------

def _thumbnail(path, blurred):
    CACHE.mkdir(parents=True, exist_ok=True)
    stat = path.stat()
    key = hashlib.sha1(f"{path}|{stat.st_size}|{stat.st_mtime_ns}|{blurred}".encode()).hexdigest()[:20]
    target = CACHE / f"{key}.jpg"
    if target.exists():
        return target
    scale = "scale=240:-2,gblur=sigma=22,scale=240:-2" if blurred else "scale=360:-2"
    for seek in ("1", "0"):
        temporary = target.with_suffix(".tmp.jpg")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", seek, "-i", str(path), "-frames:v", "1", "-vf", scale,
                        "-q:v", "5", str(temporary)], stdin=subprocess.DEVNULL, timeout=60)
        if temporary.exists() and temporary.stat().st_size > 0:
            temporary.replace(target)
            return target
    raise HTTPException(404, "No preview available.")


# ---------- routes ----------

@router.get("/api/packs")
def list_packs(sc_uid: str | None = Cookie(None)):
    unlocked = _owned(sc_uid)
    packs = []
    for tier, info in TIERS.items():
        available = len(pack_files(tier))
        packs.append({
            "id": tier, "name": info["name"], "price_cents": info["cents"], "clips": info["clips"],
            "available": available, "purchasable": _purchasable(tier, available),
            "unlocked": tier in unlocked, "preview_count": min(PREVIEW_COUNT, available),
        })
    return {"packs": packs, "payments": any(accounts.checkout_urls()["packs"].values()), "final_sale_note": FINAL_SALE_NOTE}


@router.get("/api/packs/{tier}/thumb/{index}")
def thumb(tier: str, index: int, clear: int = 0, sc_uid: str | None = Cookie(None)):
    if tier not in TIERS:
        raise HTTPException(404, "Unknown pack.")
    files = pack_files(tier)
    unlocked = tier in _owned(sc_uid)
    if not 0 <= index < len(files) or (not unlocked and index >= PREVIEW_COUNT):
        raise HTTPException(404, "No such clip.")
    path = _thumbnail(files[index], blurred=not (unlocked and clear))
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@router.post("/api/packs/{tier}/checkout")
def checkout(tier: str, request: Request, response: Response, ack: str = Form(""), sc_uid: str | None = Cookie(None)):
    """Where to send the buyer: the Whop checkout URL for this pack, with their email filled in."""
    if tier not in TIERS:
        raise HTTPException(404, "Unknown pack.")
    if ack != "1":
        raise HTTPException(400, "Please confirm that you understand all digital clip sales are final.")
    info = TIERS[tier]
    if not _purchasable(tier, len(pack_files(tier))):
        raise HTTPException(409, f"The {info['name']} pack is not fully stocked yet, so it can't be sold right now.")
    user = accounts.user_for(sc_uid, request, response)
    if not user["email"]:
        raise HTTPException(400, "Add your email in the Account box first. It links your purchase to this account.")
    url = accounts.checkout_urls(user["email"])["packs"][tier]
    if not url:
        raise HTTPException(503, "Checkout is not set up on this server yet.")
    return {"url": url}


@router.get("/api/packs/{tier}/clips/{index}")
def one_clip(tier: str, index: int, download: int = 0, sc_uid: str | None = Cookie(None)):
    _require_unlocked(tier, sc_uid)
    files = pack_files(tier)
    if not 0 <= index < len(files):
        raise HTTPException(404, "No such clip.")
    path = files[index]
    media = "video/webm" if path.suffix.lower() == ".webm" else "video/mp4"
    return FileResponse(path, media_type=media, filename=path.name if download else None)


@router.get("/api/packs/{tier}/zip")
def pack_zip(tier: str, sc_uid: str | None = Cookie(None)):
    _require_unlocked(tier, sc_uid)
    files = pack_files(tier)
    if not files:
        raise HTTPException(404, "This pack has no clips yet.")
    CACHE.mkdir(parents=True, exist_ok=True)
    signature = hashlib.sha1("|".join(f"{p.name}:{p.stat().st_size}:{p.stat().st_mtime_ns}" for p in files).encode()).hexdigest()[:16]
    target = CACHE / f"{tier}_{signature}.zip"
    if not target.exists():
        temporary = target.with_suffix(".tmp")
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_STORED) as archive:
            for path in files:
                archive.write(path, path.name)
        temporary.replace(target)
    return FileResponse(target, media_type="application/zip", filename=f"streamcut_{tier}_pack.zip")
