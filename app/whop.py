"""Whop webhook: POST /webhook/whop

Whop signs each delivery with the Standard Webhooks scheme: HMAC-SHA256 over "<webhook-id>.<webhook-timestamp>.<raw body>",
base64, sent as "v1,<signature>" in the webhook-signature header. The secret (WHOP_WEBHOOK_SECRET, starts with ws_) is used as issued.

Events handled:
  membership.went_valid    a Pro/Agency membership started: upgrade the user and add that plan's monthly credits
  membership.went_invalid  it ended: back to Free (credits already earned are kept)
  payment.succeeded        a one-time credit pack adds credits; a premade pack unlocks; a subscription renewal adds the
                           monthly credits (and upgrades, if the membership event has not arrived yet)

Which of your Whop products is which comes from WHOP_IDS_* (comma-separated prod_ or plan_ ids), see .env.example.
"""

import base64
import hashlib
import hmac
import json
import os
import time

from fastapi import APIRouter, HTTPException, Request

from app import db

router = APIRouter()
TOLERANCE_SECONDS = 300
PACK_TIERS = ("starter", "intermediate", "expert")


def _ids(name):
    return {part.strip() for part in os.environ.get(name, "").split(",") if part.strip()}


def _kinds():
    kinds = {"pro": _ids("WHOP_IDS_PRO"), "agency": _ids("WHOP_IDS_AGENCY"), "credits": _ids("WHOP_IDS_CREDITS")}
    for tier in PACK_TIERS:
        kinds[f"pack:{tier}"] = _ids(f"WHOP_IDS_PACK_{tier.upper()}")
    return kinds


def verify_signature(raw_body, headers, secret, now=None):
    """True only for a correctly signed, recent delivery."""
    message_id = headers.get("webhook-id", "")
    timestamp = headers.get("webhook-timestamp", "")
    header = headers.get("webhook-signature", "")
    if not (secret and message_id and timestamp and header):
        return False
    try:
        if abs((now or time.time()) - int(timestamp)) > TOLERANCE_SECONDS:
            return False
    except ValueError:
        return False
    signed = f"{message_id}.{timestamp}.".encode() + raw_body
    keys = [secret.encode()]
    if secret.startswith("whsec_"):  # the generic Standard Webhooks form, in case a secret in that format is used
        try:
            keys.append(base64.b64decode(secret[6:]))
        except ValueError:
            pass
    candidates = {base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode() for key in keys}
    for part in header.split():
        version, _, signature = part.partition(",")
        if version == "v1" and any(hmac.compare_digest(signature, candidate) for candidate in candidates):
            return True
    return False


def _obj(value):
    return value if isinstance(value, dict) else {}


def extract(data):
    """Pull what we need from either payload shape (nested objects, or flat *_id fields)."""
    data = _obj(data)
    user, product, plan = _obj(data.get("user")), _obj(data.get("product")), _obj(data.get("plan"))
    membership = data.get("membership")
    email = user.get("email") or data.get("email") or data.get("user_email")
    whop_user = user.get("id") or data.get("user_id") or (data["user"] if isinstance(data.get("user"), str) else None)
    ids = {value for value in (
        product.get("id"), plan.get("id"), data.get("product_id"), data.get("plan_id"),
        data["product"] if isinstance(data.get("product"), str) else None,
        data["plan"] if isinstance(data.get("plan"), str) else None) if isinstance(value, str) and value}
    return {
        "email": db.normalize_email(email), "whop_user": whop_user if isinstance(whop_user, str) else None, "ids": ids,
        "id": data.get("id"),
        "membership_id": (membership.get("id") if isinstance(membership, dict) else membership if isinstance(membership, str) else data.get("membership_id")),
        "billing_reason": data.get("billing_reason"),
    }


def _kind_of(ids):
    for kind, wanted in _kinds().items():
        if wanted & ids:
            return kind
    return None


def _grant_plan(user, plan, membership_id, add_monthly):
    if add_monthly:
        db.add_credits(user["id"], db.PLANS[plan]["monthly_credits"])
    db.set_plan(user["id"], plan, "active", membership_id or user["plan_ref"])


def handle_event(event_type, data):
    """Apply one verified event. Returns a short result string for the log and the response."""
    info = extract(data)
    kind = _kind_of(info["ids"])
    if kind is None:
        return "ignored: product not configured in WHOP_IDS_*"
    user = db.ensure_for_event(info["email"], info["whop_user"])
    if user is None:
        return "ignored: no email or known Whop user on the event"
    db.set_whop_user(user["id"], info["whop_user"])
    plan_kind = kind in ("pro", "agency")

    if event_type == "membership.went_valid":
        if not plan_kind:
            return "ignored: one-time products are handled on payment.succeeded"
        if user["plan"] == kind and user["plan_status"] == "active" and user["plan_ref"] == info["id"]:
            return "already active"
        _grant_plan(user, kind, info["id"], add_monthly=True)
        return f"upgraded to {kind}"

    if event_type == "membership.went_invalid":
        if not plan_kind:
            return "ignored: not a plan membership"
        if user["plan"] == kind and (not user["plan_ref"] or user["plan_ref"] == info["id"]):
            db.set_plan(user["id"], "free", "ended", None)
            return "downgraded to free"
        return "ignored: user is on a different membership"

    if event_type == "payment.succeeded":
        if plan_kind:
            if user["plan"] != kind or user["plan_status"] != "active" or (info["membership_id"] and user["plan_ref"] != info["membership_id"]):
                _grant_plan(user, kind, info["membership_id"], add_monthly=True)  # payment arrived before the membership event
                return f"upgraded to {kind}"
            if info["billing_reason"] == "subscription_cycle":
                db.add_credits(user["id"], db.PLANS[kind]["monthly_credits"])
                return "renewal credits added"
            return "already active"
        if kind == "credits":
            amount = int(os.environ.get("WHOP_CREDITS_PACK_SIZE", "50") or 50)
            db.add_credits(user["id"], amount)
            return f"added {amount} credits"
        db.grant_pack(user["id"], kind.split(":", 1)[1])
        return f"unlocked {kind}"
    return "ignored: event not handled"


@router.post("/webhook/whop")
async def whop_webhook(request: Request):
    secret = os.environ.get("WHOP_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise HTTPException(503, "Webhook secret is not configured.")
    raw = await request.body()
    if not verify_signature(raw, request.headers, secret):
        raise HTTPException(401, "Invalid signature.")
    try:
        event = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "Body is not JSON.")
    event_type = event.get("type") or event.get("action") or ""
    data = event.get("data")
    if not db.record_event(request.headers["webhook-id"], event_type):
        return {"ok": True, "result": "duplicate delivery"}
    payment_id = _obj(data).get("id") if event_type == "payment.succeeded" else None
    if payment_id and not db.record_event(f"payment:{payment_id}", event_type):
        return {"ok": True, "result": "payment already processed"}
    try:
        result = handle_event(event_type, data)
    except Exception as error:  # a 5xx makes Whop retry; the duplicate guard above would then skip it, so forget this id
        print(f"Whop webhook {event_type} failed: {error!r}", flush=True)
        db.forget_event(request.headers["webhook-id"], f"payment:{payment_id}" if payment_id else "")
        raise HTTPException(500, "Could not process the event.")
    print(f"Whop webhook {event_type}: {result}", flush=True)
    return {"ok": True, "result": result}
