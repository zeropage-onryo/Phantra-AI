"""
Mail to the studio's OWNER (2026-12-25): "someone applied", and nothing else
yet. Not mail to customers -- sign-in codes and receipts are Supabase's and
Stripe's.

Resend's HTTPS API, one POST. Two settings turn it on:

    RESEND_API_KEY        a sending key for the verified phantra.ai domain
    PHANTRA_OWNER_EMAIL   where it goes (comma-separated for more than one)
    PHANTRA_MAIL_FROM     optional; "Phantra <reply@phantra.ai>" by default

Unset, or refused, or timed out: `send` returns False and logs one line. It
never raises, because the thing it reports has already been saved and a mail
problem must not turn a good application into an error page.
"""
from __future__ import annotations

import os
from typing import Optional

import httpx

API_URL = "https://api.resend.com/emails"
DEFAULT_FROM = "Phantra <reply@phantra.ai>"


def recipients() -> list[str]:
    raw = os.environ.get("PHANTRA_OWNER_EMAIL") or ""
    return [a.strip() for a in raw.split(",") if a.strip()]


def configured() -> bool:
    return bool(os.environ.get("RESEND_API_KEY") and recipients())


def _post(payload: dict, key: str) -> int:
    """The one network call, and the seam the tests patch."""
    with httpx.Client(timeout=10) as client:
        return client.post(API_URL, json=payload,
                           headers={"Authorization": f"Bearer {key}"}).status_code


def send(subject: str, text: str, *, reply_to: Optional[str] = None) -> bool:
    """Plain text on purpose: what it quotes was typed by a stranger."""
    if not configured():
        print("[owner-mail] not sent: RESEND_API_KEY / PHANTRA_OWNER_EMAIL not set", flush=True)
        return False
    payload = {"from": os.environ.get("PHANTRA_MAIL_FROM") or DEFAULT_FROM,
               "to": recipients(), "subject": " ".join(subject.split())[:200], "text": text}
    if reply_to:
        payload["reply_to"] = reply_to
    try:
        status = _post(payload, os.environ["RESEND_API_KEY"])
    except Exception as e:  # noqa: BLE001 -- see the module docstring
        print(f"[owner-mail] FAILED: {type(e).__name__}", flush=True)
        return False
    if status >= 300:
        print(f"[owner-mail] FAILED: Resend answered {status}", flush=True)
        return False
    return True
