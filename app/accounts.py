"""Who is using the app: an anonymous account per browser (signed cookie), plus Whop checkout links."""

import hashlib
import hmac
import os
import secrets
from urllib.parse import urlencode

from fastapi import APIRouter, Cookie, Form, HTTPException, Request, Response

from app import db

# Set SECRET_KEY in production. Without it, accounts are signed with a key that changes on every restart.
SECRET = (os.environ.get("SECRET_KEY") or secrets.token_hex(32)).encode()
COOKIE = "sc_uid"
SLOTS_TOTAL = 60  # shown on the page; SLOTS_TAKEN (env) plus active paid members are subtracted
FINAL_SALE_NOTE = "All digital clip sales and bundles are final sale and non-refundable once unlocked or delivered."

router = APIRouter()


def _sign(payload):
    return hmac.new(SECRET, payload.encode(), hashlib.sha256).hexdigest()


def user_or_none(cookie):
    if not cookie or "." not in cookie:
        return None
    user_id, signature = cookie.rsplit(".", 1)
    if not hmac.compare_digest(_sign(user_id), signature):
        return None
    return db.get_user(user_id)


def user_for(cookie, request, response):
    """The caller's account, created (and the cookie set on `response`) on first use."""
    user = user_or_none(cookie)
    if user is None:
        user = db.new_user()
        response.set_cookie(COOKIE, f"{user['id']}.{_sign(user['id'])}", max_age=60 * 60 * 24 * 365 * 2, httponly=True,
                            samesite="lax", secure=request.url.scheme == "https")
    return user


def checkout_urls(email=None):
    """Whop checkout links from the environment, with the buyer's email added when we know it."""
    def build(name):
        url = os.environ.get(f"WHOP_CHECKOUT_URL_{name}", "").strip()
        if not url.startswith("https://"):
            return None
        if email:
            url += ("&" if "?" in url else "?") + urlencode({"email": email})
        return url
    return {
        "pro": build("PRO"), "agency": build("AGENCY"), "credits": build("CREDITS"),
        "packs": {tier: build(f"PACK_{tier.upper()}") for tier in ("starter", "intermediate", "expert")},
    }


def slots_info():
    try:
        base = int(os.environ.get("SLOTS_TAKEN", "0"))
    except ValueError:
        base = 0
    taken = max(0, min(SLOTS_TOTAL, base + db.paid_plan_count()))
    return {"total": SLOTS_TOTAL, "taken": taken, "remaining": SLOTS_TOTAL - taken}


def public_plans():
    return {
        "free_credits": db.FREE_CREDITS,
        "plans": {name: {"label": p["label"], "monthly_credits": p["monthly_credits"], "max_clips_per_job": p["max_clips_per_job"],
                         "max_video_minutes": p["max_video_minutes"], "live": p["live"]} for name, p in db.PLANS.items()},
        "credit_pack_size": int(os.environ.get("WHOP_CREDITS_PACK_SIZE", "50") or 50),
        "price_labels": {k: os.environ.get(f"WHOP_PRICE_LABEL_{k.upper()}", "").strip() for k in ("agency", "credits")},
        "slots": slots_info(),
    }


def me_payload(user):
    plan = db.PLANS.get(user["plan"], db.PLANS["free"])
    urls = checkout_urls(user["email"])
    return {
        "email": user["email"], "plan": user["plan"], "plan_label": plan["label"], "plan_status": user["plan_status"],
        "credits": user["credits"], "packs": user["packs"],
        "limits": {k: plan[k] for k in ("max_clips_per_job", "max_video_minutes", "live")},
        "checkout": {"pro": bool(urls["pro"]), "agency": bool(urls["agency"]), "credits": bool(urls["credits"])},
        **public_plans(),
    }


@router.get("/api/me")
def me(request: Request, response: Response, sc_uid: str | None = Cookie(None)):
    return me_payload(user_for(sc_uid, request, response))


@router.post("/api/account/email")
def set_email(request: Request, response: Response, email: str = Form(""), sc_uid: str | None = Cookie(None)):
    user = user_for(sc_uid, request, response)
    updated, error = db.claim_email(user["id"], email)
    if error:
        raise HTTPException(409 if "linked" in error or "purchases" in error else 400, error)
    if updated["id"] != user["id"]:
        response.set_cookie(
            COOKIE,
            f"{updated['id']}.{_sign(updated['id'])}",
            max_age=60 * 60 * 24 * 365 * 2,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
        )
    return me_payload(updated)


@router.post("/api/checkout/{item}")
def checkout(item: str, request: Request, response: Response, ack: str = Form(""), sc_uid: str | None = Cookie(None)):
    """Where to send the buyer: the Whop checkout URL for a plan or credit pack (email prefilled). Whop takes the payment."""
    if item not in ("pro", "agency", "credits"):
        raise HTTPException(404, "Unknown item.")
    if ack != "1":
        raise HTTPException(400, "Please confirm that you understand all sales are final.")
    user = user_for(sc_uid, request, response)
    if not user["email"]:
        raise HTTPException(400, "Add your email first. It links your purchase to this account.")
    url = checkout_urls(user["email"])[item]
    if not url:
        raise HTTPException(503, "Checkout is not set up on this server yet.")
    return {"url": url}