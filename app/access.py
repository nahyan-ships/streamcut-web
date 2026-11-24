"""Paid access to the clipping tool: one Stripe Checkout payment for a clipping-package slot unlocks it.

Flow: POST /api/access/checkout -> Stripe -> GET /success?session_id=... (payment is verified with Stripe) ->
signed sc_access cookie -> POST /api/clip-job is allowed. Without the cookie /api/clip-job answers 402.
"""

import base64
import hmac
import re

from fastapi import APIRouter, Cookie, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
import json

from app import packs

router = APIRouter()
COOKIE = "sc_access"
PREFIX = "slot:"


def has_access(cookie):
    if not cookie or "." not in cookie:
        return False
    payload, signature = cookie.rsplit(".", 1)
    if not hmac.compare_digest(packs._sign(payload), signature):
        return False
    try:
        return base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode().startswith(PREFIX)
    except (ValueError, TypeError):
        return False


def _grant(response, request, session_id):
    payload = base64.urlsafe_b64encode((PREFIX + session_id).encode()).decode().rstrip("=")
    response.set_cookie(COOKIE, f"{payload}.{packs._sign(payload)}", max_age=60 * 60 * 24 * 365, httponly=True,
                        samesite="lax", secure=request.url.scheme == "https")


@router.get("/api/access")
def access_state(sc_access: str | None = Cookie(None)):
    return {"unlocked": has_access(sc_access), "payments": bool(packs.STRIPE_KEY), "dev_unlock": packs.DEV_UNLOCK,
            "slots": packs.slots_info()}


@router.post("/api/access/checkout")
def access_checkout(request: Request, ack: str = Form("")):
    if ack != "1":
        raise HTTPException(400, "Please confirm that you understand all sales are final.")
    if not packs.STRIPE_KEY:
        raise HTTPException(503, "Payments are not set up on this server yet.")
    slots = packs.slots_info()
    if slots["remaining"] <= 0:
        raise HTTPException(409, "All 50 clipping slots are taken.")
    session = packs.create_checkout_session(
        request, "StreamCut clipping package (1 slot)", slots["price_cents"], {"kind": "slot"}, "/success", "/#/app")
    return {"url": session["url"]}


@router.get("/success")
def success(request: Request, session_id: str = "", sc_access: str | None = Cookie(None)):
    """Stripe sends the buyer back here. The payment is checked with Stripe before anything unlocks."""
    if not re.fullmatch(r"cs_[A-Za-z0-9_]{10,200}", session_id) or not packs.STRIPE_KEY:
        raise HTTPException(400, "That payment link is not valid.")
    session = packs._stripe("GET", f"/checkout/sessions/{session_id}")
    if ((session.get("metadata") or {}).get("kind") != "slot" or session.get("payment_status") != "paid"
            or session.get("amount_subtotal") != packs.SLOT_PRICE_CENTS or session.get("currency") != "usd"):
        raise HTTPException(402, "That payment has not been completed.")
    if not packs.record_slot(session_id) and not has_access(sc_access):
        raise HTTPException(409, "That payment link has already been used.")
    response = RedirectResponse("/?paid=1#/app", status_code=303)
    _grant(response, request, session_id)
    return response


@router.post("/api/access/dev-unlock")
def access_dev_unlock(request: Request):
    """Local testing only. Disabled (404) unless PACKS_DEV_UNLOCK=1."""
    if not packs.DEV_UNLOCK:
        raise HTTPException(404, "Not found.")
    response = Response(json.dumps({"ok": True}), media_type="application/json")
    _grant(response, request, "dev")
    return response
