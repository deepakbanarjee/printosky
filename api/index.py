"""
PRINTOSKY — Vercel Python Serverless Webhook
=============================================
Handles:
  GET  /whatsapp-webhook  → Meta webhook verification challenge
  POST /whatsapp-webhook  → Incoming WhatsApp messages (text + media)
  POST /webhook/razorpay  → Razorpay payment confirmations
  GET  /                  → Health check

Differences from webhook_receiver.py (store PC):
  - No daemon threads — synchronous processing (serverless constraint)
  - SQLite → Supabase via db_cloud.py
  - File writes → Supabase Storage via db_cloud.upload_file()
  - Port 3003 bot relay → direct whatsapp_bot.handle_message() call
"""

import sys
import os

# Ensure repo root is on the path so sibling modules (whatsapp_bot, db_cloud, etc.) import.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# Load .env for local dev; Vercel injects env vars natively in production.
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(_ROOT, ".env"))
except ImportError:
    pass

import hmac
import hashlib
import json
import logging
import re
import time
import collections
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s")
logger = logging.getLogger("api.webhook")

# ── Bypass rate limiter — max 5 wrong attempts per IP per 15 min ─────────────
_bypass_attempts: dict = collections.defaultdict(list)  # ip → [timestamp, ...]
_BYPASS_MAX_ATTEMPTS = 5
_BYPASS_WINDOW_SEC   = 900  # 15 minutes

def _check_bypass_rate_limit(ip: str) -> bool:
    """Return True if the IP is allowed, False if rate-limited."""
    now = time.time()
    attempts = _bypass_attempts[ip]
    # Drop attempts older than the window
    _bypass_attempts[ip] = [t for t in attempts if now - t < _BYPASS_WINDOW_SEC]
    return len(_bypass_attempts[ip]) < _BYPASS_MAX_ATTEMPTS

def _record_bypass_failure(ip: str) -> None:
    _bypass_attempts[ip].append(time.time())

# ── Config (from env vars set in Vercel dashboard) ───────────────────────────
META_APP_SECRET           = os.environ.get("META_APP_SECRET", "")
META_WEBHOOK_VERIFY_TOKEN = os.environ.get("META_WEBHOOK_VERIFY_TOKEN", "PrintoskyMeta2026")
META_SYSTEM_USER_TOKEN    = os.environ.get("META_SYSTEM_USER_TOKEN", "")
GRAPH_API_BASE            = "https://graph.facebook.com/v21.0"

FILE_MIME_TYPES = {
    "application/pdf":                                                          ".pdf",
    "application/msword":                                                       ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-powerpoint":                                            ".ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.ms-excel":                                                 ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":       ".xlsx",
    "image/jpeg": ".jpg",
    "image/png":  ".png",
    "image/gif":  ".gif",
    "image/webp": ".webp",
}


# ── Signature helpers ─────────────────────────────────────────────────────────

def _verify_meta_sig(body: bytes, sig_header: str) -> bool:
    if not META_APP_SECRET:
        logger.error("META_APP_SECRET not configured — rejecting all webhooks")
        return False
    if not sig_header.startswith("sha256="):
        return False
    expected = hmac.new(META_APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig_header[7:])


# ── Meta media download ───────────────────────────────────────────────────────

def _download_meta_media(media_id: str) -> bytes | None:
    """Two-step Meta Graph API media fetch (URL lookup then binary download)."""
    try:
        req = urllib.request.Request(
            f"{GRAPH_API_BASE}/{media_id}",
            headers={"Authorization": f"Bearer {META_SYSTEM_USER_TOKEN}"},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            info = json.loads(r.read())
        url = info.get("url", "")
        if not url:
            logger.error(f"No download URL for media_id {media_id}")
            return None
        req2 = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {META_SYSTEM_USER_TOKEN}"},
        )
        with urllib.request.urlopen(req2, timeout=55) as r2:
            return r2.read()
    except Exception as e:
        logger.error(f"Media download error for {media_id}: {e}")
        return None


# ── Message processors ────────────────────────────────────────────────────────

# ── Referral tracking ────────────────────────────────────────────────────────

def _normalize_phone(p: str) -> str:
    """Canonicalize a WhatsApp phone to digits-only Indian format (91XXXXXXXXXX).

    Strips '@c.us', '@lid', '@s.whatsapp.net' suffixes, removes non-digits,
    auto-prepends '91' for bare 10-digit Indian numbers. Returns '' if empty.
    """
    if not p:
        return ""
    s = str(p).replace("@c.us", "").replace("@lid", "").replace("@s.whatsapp.net", "").strip()
    digits = "".join(c for c in s if c.isdigit())
    if len(digits) == 10:  # bare Indian mobile
        digits = "91" + digits
    return digits


def _capture_referral_code(phone: str, text: str) -> None:
    """If text starts with ref_CODE, store the code in bot_sessions (first time only)."""
    from db_cloud import _client
    m = re.match(r'^ref_(\w{1,30})', text.strip(), re.IGNORECASE)
    if not m:
        return
    code = m.group(1).upper()
    phone = _normalize_phone(phone)
    if not phone:
        return
    try:
        existing = _client().table("bot_sessions").select("referral_code").eq("phone", phone).execute()
        if existing.data and existing.data[0].get("referral_code"):
            return  # already tagged — don't overwrite
        _client().table("bot_sessions").upsert({"phone": phone, "referral_code": code}).execute()
        logger.info(f"Referral code {code!r} captured for {phone}")
    except Exception as e:
        logger.error(f"_capture_referral_code error for {phone}: {e}")


def _credit_referrer(phone: str, order_id: str) -> None:
    """Insert a referral_credits row if this customer arrived via a ref link."""
    from db_cloud import _client
    phone = _normalize_phone(phone)
    if not phone or not order_id:
        return
    try:
        row = _client().table("bot_sessions").select("referral_code").eq("phone", phone).execute()
        if not row.data:
            return
        code = (row.data[0].get("referral_code") or "").strip()
        if not code:
            return
        # Idempotency: skip if a credit already exists for this (code, order_id)
        dup = _client().table("referral_credits").select("id").eq("referrer_code", code).eq("order_id", order_id).execute()
        if dup.data:
            logger.info(f"Referral credit already exists for {code} / {order_id} — skipping")
            return
        # Look up campaign-specific credit amount; default 20 for regular referrers
        ref_row = _client().table("referrers").select("credit_amount").eq("code", code).execute()
        credit_amount = int((ref_row.data[0].get("credit_amount") or 20) if ref_row.data else 20)

        if credit_amount < 0:
            # Negative amount indicates a dynamic percentage credit (e.g. -10 represents 10%)
            pct = abs(credit_amount)
            order_total = 0.0
            from db_cloud import get_batch, get_job
            batch = get_batch(order_id)
            if batch and batch.get("total_amount") is not None:
                order_total = float(batch["total_amount"])
            else:
                job = get_job(order_id)
                if job and job.get("amount_collected") is not None:
                    order_total = float(job["amount_collected"])
                elif job and job.get("amount_quoted") is not None:
                    order_total = float(job["amount_quoted"])
            credit_amount = max(0, int(round(order_total * (pct / 100.0))))
            logger.info(f"Dynamic referral percentage: {pct}% of {order_total} -> {credit_amount} INR")

        _client().table("referral_credits").insert({
            "referrer_code": code,
            "customer_phone": phone,
            "order_id": order_id,
            "amount_inr": credit_amount,
        }).execute()
        logger.info(f"Referral credit Rs.{credit_amount} logged -> {code!r} for order {order_id}")
    except Exception as e:
        logger.error(f"_credit_referrer error for {phone} / {order_id}: {e}")


def _report_ad_conversion(phone: str, order_id: str, amount: float) -> None:
    """Tell Meta this payment came from the ad it sold us (SCHEMA v43).

    Called for EVERY paid order, not just ad arrivals: meta_capi decides, from
    the stored ctwa_clid, whether there is anything to report, and says nothing
    when there is not. Until this existed the click id was stored and never
    sent, so Meta's only feedback was the click -- which is precisely why the
    campaign kept buying cheap clicks that never bought anything.

    Best-effort by construction: report_purchase never raises, and this guard
    covers the import itself. A customer's payment is not failing over an ad
    platform.
    """
    try:
        from meta_capi import report_purchase
        report_purchase(_normalize_phone(phone), order_id, amount)
    except Exception as e:
        logger.error(f"_report_ad_conversion error for {phone} / {order_id}: {e}")


def _maybe_credit_note_uploader(job: dict) -> None:
    """Credit the notes uploader when a marketplace-sourced print job is paid.

    Triggered from _process_razorpay_payment after update_job_paid().
    Only fires when job's file_name starts with "[NOTE-" (set at job-creation
    time when a customer prints a marketplace note).
    Pattern: "[NOTE-YYYYMMDD-XXXX] <title>.pdf"
    """
    import re as _re
    from db_cloud import get_note, wallet_add_credit, NOTE_CREDIT_PAISE_PER_PAGE

    file_name = (job.get("file_name") or job.get("filename") or "")
    m = _re.match(r"^\[NOTE-([A-Z0-9\-]+)\]", file_name)
    if not m:
        return

    note_code = m.group(1)
    note = get_note(note_code)
    if not note:
        logger.warning("_maybe_credit_note_uploader: note %s not found", note_code)
        return

    uploader_phone = note.get("uploader_phone", "")
    pages = int(note.get("page_count") or 0)
    credit_paise = pages * NOTE_CREDIT_PAISE_PER_PAGE
    job_id = job.get("job_id") or job.get("id") or ""

    if uploader_phone and credit_paise > 0:
        ok = wallet_add_credit(note_code, uploader_phone, job_id, pages, credit_paise)
        if ok:
            logger.info(
                "Notes credit ₹%.2f → %s for %s (job %s)",
                credit_paise / 100, uploader_phone, note_code, job_id,
            )
        else:
            logger.error(
                "wallet_add_credit failed for %s / %s", uploader_phone, note_code
            )


# ── Notes website auth + upload handlers ─────────────────────────────────────

WA_STORE_NUMBER = "919495706405"


def _notes_auth(h) -> tuple[str | None, str | None]:
    """Validate Authorization header. Returns (identity, None) or (None, error_msg).

    Accepts two token types:
      1. WhatsApp OTP web_token (issued by /auth/wa-otp/verify) — identity = phone
      2. Supabase JWT (Google / email magic link) — identity = email
    """
    auth = h.headers.get("Authorization", "").strip()
    if not auth.startswith("Bearer "):
        return None, "Authorization required"
    token = auth[7:].strip()
    if not token:
        return None, "Empty token"

    # Try WhatsApp OTP token first (fast — DB lookup only)
    try:
        from db_cloud import get_otp_session_by_web_token
        otp_sess = get_otp_session_by_web_token(token)
        if otp_sess:
            return otp_sess.get("phone", ""), None
    except Exception as _e:
        logger.error("_notes_auth OTP check error: %s", _e)

    # Try Supabase JWT (Google / email magic link)
    try:
        from db_cloud import _client
        user_resp = _client().auth.get_user(token)
        if user_resp and getattr(user_resp, "user", None):
            return user_resp.user.email or "", None
    except Exception as _e:
        logger.debug("_notes_auth Supabase check: %s", _e)

    return None, "Invalid or expired token"


def _mask_phone(phone: str) -> str:
    """Mask a phone for display: keep last 4 digits."""
    p = (phone or "").strip()
    return p if len(p) <= 4 else "•••• •••• " + p[-4:]


def _resolve_account(h) -> dict:
    """Resolve the Authorization header to a canonical, phone-anchored account.

    Phone is the real customer identity (wallet, credits, print jobs are all
    keyed on it). Two ways in:
      • WhatsApp OTP web_token  → phone is known and verified.
      • Supabase JWT (Google/email) → email known; phone only if they've linked
        one. Until then needs_phone_link=True and phone-keyed features are blocked.

    Returns a dict:
      {ok: False, error: str}                                  on auth failure, or
      {ok: True, kind: 'phone'|'email', phone: str|None,
       email: str|None, name: str, needs_phone_link: bool}
    """
    auth = h.headers.get("Authorization", "").strip()
    if not auth.startswith("Bearer "):
        return {"ok": False, "error": "Authorization required"}
    token = auth[7:].strip()
    if not token:
        return {"ok": False, "error": "Empty token"}

    # WhatsApp OTP web_token → phone (verified)
    try:
        from db_cloud import get_otp_session_by_web_token
        sess = get_otp_session_by_web_token(token)
        if sess:
            return {
                "ok": True, "kind": "phone",
                "phone": sess.get("phone", ""), "email": None,
                "name": "", "needs_phone_link": False,
            }
    except Exception as _e:
        logger.error("_resolve_account OTP check: %s", _e)

    # Supabase JWT (Google / email magic link) → email, plus linked phone if any
    try:
        from db_cloud import _client, get_linked_phone
        user_resp = _client().auth.get_user(token)
        user = getattr(user_resp, "user", None) if user_resp else None
        if user:
            email = (user.email or "").lower()
            meta = getattr(user, "user_metadata", None) or {}
            name = meta.get("full_name") or meta.get("name") or ""
            phone = get_linked_phone(email) if email else None
            return {
                "ok": True, "kind": "email",
                "phone": phone, "email": email, "name": name,
                "needs_phone_link": not bool(phone),
            }
    except Exception as _e:
        logger.debug("_resolve_account Supabase check: %s", _e)

    return {"ok": False, "error": "Invalid or expired token"}


def _handle_account_summary(h, body: bytes) -> None:
    """POST /account/summary — the personal space payload for the logged-in user.

    Returns wallet balance, the user's own uploaded notes (any status, with
    per-note earnings) and subscription status. If the account is a Google/email
    login without a linked phone, returns needs_phone_link=True instead.
    """
    acct = _resolve_account(h)
    if not acct.get("ok"):
        _json_response(h, 401, {"error": acct.get("error", "Unauthorized")})
        return

    if acct.get("needs_phone_link"):
        _json_response(h, 200, {
            "needs_phone_link": True,
            "kind": acct["kind"],
            "email": acct.get("email"),
            "name": acct.get("name") or "",
        })
        return

    phone = acct["phone"]
    try:
        from db_cloud import (
            wallet_balance, list_notes_by_uploader, note_subscription_status,
            list_jobs_by_sender,
        )
        balance_paise = wallet_balance(phone)
        notes = list_notes_by_uploader(phone)
        sub = note_subscription_status(phone)
        orders = list_jobs_by_sender(phone, limit=20)

        out_notes = []
        for n in notes:
            pages = int(n.get("page_count") or 0)
            prints = int(n.get("print_count") or 0)
            out_notes.append({
                "note_code":   n.get("note_code"),
                "title":       n.get("title"),
                "category":    n.get("category"),
                "subject":     n.get("subject"),
                "status":      n.get("status"),
                "page_count":  pages,
                "print_count": prints,
                "earned_rs":   round(prints * pages * 10 / 100, 2),
            })

        out_orders = []
        for j in orders:
            out_orders.append({
                "job_id":      j.get("job_id"),
                "placed_at":   j.get("received_at"),
                "filename":    j.get("filename"),
                "status":      j.get("status") or "Pending",
                "pages":       int(j.get("page_count") or 0),
                "copies":      int(j.get("copies") or 1),
                "colour":      j.get("colour") or "",
                "finishing":   j.get("finishing") or "",
                "amount_rs":   round(float(j.get("amount_collected") or j.get("amount_quoted") or 0), 2),
                "pickup_code": j.get("pickup_code") or "",
                "delivery":    int(j.get("delivery") or 0),
            })

        _json_response(h, 200, {
            "needs_phone_link": False,
            "kind":         acct["kind"],
            "phone_masked": _mask_phone(phone),
            "name":         acct.get("name") or "",
            "wallet_rs":    round(balance_paise / 100, 2),
            "notes":        out_notes,
            "orders":       out_orders,
            "subscription": sub or {},
        })
    except Exception as exc:
        logger.error("account/summary error: %s", exc)
        _json_response(h, 500, {"error": "Internal error"})


def _handle_account_link_phone(h, body: bytes) -> None:
    """POST /account/link-phone/verify — link a verified phone to an email account.

    The user logged in with Google/email (Authorization = Supabase JWT), then
    verified a WhatsApp number via the OTP flow. Body: { request_token, otp }.
    On success the email is permanently anchored to that phone.
    """
    acct = _resolve_account(h)
    if not acct.get("ok"):
        _json_response(h, 401, {"error": acct.get("error", "Unauthorized")})
        return
    if acct.get("kind") != "email" or not acct.get("email"):
        _json_response(h, 400, {"error": "Only Google/email accounts link a phone"})
        return
    try:
        payload = json.loads(body) if body else {}
        req_token = (payload.get("request_token") or "").strip().upper()
        otp = (payload.get("otp") or "").strip()
        if not req_token or not otp:
            _json_response(h, 400, {"error": "request_token and otp required"})
            return
        from db_cloud import verify_otp_session, link_account_email
        sess = verify_otp_session(req_token, otp)
        if not sess:
            _json_response(h, 401, {"error": "Invalid or expired OTP"})
            return
        phone = sess["phone"]
        if not link_account_email(acct["email"], phone, acct.get("name")):
            _json_response(h, 500, {"error": "Could not link account"})
            return
        _json_response(h, 200, {"phone": phone, "phone_masked": _mask_phone(phone), "linked": True})
    except Exception as exc:
        logger.error("account/link-phone error: %s", exc)
        _json_response(h, 500, {"error": "Internal error"})


def _handle_account_referral(h, body: bytes) -> None:
    """POST /account/referral — the logged-in user's Refer & Earn payload.

    Get-or-creates the user's referrer code (keyed on their canonical phone),
    then returns the share link, unredeemed credit balance, and how many
    friends they've referred. Reuses the existing referrers/referral_credits
    engine — just surfaces it to the account hub instead of WhatsApp-only.
    """
    acct = _resolve_account(h)
    if not acct.get("ok"):
        _json_response(h, 401, {"error": acct.get("error", "Unauthorized")})
        return
    if acct.get("needs_phone_link"):
        _json_response(h, 403, {"error": "link_phone_required", "needs_phone_link": True})
        return
    phone = acct["phone"]
    try:
        import random as _r, string as _s
        from db_cloud import _client
        sb = _client()

        # get-or-create the referrer code for this phone (label = canonical phone)
        existing = sb.table("referrers").select("code").eq("label", phone).execute()
        if existing.data:
            code = existing.data[0]["code"]
        else:
            code = None
            tail = phone[-4:] if len(phone) >= 4 else phone.rjust(4, "0")
            for _ in range(10):
                candidate = "REF" + tail + "".join(_r.choices(_s.ascii_uppercase, k=2))
                hit = sb.table("referrers").select("code").eq("code", candidate).execute()
                if not hit.data:
                    sb.table("referrers").insert({
                        "code": candidate,
                        "label": phone,
                        "platform": "web_account",
                    }).execute()
                    code = candidate
                    break
            if not code:
                _json_response(h, 500, {"error": "Could not create referral code"})
                return

        # balance (unredeemed credits) + distinct friends referred
        rows = (
            sb.table("referral_credits")
            .select("amount_inr,customer_phone,redeemed_at")
            .eq("referrer_code", code)
            .execute()
        )
        data = rows.data or []
        balance = sum(int(c.get("amount_inr") or 0) for c in data if not c.get("redeemed_at"))
        referred = len({c.get("customer_phone") for c in data if c.get("customer_phone")})

        _json_response(h, 200, {
            "code": code,
            "share_link": f"https://wa.me/{WA_STORE_NUMBER}?text=ref_{code}",
            "balance_inr": balance,
            "referred_count": referred,
        })
    except Exception as exc:
        logger.error("account/referral error: %s", exc)
        _json_response(h, 500, {"error": "Internal error"})


def _handle_wa_otp_request(h, body: bytes) -> None:
    """POST /auth/wa-otp/request — generate request token, return WhatsApp deep link."""
    import secrets as _sec
    try:
        payload = json.loads(body) if body else {}
        phone_raw = (payload.get("phone") or "").strip().replace("+", "").replace(" ", "").replace("-", "")
        if not phone_raw or len(phone_raw) < 10:
            _json_response(h, 400, {"error": "Valid phone number required"})
            return
        phone = ("91" + phone_raw) if len(phone_raw) == 10 else phone_raw
        req_token = "REQ-" + _sec.token_hex(4).upper()
        from db_cloud import create_otp_session
        if not create_otp_session(phone, req_token):
            _json_response(h, 500, {"error": "Session creation failed"})
            return
        wa_link = f"https://wa.me/{WA_STORE_NUMBER}?text=GETOTP+{req_token}"
        _json_response(h, 200, {"request_token": req_token, "wa_link": wa_link, "expires_in": 600})
    except Exception as exc:
        logger.error("wa-otp/request error: %s", exc)
        _json_response(h, 500, {"error": "Internal error"})


def _handle_wa_otp_verify(h, body: bytes) -> None:
    """POST /auth/wa-otp/verify — verify OTP, return web_token."""
    try:
        payload = json.loads(body) if body else {}
        req_token = (payload.get("request_token") or "").strip().upper()
        otp = (payload.get("otp") or "").strip()
        if not req_token or not otp:
            _json_response(h, 400, {"error": "request_token and otp required"})
            return
        from db_cloud import verify_otp_session
        session = verify_otp_session(req_token, otp)
        if not session:
            _json_response(h, 401, {"error": "Invalid or expired OTP"})
            return
        _json_response(h, 200, {"web_token": session["web_token"], "phone": session["phone"]})
    except Exception as exc:
        logger.error("wa-otp/verify error: %s", exc)
        _json_response(h, 500, {"error": "Internal error"})


def _gen_note_code() -> str:
    """Generate NOTE-YYYYMMDD-XXXX.

    Inlined here (mirrors handlers_notes._gen_note_code) so the web upload path
    has ZERO dependency on the handlers_notes sibling module — @vercel/python
    does not reliably bundle lazily-imported siblings, which made reserve throw
    ModuleNotFoundError in production.
    """
    import random as _r, string as _s
    from datetime import timezone as _tz
    date_part = datetime.now(_tz.utc).strftime("%Y%m%d")
    suffix = "".join(_r.choices(_s.ascii_uppercase + _s.digits, k=4))
    return f"NOTE-{date_part}-{suffix}"


def _handle_notes_reserve(h, body: bytes) -> None:
    """POST /notes/reserve — generate note_code and Supabase signed upload URL.

    Returns { note_code, upload_url, storage_path } so the browser can upload
    the PDF directly to Supabase Storage (bypasses Vercel 4.5MB limit).
    """
    acct = _resolve_account(h)
    if not acct.get("ok"):
        _json_response(h, 401, {"error": acct.get("error", "Unauthorized")})
        return
    if acct.get("needs_phone_link"):
        _json_response(h, 403, {"error": "link_phone_required", "needs_phone_link": True})
        return
    try:
        from db_cloud import _client, NOTES_BUCKET
        note_code = _gen_note_code()
        storage_path = f"notes/{note_code}.pdf"
        result = _client().storage.from_(NOTES_BUCKET).create_signed_upload_url(storage_path)
        signed_url = result.get("signedURL") or result.get("signed_url") or ""
        if not signed_url:
            _json_response(h, 500, {"error": "Could not generate upload URL"})
            return
        _json_response(h, 200, {
            "note_code": note_code,
            "upload_url": signed_url,
            "storage_path": storage_path,
        })
    except Exception as exc:
        import traceback as _tb
        logger.error("notes/reserve error: %s\n%s", exc, _tb.format_exc())
        _json_response(h, 500, {"error": "Internal error"})


def _handle_notes_submit(h, body: bytes) -> None:
    """POST /notes/submit — create the note row after PDF is uploaded to Supabase.

    Body: { note_code, storage_path, title, category, subject, page_count, attests }
    """
    acct = _resolve_account(h)
    if not acct.get("ok"):
        _json_response(h, 401, {"error": acct.get("error", "Unauthorized")})
        return
    if acct.get("needs_phone_link"):
        _json_response(h, 403, {"error": "link_phone_required", "needs_phone_link": True})
        return
    try:
        payload = json.loads(body) if body else {}
        note_code    = (payload.get("note_code") or "").strip()
        storage_path = (payload.get("storage_path") or "").strip()
        title        = (payload.get("title") or "").strip()
        category     = (payload.get("category") or "").strip()
        subject      = (payload.get("subject") or "").strip()
        page_count   = int(payload.get("page_count") or 0)
        attests      = bool(payload.get("attests", False))
        if not all([note_code, storage_path, title, category, subject]) or page_count < 1:
            _json_response(h, 400, {"error": "All fields required; page_count must be > 0"})
            return
        if not attests:
            _json_response(h, 400, {"error": "You must attest these are your original notes"})
            return

        # Uploader is always anchored to the canonical phone (credits pay a phone).
        from db_cloud import create_note
        row = create_note(
            note_code=note_code,
            uploader_phone=acct["phone"],
            title=title,
            category=category,
            subject=subject,
            page_count=page_count,
            storage_path=storage_path,
            attests=attests,
        )
        if not row:
            _json_response(h, 500, {"error": "Failed to save note"})
            return

        potential_rs = page_count * 10 / 100
        _json_response(h, 200, {
            "note_code": note_code,
            "page_count": page_count,
            "potential_credit_rs": round(potential_rs, 2),
            "status": "pending",
        })
    except Exception as exc:
        logger.error("notes/submit error: %s", exc)
        _json_response(h, 500, {"error": "Internal error"})


def _send_credits_balance(phone: str) -> None:
    """Reply to a 'MY CREDITS' message with the customer's referral store-credit balance."""
    from db_cloud import _client
    from whatsapp_notify import _send
    raw_phone = phone
    phone = _normalize_phone(phone)
    if not phone:
        return
    try:
        # Mint on demand. The "Print your Thesis for Rs.0" ad tells people to
        # text MY CREDITS and get their share link "in 10 seconds"; before this,
        # a first-time sender was told to go buy something and leave a 5-star
        # review first, so every single person who followed the ad hit a wall.
        from db_cloud import ensure_referral_code
        code = ensure_referral_code(phone)
        if not code:
            logger.error("MY CREDITS: could not mint a referral code for %s", phone)
            _alert_ops(
                f"Referral code not minted ({phone})",
                f"\u26a0\ufe0f {phone} texted MY CREDITS and we could not give them a "
                f"share link. This is the click-to-WhatsApp ad's call to action, so "
                f"the click is paid for and wasted. Check SUPABASE keys and the "
                f"referrers table.",
            )
            _send(raw_phone,
                  "Sorry - we couldn't set up your share link just now. "
                  "Please try again in a minute, or reply AGENT and we'll sort it out.")
            return
        # Sum unredeemed credits only.
        credits = (_client().table("referral_credits")
                            .select("amount_inr")
                            .eq("referrer_code", code)
                            .is_("redeemed_at", "null")
                            .execute())
        balance = sum(int(row.get("amount_inr") or 0) for row in (credits.data or []))
        from db_cloud import referral_share_link
        share_link = referral_share_link(code)
        if balance == 0:
            _send(raw_phone,
                  f"Your share code: *{code}*\n\n"
                  f"Rs.0 store credit so far - you'll earn Rs.20 each time a friend orders using your link:\n"
                  f"{share_link}")
        else:
            _send(raw_phone,
                  f"*Printosky Store Credit*\n\n"
                  f"Balance: *Rs.{balance}*\n"
                  f"Code: {code}\n\n"
                  f"Mention this on your next order - staff will apply it at checkout.\n\n"
                  f"Keep sharing: {share_link}")
        logger.info(f"Credits balance Rs.{balance} sent to {phone} (code {code})")
    except Exception as e:
        logger.error(f"_send_credits_balance error for {phone}: {e}")
        try:
            _send(raw_phone, "Sorry, couldn't fetch your balance right now. Please try again later.")
        except Exception:
            pass


HELP_KEYWORDS: frozenset[str] = frozenset({"help", "support", "human", "agent"})


def _is_help_keyword(text: str) -> bool:
    """True if the customer typed a bare help/support/human/agent keyword."""
    return text.strip().lower() in HELP_KEYWORDS


def _mark_session_needs_human(phone: str) -> None:
    """Flag the bot_session as needing human attention. Best-effort; never raises."""
    try:
        from datetime import timezone
        from db_cloud import _client
        ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        _client().table("bot_sessions").upsert({
            "phone": phone,
            "needs_human": True,
            "last_help_request_at": ts,
        }).execute()
    except Exception as exc:
        logger.warning(f"_mark_session_needs_human({phone}) failed: {exc}")


def _handle_help_request(sender: str, trigger: str) -> None:
    """Customer asked for a human. Flag the session, alert staff, ack the customer."""
    from whatsapp_notify import _send, send_staff_alert

    _mark_session_needs_human(sender)
    try:
        send_staff_alert(
            f"Customer {_fmt_phone(sender)} requested human support "
            f"(typed '{trigger}'). Open the Conversations tab → 'Needs human' filter."
        )
    except Exception as exc:
        logger.warning(f"send_staff_alert in _handle_help_request failed: {exc}")
    from customer_contact import HANDOFF_TEXT
    ack = HANDOFF_TEXT
    try:
        # _send_meta logs the outbound to conversation_log on success; don't
        # double-log here.
        _send(sender, ack)
    except Exception as exc:
        logger.warning(f"_handle_help_request ack send failed for {sender}: {exc}")


WELCOME_MESSAGE = (
    "👋 *Welcome to Printosky!*\n"
    # Printosky only, per .agents/AGENTS.md. The line above already carries the
    # brand, so this one keeps the place and drops the second name.
    "_Thriprayar, Thrissur_\n\n"
    "Happy to help — what do you need today?\n\n"
    "📄 *Printouts / photocopies* — just send your PDF or document here and "
    "we'll quote you instantly.\n"
    "📚 *Books* — reply *BOOKS* to order the Adithara Balappeduthu set.\n"
    "📝 *Sell your notes* — upload at printosky.com/account and earn store "
    "credit every time someone prints them.\n"
    "🎁 *Refer & earn ₹20* — grab your share link at printosky.com/account; "
    "you and your friend both get credit.\n"
    "🧑‍💼 *Talk to our staff* — reply *AGENT* anytime.\n\n"
    "Send your file or reply with one of the options above. 🙏"
)

# Shorter reply for a *returning* customer who greets — prompts them to say
# what they need rather than re-introducing the shop.
GREETING_MESSAGE = (
    "🙏 *Hi! How can we help you today?*\n\n"
    "📄 *Printouts / photocopies* — send your PDF or document here and we'll "
    "quote you instantly.\n"
    "📚 *Books* — reply *BOOKS*.\n"
    "📝 *Sell your notes & 🎁 refer friends* — earn store credit at "
    "printosky.com/account.\n"
    "🧑‍💼 *Talk to staff* — reply *AGENT*.\n\n"
    "Send your file, or tell us what you need. 🙏"
)

_GREETING_WORDS = {
    "hi", "hii", "hiii", "hello", "helo", "hey", "heyy", "hai", "hlo", "hloo",
    "yo", "start", "menu", "namaskaram", "namaste", "vanakkam", "hru",
}


def _is_greeting(text: str) -> bool:
    """True if the message is a greeting / conversation-opener (hi, hello, …)."""
    t = re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (text or "").lower())).strip()
    if not t:
        return False
    if t.startswith(("good morning", "good afternoon", "good evening", "good day")):
        return True
    words = t.split()
    return bool(words) and words[0] in _GREETING_WORDS


# A bot session older than this is treated as abandoned — a greeting resets it
# rather than being silently ignored (prevents a forgotten staff_hold or a
# half-finished print flow from black-holing the customer forever). Matches the
# 1-hour SLA so a single help-trigger never holds a reply longer than that.
STALE_SESSION_HOURS = 1

# Owner phone for SLA escalations. Must be in international format, no '+'.
# IMPORTANT: Meta Cloud API only sends free-form text to a number that has
# messaged us in the past 24h. The owner must keep an open conversation with
# the Printosky WhatsApp (919495706405) or a utility template must be approved.
OWNER_ALERT_PHONE = os.environ.get("OWNER_ALERT_PHONE", "918089699436")


def _alert_phone() -> str:
    """Recipient for owner/ops alerts. Routes to Anu when ANU_ALERT_PHONE is set
    (owner decision 2026-06-13: 'everything to Anu'), else the owner number."""
    return os.environ.get("ANU_ALERT_PHONE") or OWNER_ALERT_PHONE


def _alert_ops(summary: str, fallback: str) -> bool:
    """Send a scheduled ops alert to the alert recipient via the approved
    template (delivers regardless of Meta's 24h window), with free-form fallback.

    ``summary`` is the one-line headline ({{1}}); ``fallback`` is the full
    free-form message used when the template is unavailable or the send errors."""
    from datetime import datetime, timezone, timedelta
    from whatsapp_notify import send_ops_alert
    when = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%d %b %H:%M IST")
    return send_ops_alert(_alert_phone(), summary, when, fallback=fallback)


def _alert_new_inbound(sender: str, name: str, preview: str) -> None:
    """Alert staff on WhatsApp when a customer message arrives with no recent bot reply.

    Skips the alert if the bot replied in the last 5 minutes to avoid spam
    during active bot-handled conversations. Best-effort; never raises."""
    try:
        from db_cloud import has_recent_outbound
        if has_recent_outbound(sender, minutes=5):
            return
        display = name or sender
        short = (preview or "")[:80]
        msg = f"💬 *New message*\n\n*{display}*: {short}"
        send_staff_alert(msg)
    except Exception as exc:
        logger.warning(f"_alert_new_inbound({sender}) failed: {exc}")


def _session_is_stale(session: dict) -> bool:
    """True if the session's last update is older than STALE_SESSION_HOURS."""
    ts = session.get("updated_at")
    if not ts:
        return True
    try:
        from datetime import datetime, timezone
        dt = datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        age_hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
        return age_hours >= STALE_SESSION_HOURS
    except Exception:
        return False


# The handoff heuristic and the handoff itself live in routing/handoff.py, so
# the front door (routing.intent) can reach them too — it could not import them
# from here without a cycle, which is half of why ad arrivals never got one.
def _should_handoff_text(text: str) -> bool:
    """Heuristic: is this free-text worth routing to a human (vs ignoring)?"""
    from routing.handoff import should_handoff_text
    return should_handoff_text(text)


# ── Known B2B vendors (toner / supply buyers) ────────────────────────────────
# Messages from these numbers are NEVER print orders. Hand straight to a human
# (Anu) on every message; do not run the print/book bot. Extend without a
# redeploy via the VENDOR_PHONES env: comma-separated "phone=Label" pairs.
KNOWN_VENDORS = {
    "918547727272": "CopyTech India (CTI) — Xerox OEM toner, DTDC courier",
}


def _vendor_name(phone: str):
    """Return the vendor label if this phone is a known B2B vendor, else None."""
    p = (phone or "").lstrip("+")
    if p in KNOWN_VENDORS:
        return KNOWN_VENDORS[p]
    for pair in os.environ.get("VENDOR_PHONES", "").split(","):
        num, sep, label = pair.partition("=")
        if sep and num.strip().lstrip("+") == p:
            return label.strip() or "Vendor"
    return None


def _handle_vendor_message(sender: str, text: str, vendor: str) -> None:
    """Vendor (B2B toner/supply) message: bypass the order bot, flag for a human,
    alert Anu immediately, ack the vendor. Best-effort; never raises."""
    from whatsapp_notify import _send, send_staff_alert

    _mark_session_needs_human(sender)
    try:
        send_staff_alert(
            f"🏷️ *Vendor message* — {vendor}\n"
            f"From: {_fmt_phone(sender)}\n"
            f"“{(text or '').strip()[:300]}”\n\n"
            "This is a supply/toner order, not a print job. "
            "Open Conversations → 'Needs human' to reply."
        )
    except Exception as exc:
        logger.warning(f"vendor send_staff_alert failed for {sender}: {exc}")
    try:
        from customer_contact import CONTACT_LINE
        _send(sender, "🙏 Thanks — I've passed this to our team. "
                      "Someone will confirm your order.\n" + CONTACT_LINE)
    except Exception as exc:
        logger.warning(f"vendor ack failed for {sender}: {exc}")


def _handle_text(sender: str, text: str, name: str | None = None) -> None:
    """Route a customer text through the bot state machine and send replies."""
    from whatsapp_bot import handle_message
    from whatsapp_notify import _send, send_staff_alert

    # Payment verifier (Anu) tapping Confirm/Reject on a forwarded screenshot —
    # handle before any customer-flow routing.
    try:
        from book_bot import handle_verifier_reply
        if handle_verifier_reply(sender, text):
            return
    except Exception as e:
        logger.error(f"Verifier reply error for {sender}: {e}")

    # Help escape hatch: short-circuit before any state-machine work.
    # Customer typed `help` / `support` / `human` / `agent` → flag session,
    # alert staff, ack the customer. TASK-009.
    # ── WhatsApp OTP for website auth (MUST be first — before all other flows) ──
    # Message format sent by user from wa.me deep link: "GETOTP REQ-XXXXXXXX"
    if text.strip().upper().startswith("GETOTP "):
        _otp_parts = text.strip().split()
        if len(_otp_parts) >= 2:
            _req_token = _otp_parts[1].upper()
            try:
                import random as _random
                from db_cloud import get_otp_session, set_otp_code
                _otp_row = get_otp_session(_req_token)
                if _otp_row:
                    # Confirm sender phone matches the phone that started the session
                    _stored = (_otp_row.get("phone") or "").lstrip("+")
                    _snorm = sender.lstrip("+")
                    _ok = _stored.endswith(_snorm[-10:]) or _snorm.endswith(_stored[-10:])
                    if _ok and _otp_row.get("status") in ("pending", "sent"):
                        if _otp_row["status"] == "pending":
                            _code = str(_random.randint(100000, 999999))
                            set_otp_code(_req_token, _code)
                        else:
                            _code = _otp_row.get("otp_code", "")
                        # _send (whatsapp_notify._send) takes a plain STRING and
                        # builds the Meta payload itself. Passing a dict here made
                        # the message body a dict → Meta 400 → OTP never delivered.
                        from repeat_guard import repeats_ok
                        with repeats_ok():   # asking again must resend the code
                            _send(
                                sender,
                                f"Your Printosky verification code is: *{_code}*\n\n"
                                "Valid for 10 minutes. Do not share this code.",
                            )
            except Exception as _oe:
                logger.error("GETOTP handler error %s: %s", sender, _oe)
        return

    # Known B2B vendor (toner/supply buyer) — never a print order. Hand to a
    # human on every message instead of running the order bot.
    _vendor = _vendor_name(sender)
    if _vendor:
        _handle_vendor_message(sender, text, _vendor)
        return

    if _is_help_keyword(text):
        _handle_help_request(sender, text.strip().lower())
        return

    # ── Pre-clear stale sessions ──────────────────────────────────────────────
    # If the customer has an old session (e.g. forgotten staff_hold from days
    # ago, or a half-finished print flow), wipe it BEFORE the book / print bot
    # state machine sees it. Otherwise a stale staff_hold black-holes every new
    # message (book triggers, file uploads, everything).
    try:
        from db_cloud import get_session as _get_session, clear_session as _clear_session
        _stale_check = _get_session("supabase", sender) or {}
        if _stale_check.get("step") and _session_is_stale(_stale_check):
            _clear_session("supabase", sender)
    except Exception as e:
        logger.error(f"Stale-session pre-clear error for {sender}: {e}")

    # ── book campaign: separate flow + book_orders table ────────────────
    # Runs before the print state machine. Only takes over when the customer is
    # mid book-order or explicitly enquires about books (never mid print-job).
    try:
        from book_bot import maybe_handle_book
        book_replies = maybe_handle_book(sender, text, name=name)
    except Exception as e:
        logger.error(f"Book flow error for {sender}: {e}")
        book_replies = None
    if book_replies is not None:
        for reply in book_replies:
            _send(sender, reply)
        return

    # ── MA Sociology books flow ──────────────────────────────────────────
    try:
        from book_bot import maybe_handle_soc
        soc_replies = maybe_handle_soc(sender, text, name=name)
    except Exception as e:
        logger.error(f"Sociology flow error for {sender}: {e}")
        soc_replies = None
    if soc_replies is not None:
        for reply in soc_replies:
            _send(sender, reply)
        return

    # ── Notes marketplace ──────────────────────────────────────────────────────
    # 1) Active upload flow or fresh trigger ("upload notes", "sell notes", …)
    # 2) "print note NOTE-XXXX" — look up note, send info + signed download URL
    notes_replies = None
    try:
        from handlers_notes import maybe_handle_notes, is_print_note_trigger
        notes_replies = maybe_handle_notes(sender, text, name=name or "")
        if notes_replies is None:
            note_code = is_print_note_trigger(text)
            if note_code:
                from db_cloud import get_note, note_signed_url
                note = get_note(note_code)
                if note and note.get("status") == "approved":
                    pages = note.get("page_count", 0)
                    price = pages  # ₹1/page
                    url = note_signed_url(note.get("storage_path", ""), ttl=1800)
                    if url:
                        body = (
                            f"*{note['title']}*\n"
                            f"{note.get('subject','')} · {pages} pages\n\n"
                            f"Print price: *₹{price}* (₹1/page)\n\n"
                            f"Download to bring to the store:\n{url}\n\n"
                            "_Link valid for 30 minutes._"
                        )
                    else:
                        body = f"Sorry, couldn't generate a link for *{note_code}* right now. Try again shortly."
                    notes_replies = [{"messaging_product": "whatsapp", "to": sender,
                                      "type": "text", "text": {"body": body}}]
                elif note:
                    notes_replies = [{"messaging_product": "whatsapp", "to": sender,
                                      "type": "text", "text": {"body": f"*{note_code}* is pending admin review. Check back soon!"}}]
                else:
                    notes_replies = [{"messaging_product": "whatsapp", "to": sender,
                                      "type": "text", "text": {"body": f"Notes *{note_code}* not found."}}]
    except Exception as _exc:
        logger.error("Notes flow error for %s: %s", sender, _exc)
        notes_replies = None
    if notes_replies is not None:
        for _msg in notes_replies:
            _send(sender, _msg)
        return

    # Capture referral code; treat ref_CODE message as a plain greeting
    _capture_referral_code(sender, text)

    # Intercept MY CREDITS query - return balance, don't pass to bot
    norm = re.sub(r"\s+", " ", text.strip()).upper()
    if norm in ("MY CREDITS", "MYCREDITS", "MY CREDIT", "BALANCE", "CREDITS"):
        _send_credits_balance(sender)
        return

    # ── Customer welcome / greeting ───────────────────────────────────────────
    # First-time contacts get the full welcome menu (any first message).
    # Returning customers who greet ("hi"/"hello"/…) get a shorter "how can we
    # help" that prompts them to say what they need. Never fires mid print/book
    # flow (no-active-session check); stray non-greeting text from a returning
    # customer stays silent.
    customer_is_idle = False
    customer_is_new = False
    try:
        from db_cloud import get_session as _get_session, is_new_contact
        _session = _get_session("supabase", sender) or {}
        _step = _session.get("step")
        # Idle customer (no session) or a stale/abandoned session → eligible for
        # a welcome/greeting. A recent active flow is protected (not interrupted).
        if (not _step) or _session_is_stale(_session):
            customer_is_idle = True
            customer_is_new = is_new_contact(sender)
            # ── books-only line: default any idle customer into the book catalog
            # instead of the old generic welcome/print menu. Every more specific
            # intent (vendor, help, notes, credits, referral, tracking, website
            # order, an active book step) was already claimed above; whatever
            # reaches here is a book prospect. Confused customers still reach a
            # human via the help keywords (handled before this point).
            if _step:
                # Abandoned session (e.g. forgotten staff_hold) — reset it first
                # so the catalog starts clean.
                try:
                    from db_cloud import clear_session
                    clear_session("supabase", sender)
                except Exception:
                    pass
            # Smart front-door: classify what the customer actually wants and
            # route to the right flow/link instead of dumping everyone into the
            # Xtraa catalog. route_front_door sends everything internally.
            from routing.intent import route_front_door
            route_front_door(sender, text, name)
            return
    except Exception as e:
        logger.error(f"Welcome handler error for {sender}: {e}")

    bot_text = "hi" if re.match(r'^ref_\w', text.strip(), re.IGNORECASE) else text

    replies = handle_message(
        phone=sender,
        text=bot_text,
        job_id=None,
        page_count=0,
        db_path="supabase",   # db_path is ignored in cloud mode
    )
    handled = False
    for reply in replies:
        if isinstance(reply, str):
            # _send_meta logs the outbound to conversation_log on success;
            # don't double-log here.
            _send(sender, reply)
            handled = True
        elif isinstance(reply, tuple) and reply:
            tag = reply[0]
            if tag in ("STAFF_QUOTE", "STAFF_MIXED_TIMEOUT"):
                msg = reply[1] if len(reply) > 1 else str(reply)
                send_staff_alert(msg)
                handled = True

    # ── Human handoff fallback ────────────────────────────────────────────────
    # An idle, returning customer said something no handler understood (not a
    # greeting, book/print command, tracking question, or help keyword). Don't
    # leave them ignored or dump a canned menu — hold for a human, ack once, and
    # flag the conversation. staff_hold makes the bot stay quiet on follow-ups
    # until staff resume (and auto-clears once the session goes stale).
    if (not handled) and customer_is_idle and (not customer_is_new) \
            and _should_handoff_text(text):
        from routing.handoff import hand_off_to_human
        hand_off_to_human(sender, text, "Bot couldn't handle a message")


def _handle_media(sender: str, msg_type: str, media_id: str,
                  mime_type: str, orig_filename: str, caption: str = "") -> str | None:
    """Download a WhatsApp attachment, upload to Supabase Storage, create job row."""
    from db_cloud import upload_file, insert_job_from_webhook, clear_session, save_session
    from whatsapp_notify import send_file_received_with_quote_start

    # ── Anu and the shop forward order and payment screenshots ────────────────
    # Anything else they send (a picture to print) carries on below as before.
    if msg_type == "image":
        from book_bot import handle_staff_image, is_staff_forwarder
        if is_staff_forwarder(sender):
            content = _download_meta_media(media_id)
            if content is None:
                from whatsapp_notify import _send
                _send(sender, "⚠️ I could not download that picture. Please send it again.")
                return None
            if handle_staff_image(sender, content, mime_type or "image/jpeg", caption):
                return None

    # ── Book campaign: an image sent during book_pay is a payment screenshot, ──
    # NOT a print job. Intercept before any print-job side effects.
    if msg_type == "image":
        try:
            from db_cloud import get_active_book_order
            from book_bot import handle_payment_proof
            # Source of truth is the ORDER state, NOT the volatile session step.
            # If the sender has a book order awaiting payment / in review, any
            # image is a payment screenshot — route it to the verifier (Anu),
            # never to print-job intake. (Gating on step=="book_pay" misrouted
            # screenshots to print whenever the session drifted or the QR was
            # sent out-of-band.)
            _bo = get_active_book_order(sender) or {}
            if _bo.get("status") in ("awaiting_payment", "payment_review", "partially_paid"):
                from whatsapp_notify import _send
                content = _download_meta_media(media_id)
                replies = None
                if content is not None:
                    replies = handle_payment_proof(sender, content, mime_type or "image/jpeg")
                if replies is None:
                    # Download failed or proof not accepted. Ask the customer to
                    # resend — but do NOT fall through to print-job creation,
                    # which would create a spurious job and send wrong prompts.
                    replies = ["We couldn't read that image. Please resend a clear "
                               "screenshot of your payment confirmation. 🙏"]
                # _send_meta logs the outbound; don't double-log here.
                for reply in replies:
                    _send(sender, reply)
                # Return the stored proof path so the inbound image logs a
                # media_url (was None → payment screenshots were invisible in the
                # admin transcript). Newest ledger row = the screenshot just saved.
                try:
                    from db_cloud import get_book_payments
                    code = _bo.get("order_code")
                    pays = sorted(get_book_payments(code) or [],
                                  key=lambda p: p.get("id") or 0)
                    if pays:
                        u = pays[-1].get("proof_url") or ""
                        mm = re.search(r"/incoming-files/(.+?)(?:\?|$)", u)
                        if mm:
                            return mm.group(1)
                except Exception as e:
                    logger.error("payment media_url path lookup failed: %s", e)
                return None
        except Exception as e:
            logger.error(f"Book payment-proof handling failed for {sender}: {e}")

    # ── Notes marketplace: PDF during upload flow ──────────────────────────────
    # If the customer is in the note_await_pdf step, any PDF they send is their
    # notes document — route to the notes handler, never to print-job intake.
    if mime_type == "application/pdf":
        try:
            from db_cloud import get_session as _gs_notes
            _note_sess = _gs_notes(sender) or {}
            if _note_sess.get("step") == "note_await_pdf":
                from handlers_notes import handle_notes_pdf
                from whatsapp_notify import _send as _wa_send
                _pdf_bytes = _download_meta_media(media_id)
                if _pdf_bytes is not None:
                    _note_replies = handle_notes_pdf(sender, _pdf_bytes, orig_filename or "notes.pdf")
                else:
                    _note_replies = [{"messaging_product": "whatsapp", "to": sender,
                                      "type": "text", "text": {"body": "Couldn't download that PDF. Please try again."}}]
                for _nr in _note_replies:
                    _wa_send(sender, _nr)
                return None
        except Exception as _exc:
            logger.error("Notes PDF handling failed for %s: %s", sender, _exc)

    ext = FILE_MIME_TYPES.get(mime_type, "")
    ts  = datetime.now().strftime("%Y%m%d_%H%M%S")

    if orig_filename and "." in orig_filename:
        base_name = re.sub(r"[^\w.\- ]", "_", os.path.basename(orig_filename)).strip()
    else:
        base_name = f"{sender}_{ts}{ext or '.bin'}"

    dest_name = f"{sender}_{ts}_{base_name}"   # unique storage key
    job_id    = f"OSKY-{datetime.now().strftime('%Y%m%d')}-{sender[-4:]}-{ts[-4:]}-{os.urandom(3).hex()}"

    # ── Step 1: ONE Meta API call — receipt + size question combined ─────────
    # This stays within Vercel's 10s Hobby timeout. Splitting into two calls
    # caused the second to be killed by the timeout.
    insert_job_from_webhook(job_id, sender, base_name, "")   # file_url filled after upload
    sent = send_file_received_with_quote_start(job_id, base_name, sender)
    logger.info(f"Job created, combined receipt+question sent ({sent}): {job_id} for {sender}")

    # ── Step 2: save bot session so handle_message can process the reply ────
    try:
        clear_session("supabase", sender)
        save_session("supabase", sender,
                     job_id=job_id,
                     batch_id=job_id,
                     step="size",
                     current_job_index=0,
                     jobs_json=json.dumps([{"job_id": job_id,
                                            "filename": base_name,
                                            "page_count": 0}]),
                     saved_json=None,
                     job_settings_json="{}")
        logger.info(f"Session saved step=size for {sender}")
    except Exception as e:
        logger.error(f"Session save error for {sender}: {e}")

    # ── Step 3: download + upload to Supabase Storage (slow — runs last) ────
    content = _download_meta_media(media_id)
    if content is None:
        logger.error(f"Failed to download {media_id} from {sender}")
        return None
    content  = _compress_lossless(content, mime_type or "")
    file_url = upload_file(dest_name, content, mime_type or "application/octet-stream")
    insert_job_from_webhook(job_id, sender, base_name, file_url)
    logger.info(f"Uploaded {dest_name} ({len(content)} bytes) → {file_url}")
    return dest_name  # storage path — callers store this in media_url column


def _store_media_only(sender: str, media_id: str, mime_type: str,
                      orig_filename: str) -> str | None:
    """Download a WhatsApp attachment and upload to Supabase — no job, no reply."""
    from db_cloud import upload_file
    ext = FILE_MIME_TYPES.get(mime_type, "")
    ts  = datetime.now().strftime("%Y%m%d_%H%M%S")
    if orig_filename and "." in orig_filename:
        base_name = re.sub(r"[^\w.\- ]", "_", os.path.basename(orig_filename)).strip()
    else:
        base_name = f"{sender}_{ts}{ext or '.bin'}"
    dest_name = f"{sender}_{ts}_{base_name}"
    content = _download_meta_media(media_id)
    if content is None:
        logger.error(f"Failed to download chat media {media_id} from {sender}")
        return None
    content = _compress_lossless(content, mime_type or "")
    upload_file(dest_name, content, mime_type or "application/octet-stream")
    logger.info(f"Stored chat media {dest_name} ({len(content)} bytes)")
    return dest_name


def _notify_pickup_ready(job_id: str) -> None:
    """Block 5: customer-facing pickup-ready WhatsApp on store READY."""
    from db_cloud import _client
    from whatsapp_notify import send_pickup_ready
    client = _client()
    job_rows = (
        client.table("jobs")
        .select("job_id,sender,pickup_code,assigned_store_id,store_id")
        .eq("job_id", job_id)
        .limit(1)
        .execute()
    )
    rows = getattr(job_rows, "data", None) or []
    if not rows:
        return
    job = rows[0]
    sender = job.get("sender")
    code = job.get("pickup_code")
    if not sender or not code:
        return
    partner_id = job.get("assigned_store_id") or job.get("store_id") or "OSP"
    partner_rows = (
        client.table("partners")
        .select("display_pickup_label,pickup_address,name")
        .eq("store_id", partner_id)
        .limit(1)
        .execute()
    )
    prows = getattr(partner_rows, "data", None) or []
    partner = prows[0] if prows else {}
    deep_link = f"https://printosky.com/track.html?code={code}"
    send_pickup_ready(
        sender=sender,
        pickup_code=code,
        store_label=partner.get("display_pickup_label"),
        store_address=partner.get("pickup_address") or partner.get("name") or "",
        deep_link=deep_link,
    )


def _notify_pickup_completed(job_id: str) -> None:
    """Block 5: thank-you / rate-us message on store DELIVERED."""
    from db_cloud import _client
    from whatsapp_notify import send_pickup_completed
    client = _client()
    job_rows = (
        client.table("jobs")
        .select("sender,pickup_code")
        .eq("job_id", job_id)
        .limit(1)
        .execute()
    )
    rows = getattr(job_rows, "data", None) or []
    if not rows:
        return
    job = rows[0]
    sender = job.get("sender")
    code = job.get("pickup_code")
    if not sender or not code:
        return
    send_pickup_completed(sender=sender, pickup_code=code, rating_url=None)


def _mark_webhook_processed(event_id: str, handler: str) -> bool:
    """Record that we've handled this webhook event_id; return True if the
    caller should proceed with processing, False if it's a duplicate retry.

    Uses processed_webhooks.event_id as a Postgres PRIMARY KEY for race-safe
    dedupe (any concurrent retry from Meta/Razorpay loses on UNIQUE conflict).

    Failure modes:
      - empty event_id -> return True (we can't dedupe without a key; better
        to risk a duplicate than to silently drop a real event)
      - DB unique-violation (duplicate event) -> return False
      - any other DB error -> return True (log + let through; missing dedupe
        is recoverable, dropped payments are not)
    """
    if not event_id:
        return True
    try:
        from db_cloud import _client
        resp = _client().table("processed_webhooks").insert(
            {"event_id": event_id, "handler": handler}
        ).execute()
        return bool(getattr(resp, "data", None))
    except Exception as exc:
        msg = str(exc).lower()
        if "duplicate" in msg or "23505" in msg or "unique" in msg or "conflict" in msg:
            logger.info(f"Webhook event {event_id} ({handler}) already processed -- skipping")
            return False
        logger.warning(f"_mark_webhook_processed({event_id}, {handler}) failed: {exc}")
        return True  # fail-open: don't drop real events on a DB hiccup


def _record_ad_click(sender: str, wamid: str, referral: dict,
                     channel: str = "whatsapp", igsid: str = "") -> None:
    """Persist a click-to-message arrival, and alert loudly if it cannot be.

    Meta attaches `referral` to the first message after an ad click and never
    sends it again -- there is no backfill and no second chance. A click lost
    here is an ad we paid for whose outcome can never be traced, so this is one
    of the few places in the webhook where failure must reach a human rather
    than a log line (docs/FAIL_LOUD.md).

    Shared by both channels (v45). On Instagram `sender` is empty and the
    person is the IGSID; the alert is worth just as much there, and a second
    copy of it would be a second thing to forget to fix.

    Never raises: an attribution problem must not cost us the customer's actual
    message, which is handled by the dispatch immediately below the call site.
    """
    source_id = (referral or {}).get("source_id") or "unknown"
    who = sender or igsid or "?"
    where = "click-to-WhatsApp" if channel == "whatsapp" else "Instagram"
    try:
        from db_cloud import record_ad_click
        if record_ad_click(sender, wamid, referral, channel=channel, igsid=igsid):
            logger.info("Ad click recorded: %s from ad %s (%s)", who, source_id, channel)
            return
        detail = "recorder declined the payload"
    except Exception as exc:
        detail = str(exc)

    logger.error("Ad click NOT recorded for %s (ad %s): %s", who, source_id, detail)
    try:
        _alert_ops(
            f"Ad click not recorded ({who})",
            f"\u26a0\ufe0f A {where} ad click from {who} (ad {source_id}) "
            f"could not be recorded in full: {detail}\n\n"
            f"Meta does not resend this -- attribution for this click is lost. "
            f"Check SUPABASE keys and that SCHEMA_v42"
            + (" / v45" if channel != "whatsapp" else "")
            + " has been applied.",
        )
    except Exception as exc:
        logger.error("ad-click alert itself failed for %s: %s", who, exc)


def _process_instagram_webhook(data: dict) -> None:
    """Handle a DM to the Printosky Instagram profile.

    Deliberately NOT routed through routing.route_front_door. That function is
    phone-shaped all the way down — the payment reminder, the book catalog and
    the print state machine all key on a phone number this person does not
    have. Forcing an IGSID through it would either crash or, worse, collide
    with somebody's real number.

    So Instagram gets the part that matters for a paid lead and nothing it
    cannot honour: the ad welcome, the ice-breaker answer, and a human for
    everything else. Exactly the ladder PR #139 established on WhatsApp.
    """
    from instagram_dm import parse_webhook

    for ev in parse_webhook(data):
        # Meta retries on a slow handler; the mid is the message's own id.
        if ev["mid"] and not _mark_webhook_processed(ev["mid"], "instagram"):
            continue
        try:
            _handle_instagram_message(ev)
        except Exception as exc:
            logger.error("Instagram message handling failed for %s: %s",
                         ev.get("igsid"), exc)
            _alert_ops(
                "Instagram DM not handled",
                f"⚠️ A DM to the Printosky Instagram profile from "
                f"{ev.get('igsid')} could not be handled: {exc}\n\n"
                f"They have not been answered. Open Instagram and reply by hand.",
            )


def _handle_instagram_message(ev: dict) -> None:
    """One inbound DM: record it, answer it, or fetch a human."""
    import db_cloud
    from instagram_dm import referral_to_ad_click, send_text
    from routing.intent import (how_to_order_answer, icebreaker_reply,
                                quote_welcome_text)
    from routing.handoff import should_handoff_text

    igsid = ev["igsid"]
    text = ev["text"]

    db_cloud.log_message(igsid, "inbound", text or "[attachment]",
                         message_type="text", channel="instagram")

    # An ad-originated DM carries the ad. Record it before anything can fail:
    # Meta sends `referral` once and never resends it, same as on WhatsApp.
    first_ad = None
    if ev["referral"]:
        first_ad = referral_to_ad_click(ev["referral"])
        _record_ad_click("", ev["mid"], first_ad,
                         channel="instagram", igsid=igsid)

    if not db_cloud.touch_instagram_thread(igsid, inbound=True, first_ad=first_ad):
        logger.error("instagram thread not stamped for %s", igsid)

    # One read answers both questions: did an ad introduce them, and have they
    # already been welcomed. A failed read yields {} — so nothing is welcomed
    # twice, and the message falls through to a person, which is loud and safe.
    thread = db_cloud.get_instagram_thread(igsid) or {}
    came_from_an_ad = bool(ev["referral"]) or bool(thread.get("first_ad_at"))
    answer = icebreaker_reply(text)

    if came_from_an_ad and not thread.get("welcomed_at"):
        if send_text(igsid, quote_welcome_text(None, answer)):
            db_cloud.touch_instagram_thread(igsid, outbound=True, welcomed=True)
        return
    if answer:
        if send_text(igsid, answer):
            db_cloud.touch_instagram_thread(igsid, outbound=True)
        return

    if not should_handoff_text(text):
        # A greeting or a courtesy word. There is no tap-to-choose menu on this
        # channel, and fetching a person to answer "hi" is how an inbox stops
        # being read — so say the one thing the shop always wants said.
        if send_text(igsid, how_to_order_answer()):
            db_cloud.touch_instagram_thread(igsid, outbound=True)
        return

    # A real question nothing here understood. A person is the honest answer,
    # and unlike a WhatsApp thread nobody would otherwise ever see this one.
    _hand_off_instagram(igsid, text)


def _hand_off_instagram(igsid: str, text: str) -> None:
    """Flag the thread, ack the customer, tell staff. Never raises."""
    from instagram_dm import send_text

    db_ok = True
    try:
        import db_cloud
        db_ok = db_cloud.touch_instagram_thread(igsid, needs_human=True)
    except Exception as exc:
        db_ok = False
        logger.error("instagram handoff flag failed for %s: %s", igsid, exc)

    if send_text(igsid, "🙏 Thanks for your message — someone from Printosky "
                        "will reply to you shortly."):
        try:
            import db_cloud
            db_cloud.touch_instagram_thread(igsid, outbound=True)
        except Exception as exc:
            logger.warning("instagram outbound stamp failed for %s: %s", igsid, exc)

    _alert_ops(
        "Instagram DM needs a person",
        f"📸 Instagram DM from {igsid}: \"{(text or '').strip()[:80]}\"\n\n"
        f"The bot could not answer it. Open Instagram and reply — this thread "
        f"is not in the Conversations console's reply box, only its history."
        + ("" if db_ok else "\n\n⚠️ The needs_human flag could not be saved, so "
                            "the digest will not list this one."),
    )


def _process_meta_webhook(data: dict) -> None:
    # WhatsApp and Instagram share this app, this callback URL and this
    # signature, but not a payload shape: WhatsApp nests messages under
    # entry[].changes[].value.messages[], Instagram under entry[].messaging[].
    # `object` is the only thing that says which arrived.
    try:
        from instagram_dm import is_instagram_payload
        if is_instagram_payload(data):
            _process_instagram_webhook(data)
            return
    except Exception as exc:
        logger.error("Instagram webhook dispatch failed: %s", exc)
        return

    from repeat_guard import customer_turn

    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value    = change.get("value", {})
            contacts = value.get("contacts", [])
            pushname = (contacts[0].get("profile", {}).get("name")
                        if contacts else None)

            # Outbound status callbacks (sent/delivered/read/failed) carry a
            # `pricing` object — Meta's billing category + billable flag. Record
            # per-message cost telemetry (wa_message_costs). Best-effort: never
            # blocks message handling. A webhook value holds messages OR statuses.
            for st in value.get("statuses", []):
                try:
                    from db_cloud import record_wa_message_cost
                    record_wa_message_cost(
                        st.get("id", ""), st.get("recipient_id"), st.get("status"),
                        pricing=st.get("pricing"), conversation=st.get("conversation"),
                    )
                except Exception as exc:
                    logger.error("wa status cost record failed: %s", exc)

            for msg in value.get("messages", []):
                # Idempotency guard (TASK-013): Meta retries on slow handlers.
                # Each WhatsApp message has a unique wamid (msg.id). Skip
                # silently if we've already processed this exact message.
                if not _mark_webhook_processed(msg.get("id", ""), "meta"):
                    continue

                sender   = msg.get("from", "")
                msg_type = msg.get("type", "")
                logger.info(f"Meta message from {sender}: type={msg_type}")

                # Click-to-WhatsApp ad arrival. Meta hangs `referral` off the
                # first message after the tap, whatever that message turns out
                # to be, so this sits above the type dispatch: an ad click that
                # opens with a photo or a button tap is worth exactly as much as
                # one that opens with "Hi".
                if msg.get("referral"):
                    _record_ad_click(sender, msg.get("id", ""), msg["referral"])

                if msg_type == "text":
                    text = (msg.get("text") or {}).get("body", "").strip()
                    if text:
                        # Block 5: if the sender is a known store-owner
                        # dispatch number AND the text parses as a known
                        # action (ACCEPT/READY/DELIVERED/REJECT/QUERY),
                        # route to store_dispatch instead of the customer
                        # flow. Falls through to _handle_text on parse miss
                        # so a store owner can still chat with us normally.
                        handled_as_store = False
                        try:
                            from store_dispatch import (
                                parse_store_reply,
                                apply_store_reply,
                            )
                            from db_cloud import _client
                            parsed = parse_store_reply(text)
                            if parsed is not None:
                                result = apply_store_reply(_client(), sender, parsed)
                                if result.ok:
                                    handled_as_store = True
                                    logger.info(
                                        "store_dispatch handled %s reply: %s",
                                        sender, result.message,
                                    )
                                    # Customer-side fan-out for state transitions
                                    if result.new_status == "Ready":
                                        try:
                                            _notify_pickup_ready(result.job_id)
                                        except Exception as e:
                                            logger.error(
                                                "pickup-ready notify failed: %s", e
                                            )
                                    elif result.new_status == "Delivered":
                                        try:
                                            _notify_pickup_completed(result.job_id)
                                        except Exception as e:
                                            logger.error(
                                                "pickup-completed notify failed: %s", e
                                            )
                        except Exception as e:
                            logger.error("store_dispatch routing failed: %s", e)

                        if not handled_as_store:
                            with customer_turn(sender, text):
                                _handle_text(sender, text, name=pushname)
                        try:
                            from db_cloud import log_message, upsert_contact
                            log_message(sender, "inbound", text, message_type="text")
                            upsert_contact(sender, name=pushname)
                        except Exception:
                            pass
                        _alert_new_inbound(sender, pushname, text)

                elif msg_type in ("document", "image"):
                    blk      = msg.get(msg_type, {})
                    media_id = blk.get("id", "")
                    mime     = blk.get("mime_type", "")
                    fname    = blk.get("filename", "")
                    if media_id:
                        with customer_turn(sender):
                            storage_path = _handle_media(sender, msg_type, media_id, mime, fname,
                                                         blk.get("caption") or "")
                        try:
                            from db_cloud import log_message, upsert_contact
                            log_message(sender, "inbound",
                                        fname or f"[{msg_type}]",
                                        message_type=msg_type, filename=fname,
                                        media_url=storage_path)
                            upsert_contact(sender, name=pushname)
                        except Exception:
                            pass
                elif msg_type in ("audio", "video"):
                    blk      = msg.get(msg_type, {})
                    media_id = blk.get("id", "")
                    mime     = blk.get("mime_type", "")
                    fname    = blk.get("filename", "")
                    if media_id:
                        storage_path = _store_media_only(sender, media_id, mime, fname)
                        try:
                            from db_cloud import log_message, upsert_contact
                            log_message(sender, "inbound",
                                        fname or f"[{msg_type}]",
                                        message_type=msg_type, filename=fname,
                                        media_url=storage_path)
                            upsert_contact(sender, name=pushname)
                        except Exception:
                            pass
                elif msg_type == "location":
                    # Customer shared a location pin (not typed text) — most
                    # likely while we're asking for a delivery address. There's
                    # no reverse-geocoding here (a lat/long can't be turned into
                    # the house-name/PO/district/PIN DTDC needs), so ask them to
                    # type it instead rather than silently dropping the message
                    # (previously matched no branch at all here).
                    try:
                        from book_bot import maybe_handle_location
                        maybe_handle_location(sender)
                    except Exception as e:
                        logger.error("location message handling failed: %s", e)
                    try:
                        from db_cloud import log_message, upsert_contact
                        log_message(sender, "inbound", "[location shared]",
                                    message_type="location")
                        upsert_contact(sender, name=pushname)
                    except Exception:
                        pass
                elif msg_type == "interactive":
                    # Customer tapped a reply button or list row. Extract the id
                    # (e.g. 'bk_ml', 'qty_2', 'ord_yes') and route it through the
                    # same text handler — book_bot interprets these ids.
                    inter = msg.get("interactive", {})
                    itype = inter.get("type", "")
                    reply = inter.get(itype, {}) if itype else {}
                    reply_id    = reply.get("id", "")
                    reply_title = reply.get("title", "")
                    if reply_id:
                        try:
                            from db_cloud import log_message, upsert_contact
                            log_message(sender, "inbound", reply_title or reply_id,
                                        message_type="text")
                            upsert_contact(sender, name=pushname)
                        except Exception:
                            pass
                        with customer_turn(sender):
                            _handle_text(sender, reply_id, name=pushname)


def _process_service_payment(job: dict, payment: dict) -> None:
    """Record a part payment against a service booking (N1).

    Payments ACCUMULATE here: a deposit and a balance are two payments against
    one job, and the running total is what the counter bills from. The arithmetic
    is service_jobs.apply_payment(), which the staff path uses too.

    Deduped on the PAYMENT id, not the webhook event id. Razorpay fires both
    `payment_link.paid` and `payment.captured` for one payment-link payment;
    they are separate events with separate ids, so the caller's event-level guard
    lets both through. For a print job that is harmless — the second write sets
    the same values — but here it would count the money twice.
    """
    import service_jobs
    from db_cloud import _client

    job_id = job.get("job_id")
    pay_id = payment.get("payment_id") or ""
    if not _mark_webhook_processed(pay_id, "razorpay_service_payment"):
        logger.info("Service payment %s for %s already recorded", pay_id, job_id)
        return

    result = service_jobs.apply_payment(job, payment.get("amount"))
    if result["added"] <= 0:
        logger.warning("Service payment for %s had no usable amount: %r",
                       job_id, payment.get("amount"))
        return

    label = job.get("service_type") or job.get("service_kind") or "service"
    note = " | ".join(x for x in [
        job.get("notes"),
        (f"Paid Rs.{result['added']:.0f} online via "
         f"{payment.get('method', 'UPI')} ({pay_id})"
         + ("" if result["fully_paid"]
            else f"; Rs.{result['balance']:.0f} due on collection")),
    ] if x)

    try:
        _client().table("jobs").update({
            "amount_collected":    result["amount_collected"],
            "status":              result["status"],
            "payment_mode":        payment.get("method", "UPI"),
            "razorpay_payment_id": pay_id,
            "notes":               note,
        }).eq("job_id", job_id).execute()
    except Exception as exc:
        # The money HAS arrived. A failure to record it is exactly the kind of
        # silence that ends with a customer paying twice, so it alerts.
        logger.error("service payment write failed for %s: %s", job_id, exc)
        _alert_ops(f"Payment received for {job_id} but NOT recorded",
                   f"Rs.{result['added']:.0f} came in for {job_id} ({label}) via "
                   f"{payment.get('method', 'UPI')}, payment id {pay_id}, and the "
                   f"database write failed: {exc}\n\n"
                   "Record it by hand before the customer is asked again.")
        return

    phone = str(job.get("sender") or "").strip()
    if phone:
        try:
            from whatsapp_notify import _send
            if result["fully_paid"]:
                body = (f"✅ Payment received — ₹{result['added']:.0f} for your "
                        f"*{label}* ({job_id}). Paid in full, nothing due on "
                        "collection. 🙏")
            else:
                body = (f"✅ Deposit received — ₹{result['added']:.0f} for your "
                        f"*{label}* ({job_id}).\n\n"
                        f"₹{result['balance']:.0f} is due when you collect. "
                        "Bring your item in and we will get started.")
            _send(phone, body)
        except Exception as exc:
            logger.warning("service payment confirmation to %s failed: %s",
                           phone, exc)

    try:
        from whatsapp_notify import send_staff_alert
        send_staff_alert(
            f"💰 *Booking payment*\n\n"
            f"📋 {job_id} — {label}\n"
            f"💵 ₹{result['added']:.0f} received"
            + ("" if result["fully_paid"]
               else f" (₹{result['balance']:.0f} still due)")
            + ("\n📦 Item not yet received." if not job.get("item_received_at") else "")
        )
    except Exception as exc:
        logger.warning("staff alert (service payment %s) failed: %s", job_id, exc)

    logger.info("Service payment: %s +Rs.%.0f -> Rs.%.0f/%s, status=%s",
                job_id, result["added"], result["amount_collected"],
                job.get("amount_quoted"), result["status"])


def _process_razorpay_payment(data: dict) -> None:
    from razorpay_integration import parse_payment_webhook
    from whatsapp_notify import send_payment_confirmed
    from db_cloud import (get_batch, get_job, update_job_paid,
                          update_batch_paid, update_jobs_payment_link)

    # Idempotency guard (TASK-013): Razorpay can fire the same payment.captured
    # event twice. data.id is the unique webhook event ID. Skip duplicates.
    if not _mark_webhook_processed(data.get("id", ""), "razorpay_print"):
        return

    payment = parse_payment_webhook(data)
    if not payment:
        logger.debug(f"Razorpay event ignored: {data.get('event')}")
        return

    ref_id = payment["job_id"]
    amount = payment["amount"]
    method = payment["method"]
    pay_id = payment["payment_id"]
    logger.info(f"Payment confirmed: {ref_id} ₹{amount} via {method}")

    # Batch payment?
    batch = get_batch(ref_id)
    if batch:
        job_ids = [j for j in (batch.get("job_ids") or "").split(",") if j.strip()]
        for jid in job_ids:
            update_job_paid(jid, amount, method, pay_id)
        update_batch_paid(ref_id)
        phone = batch.get("phone", "")
        if phone:
            send_payment_confirmed(phone, ref_id, amount)
            _credit_referrer(phone, ref_id)
            # The batch id, once, for the whole payment — not once per job.
            # A batch is several rows but one conversion worth one value.
            _report_ad_conversion(phone, ref_id, amount)
        # Alert staff so a paid order can't sit unnoticed. Best-effort: a failed
        # alert must never block payment processing.
        try:
            from whatsapp_notify import send_staff_alert
            codes = []
            for jid in job_ids:
                j = get_job(jid) or {}
                if j.get("pickup_code"):
                    codes.append(j["pickup_code"])
            pk = ", ".join(codes) if codes else "—"
            send_staff_alert(
                f"🖨️ *New paid print order*\n\n"
                f"📋 {len(job_ids)} job(s)\n"
                f"🎟️ Pickup: {pk}\n"
                f"💵 ₹{amount:.2f}\n\n"
                f"Print it and mark *Ready* to notify the customer."
            )
        except Exception as sa_exc:
            logger.warning("staff alert (paid batch %s) failed: %s", ref_id, sa_exc)
        logger.info(f"Batch {ref_id}: {len(job_ids)} jobs marked Paid")
        return

    # A service booking's deposit, not a print job's payment. Checked BEFORE
    # update_job_paid because that function is right for a print job and wrong
    # here in two ways: it OVERWRITES amount_collected (losing a deposit when
    # the balance arrives) and it sets status Paid, which for a job with no file
    # means "pull it and print it".
    # One extra read per print payment, and worth it: the branch has to be taken
    # before anything is written, and the read below this is a DIFFERENT one —
    # it deliberately happens after update_job_paid so it sees the pickup code
    # that call claims.
    booking = get_job(ref_id) or {}
    if str(booking.get("service_kind") or "").strip():
        _process_service_payment(booking, payment)
        return

    # Single job
    update_job_paid(ref_id, amount, method, pay_id)
    job = get_job(ref_id)
    if job.get("sender"):
        send_payment_confirmed(job["sender"], ref_id, amount)
        _credit_referrer(job["sender"], ref_id)
        _report_ad_conversion(job["sender"], ref_id, amount)
        # Notes marketplace: credit uploader when a marketplace note is printed.
        # Filename format set at print-job creation: "[NOTE-XXXX] title.pdf"
        try:
            _maybe_credit_note_uploader(job)
        except Exception as _nc_exc:
            logger.error("notes credit error for job %s: %s", ref_id, _nc_exc)
    # Alert staff so a paid order can't sit unnoticed. Best-effort: never blocks
    # payment processing.
    try:
        from whatsapp_notify import send_staff_alert
        nm = (job or {}).get("customer_name") or (job or {}).get("sender") or "customer"
        pk = (job or {}).get("pickup_code") or "—"
        send_staff_alert(
            f"🖨️ *New paid print job*\n\n"
            f"👤 {nm}\n"
            f"📋 {ref_id}\n"
            f"🎟️ Pickup: {pk}\n"
            f"💵 ₹{amount:.2f}\n\n"
            f"Print it and mark *Ready* to notify the customer."
        )
    except Exception as sa_exc:
        logger.warning("staff alert (paid job %s) failed: %s", ref_id, sa_exc)
    logger.info(f"Job {ref_id} marked Paid")


# ── Staff PIN endpoints ───────────────────────────────────────────────────────

ADMIN_PASSWORD_HASH = os.environ.get("ADMIN_PASSWORD_HASH", "")


def _sha256(value: str) -> str:
    """SHA-256 — used for admin password comparison only. Do NOT use for PIN hashing."""
    return hashlib.sha256(value.encode()).hexdigest()


def _compress_lossless(data: bytes, mime: str) -> bytes:
    """Lossless PNG-only optimisation. All other types pass through unchanged.

    Never re-encodes JPEG (already lossy). If the compressed PNG is larger than
    the original, the original bytes are returned unchanged.
    """
    if mime != "image/png":
        return data
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(data))
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        compressed = buf.getvalue()
        return compressed if len(compressed) < len(data) else data
    except Exception:
        return data  # on any error, use original unchanged


def _auth_admin_pw(pw: str) -> bool:
    """Return True if pw matches the ADMIN_PASSWORD_HASH env var via HMAC."""
    return bool(ADMIN_PASSWORD_HASH) and hmac.compare_digest(
        _sha256(pw), ADMIN_PASSWORD_HASH
    )


def _fmt_phone(phone: str) -> str:
    """Format a phone number for display. 919495706405 → +91 94957 06405."""
    if len(phone) == 12 and phone.startswith("91"):
        return f"+91 {phone[2:7]} {phone[7:]}"
    return ("+" + phone) if not phone.startswith("+") else phone


# ── PBKDF2 PIN hashing ────────────────────────────────────────────────────────
import secrets as _sec

_PBKDF2_ITER = 260_000

def _hash_pin(pin: str) -> tuple[str, str]:
    """Return (hash_hex, salt_hex) using PBKDF2-HMAC-SHA256."""
    salt = _sec.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt.encode(), _PBKDF2_ITER).hex()
    return h, salt

def _verify_pin(pin: str, stored_hash: str, stored_salt: str | None) -> bool:
    """Constant-time PIN verify. Handles legacy SHA-256 (salt=None) and PBKDF2."""
    if stored_salt is None:
        return hmac.compare_digest(stored_hash, hashlib.sha256(pin.encode()).hexdigest())
    expected = hashlib.pbkdf2_hmac("sha256", pin.encode(), stored_salt.encode(), _PBKDF2_ITER).hex()
    return hmac.compare_digest(stored_hash, expected)


def _handle_internal_notify_owner(h, body: bytes) -> None:
    """Internal endpoint for trusted local scripts to send a WhatsApp alert.

    Auth: shared secret in JSON body (`secret` field) compared against
    UPTIME_NOTIFY_SECRET env var. Constant-time comparison to avoid
    timing leaks.

    Body: {"secret": "<hex>", "message": "<text>"}
    Returns 200 {"sent": true} on success, 401 on bad secret, 400 on
    malformed body, 500 if WhatsApp send fails.
    """
    expected = os.environ.get("UPTIME_NOTIFY_SECRET", "")
    if not expected:
        _json_response(h, 503, {"error": "alerting disabled (UPTIME_NOTIFY_SECRET unset)"})
        return
    try:
        data = json.loads(body or b"{}")
    except Exception:
        _json_response(h, 400, {"error": "invalid JSON"})
        return
    provided = str(data.get("secret", ""))
    if not hmac.compare_digest(provided, expected):
        _json_response(h, 401, {"error": "bad secret"})
        return
    message = str(data.get("message", "")).strip()
    if not message or len(message) > 4000:
        _json_response(h, 400, {"error": "message must be 1-4000 chars"})
        return
    owner_phone = os.environ.get("OWNER_PHONE", "919495706405")
    try:
        from whatsapp_notify import _send_meta
        ok = _send_meta(owner_phone, message)
    except Exception as e:
        logger.exception("notify-owner: send failed")
        _json_response(h, 500, {"sent": False, "error": str(e)[:200]})
        return
    _json_response(h, 200 if ok else 500, {"sent": bool(ok)})


def _handle_health(h) -> None:
    """Lightweight health check for external uptime monitoring.

    Returns 200 with {"ok": true, "checks": {...}} when every required env
    var is present. Returns 503 with the same shape (ok=false) otherwise.
    Does NOT make any external network calls — this is a liveness probe.
    Safe to expose publicly: only emits booleans, never secret values.
    """
    required = {
        "meta_token":   bool(os.environ.get("META_SYSTEM_USER_TOKEN")),
        "meta_phone":   bool(os.environ.get("META_PHONE_NUMBER_ID")),
        "supabase_url": bool(os.environ.get("SUPABASE_URL")),
        "supabase_key": bool(os.environ.get("SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_KEY")),
        "razorpay_key": bool(os.environ.get("RAZORPAY_KEY_ID")),
        "razorpay_sec": bool(os.environ.get("RAZORPAY_WEBHOOK_SECRET")),
    }
    all_ok = all(required.values())
    payload = {
        "ok": all_ok,
        "service": "printosky-api",
        "checks": required,
        "ts": datetime.utcnow().isoformat() + "Z",
    }
    _json_response(h, 200 if all_ok else 503, payload)


def _send_cors_headers(h) -> None:
    """Attach CORS headers. Endpoints are individually auth-gated so * is safe."""
    h.send_header("Access-Control-Allow-Origin",  "*")
    h.send_header("Access-Control-Allow-Methods", "POST, GET, PATCH, OPTIONS")
    h.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Hub-Signature-256, X-Razorpay-Signature, X-Staff-Pin, X-Student-Phone, X-Admin-Password, X-Whatsapp-Phone")
    h.send_header("Access-Control-Max-Age",       "86400")


def _json_response(h, status: int, data: dict) -> None:
    body = json.dumps(data).encode()
    h.send_response(status)
    h.send_header("Content-Type", "application/json")
    _send_cors_headers(h)
    h.end_headers()
    h.wfile.write(body)


def _handle_staff_set_pin(h, body: bytes) -> None:
    """POST /staff/set-pin — staff changes own PIN using current PIN as auth."""
    try:
        payload = json.loads(body)
        staff_id  = payload.get("staff_id", "").strip().lower()
        current   = payload.get("current_pin", "").strip()
        new_pin   = payload.get("new_pin", "").strip()
    except Exception:
        _json_response(h, 400, {"error": "Invalid JSON"})
        return

    if not staff_id or not current or not new_pin:
        _json_response(h, 400, {"error": "staff_id, current_pin, new_pin required"})
        return
    if not new_pin.isdigit() or len(new_pin) != 4:
        _json_response(h, 400, {"error": "new_pin must be 4 digits"})
        return

    from db_cloud import _client
    try:
        result = _client().table("staff").select("pin_hash,pin_salt,active").eq("id", staff_id).execute()
        if not result.data:
            _json_response(h, 404, {"error": "Staff not found"})
            return
        row = result.data[0]
        if not row.get("active"):
            _json_response(h, 403, {"error": "Account inactive"})
            return
        if not _verify_pin(current, row["pin_hash"], row.get("pin_salt")):
            _json_response(h, 403, {"error": "Current PIN incorrect"})
            return
        new_hash, new_salt = _hash_pin(new_pin)
        _client().table("staff").update({"pin_hash": new_hash, "pin_salt": new_salt}).eq("id", staff_id).execute()
        _json_response(h, 200, {"ok": True, "message": "PIN updated"})
        logger.info(f"Staff {staff_id} changed own PIN")
    except Exception as e:
        logger.error(f"set-pin error: {e}")
        _json_response(h, 500, {"error": "Server error"})


def _mint_supabase_jwt():
    """Sign into Supabase Auth (password grant) and return an ``access_token``
    JWT for RLS-protected reads, or ``None``. Best-effort; never raises.

    Mirrors ``netlify/functions/auth.js``: a single shared Supabase Auth user
    (``SUPABASE_AUTH_EMAIL`` / ``SUPABASE_AUTH_PASSWORD``) issues an
    ``authenticated``-role JWT so cloud staff tools (the Jobs console) can read
    RLS-protected tables off-LAN with only a PIN — no store-PC token hop. When
    the auth env vars are unset, returns ``None`` and the frontend falls back to
    the netlify auth function.
    """
    try:
        url    = os.environ.get("SUPABASE_URL")
        apikey = os.environ.get("SUPABASE_KEY") or os.environ.get("SUPABASE_SERVICE_KEY")
        email  = os.environ.get("SUPABASE_AUTH_EMAIL")
        pw     = os.environ.get("SUPABASE_AUTH_PASSWORD")
        if not (url and apikey and email and pw):
            return None
        req = urllib.request.Request(
            f"{url}/auth/v1/token?grant_type=password",
            data=json.dumps({"email": email, "password": pw}).encode(),
            headers={"Content-Type": "application/json", "apikey": apikey},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read() or b"{}")
        return data.get("access_token")
    except Exception as e:
        logger.warning(f"supabase jwt mint failed: {e}")
        return None


def _handle_staff_login(h, body: bytes) -> None:
    """POST /staff/login — verify a staff PIN against active staff in Supabase,
    independent of any store PC.

    The store-PC login (print_server ``/staff-login``) only works on the store
    LAN. This cloud endpoint lets staff authenticate from any network (e.g. the
    office / PRIOFF box) so cloud tools — order-v2 staff mode, the Jobs console —
    work off-LAN. Returns ``{ok, staff_id, name}`` on match. It deliberately does
    NOT create a ``staff_sessions`` row; that activity tracking stays the store
    PC's job for on-LAN logins.
    """
    try:
        payload = json.loads(body or b"{}")
        pin = (payload.get("pin") or "").strip()
    except Exception:
        _json_response(h, 400, {"error": "Invalid JSON"})
        return
    if not pin.isdigit() or not (4 <= len(pin) <= 8):
        _json_response(h, 400, {"ok": False, "error": "pin must be 4-8 digits"})
        return
    try:
        from db_cloud import _client
        result = (
            _client()
            .table("staff")
            .select("id,name,pin_hash,pin_salt")
            .eq("active", 1)
            .execute()
        )
        for r in (result.data or []):
            if _verify_pin(pin, r["pin_hash"], r.get("pin_salt")):
                logger.info(f"Staff {r['id']} cloud PIN login")
                _json_response(h, 200, {
                    "ok": True, "staff_id": r["id"], "name": r.get("name") or r["id"],
                    # Authenticated-role JWT so the Jobs console reads live data
                    # off-LAN with only the PIN (None if auth env unset).
                    "supabase_jwt": _mint_supabase_jwt(),
                })
                return
        _json_response(h, 401, {"ok": False, "error": "Incorrect PIN"})
    except Exception as e:
        logger.error(f"staff/login error: {e}")
# Console credential type -> env var holding its SHA-256 hash. Mirrors ENV_KEY
# in netlify/functions/auth.js, which is the implementation the consoles on the
# Netlify origin actually reach; this handler serves the same contract for
# requests that arrive at the Vercel origin. `admin` is deliberately absent: it
# uses PBKDF2, below.
_AUTH_TYPE_ENV = {
    "superadmin": "SUPERADMIN_SHA256_HASH",
    "store":      "STORE_SHA256_HASH",
    "mis":        "MIS_SHA256_HASH",
    "staff":      "STAFF_TOKEN_HASH",
}

# The admin console password is PBKDF2, not SHA-256, and at a different
# iteration count from _PBKDF2_ITER (which is for staff PINs). 600_000 matches
# netlify/functions/auth.js; the two MUST stay equal or an admin password set
# on one origin will not verify on the other.
_ADMIN_PBKDF2_ITER = 600_000


def _verify_admin_password(password: str) -> bool:
    """Constant-time PBKDF2 check of the admin console password.

    Returns False when ADMIN_PBKDF2_HASH/ADMIN_PBKDF2_SALT are unset or
    malformed — an unconfigured deployment refuses admin logins rather than
    allowing them.
    """
    expected = os.environ.get("ADMIN_PBKDF2_HASH", "")
    salt_hex = os.environ.get("ADMIN_PBKDF2_SALT", "")
    if not (expected and salt_hex):
        logger.error(
            "auth: admin credential rejected — ADMIN_PBKDF2_HASH/ADMIN_PBKDF2_SALT "
            "are not set on this deployment"
        )
        return False
    try:
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        logger.error("auth: ADMIN_PBKDF2_SALT is not valid hex — admin login refused")
        return False
    derived = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt, _ADMIN_PBKDF2_ITER, 32
    ).hex()
    return hmac.compare_digest(derived, expected)


def _handle_auth_legacy(h, body: bytes) -> None:
    """POST /.netlify/functions/auth, /auth or /auth/login
    Verifies a staff PIN or a typed console credential and returns
    {ok, supabase_jwt}.

    Mirrors netlify/functions/auth.js. Body: {type, password} where type is
    admin | superadmin | store | mis | staff, or {pin} / {password} carrying a
    4-8 digit staff PIN (checked against the staff table, no type needed).

    **Every path fails closed.** An unmatched credential, an unknown or missing
    type, a type whose hash env var is unset, and a failed staff lookup are all
    401. A credential is never accepted merely for being non-empty.

    That was F01: this handler used to fall through to an unconditional grant,
    so any non-empty password returned a real `authenticated`-role Supabase JWT
    from _mint_supabase_jwt() — the exact role RLS was tightened to in SEC-4.
    Configuring a hash did not help either; a NON-MATCHING hash fell through to
    the same grant. See docs/reviews/2026-09-10-professional-review.md (F01) and
    docs/reviews/2026-09-17-four-role-architecture-review.md (S3.1).
    """
    try:
        payload = json.loads(body or b"{}")
    except Exception:
        _json_response(h, 400, {"error": "Invalid JSON"})
        return

    password  = str(payload.get("password") or payload.get("pin") or "").strip()
    cred_type = str(payload.get("type") or "").strip().lower()

    if not password:
        _json_response(h, 401, {"ok": False, "error": "Invalid credentials"})
        return

    # Staff PIN — verified against the staff table, not an env hash.
    if password.isdigit() and 4 <= len(password) <= 8:
        try:
            from db_cloud import _client
            result = (
                _client()
                .table("staff")
                .select("id,name,pin_hash,pin_salt")
                .eq("active", 1)
                .execute()
            )
            for r in (result.data or []):
                if _verify_pin(password, r["pin_hash"], r.get("pin_salt")):
                    _json_response(h, 200, {
                        "ok": True,
                        "staff_id": r["id"],
                        "name": r.get("name") or r["id"],
                        "supabase_jwt": _mint_supabase_jwt(),
                    })
                    return
        except Exception as e:
            # A lookup that cannot run is not a lookup that passed.
            logger.error("auth: staff PIN check failed, refusing login: %s", e)
        _json_response(h, 401, {"ok": False, "error": "Invalid credentials"})
        return

    # Typed console credential.
    granted = False
    if cred_type == "admin":
        granted = _verify_admin_password(password)
    elif cred_type in _AUTH_TYPE_ENV:
        env_key  = _AUTH_TYPE_ENV[cred_type]
        expected = os.environ.get(env_key, "")
        if not expected:
            logger.error(
                "auth: %s credential rejected — %s is not set on this deployment",
                cred_type, env_key,
            )
        else:
            granted = hmac.compare_digest(_sha256(password), expected)
    else:
        logger.warning("auth: rejected credential with unknown type %r", cred_type)

    if granted:
        _json_response(h, 200, {"ok": True, "supabase_jwt": _mint_supabase_jwt()})
        return

    _json_response(h, 401, {"ok": False, "error": "Invalid credentials"})


# ── Transcripts DOCX Export ──────────────────────────────────────────────────
_CHILLU_MAP = {
    "\u0d7b": "\u0d23\u0d4d\u200d", # ൺ
    "\u0d7c": "\u0d33\u0d4d\u200d", # ൾ
    "\u0d7d": "\u0d30\u0d4d\u200d", # ർ
    "\u0d7e": "\u0d28\u0d4d\u200d", # ൻ
    "\u0d7f": "\u0d32\u0d4d\u200d", # ൽ
    "\u0d7a": "\u0d23\u0d4d\u200d", # ൺ
}

def _replace_chillus(text: str) -> str:
    for chillu, replacement in _CHILLU_MAP.items():
        text = text.replace(chillu, replacement)
    return text

def _split_malayalam_english(text: str):
    pattern = re.compile(r"([\u0d00-\u0d7f\u200d]+)")
    parts = pattern.split(text)
    segments = []
    for part in parts:
        if not part:
            continue
        is_mal = any(("\u0d00" <= char <= "\u0d7f") or (char == "\u200d") for char in part)
        segments.append((part, is_mal))
    return segments

def _build_transcript_docx_bytes(content_text: str) -> bytes:
    import docx
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt
    import io

    # Strip inline low-confidence markers if present
    content_text = re.sub(r"\[low:\d+%\](.*?)\[/low\]", r"\1", content_text)

    doc = docx.Document()
    lines = content_text.splitlines()
    first_page = True

    for line in lines:
        line_strip = line.strip()
        if not line_strip:
            doc.add_paragraph()
            continue

        if line_strip.startswith("==="):
            if not first_page:
                doc.add_page_break()
            else:
                first_page = False
            p = doc.add_paragraph()
            run = p.add_run(line_strip)
            run.bold = True
            run.font.size = Pt(11)
            run.font.color.rgb = docx.shared.RGBColor(128, 0, 128)
            continue

        p = doc.add_paragraph()
        processed_line = _replace_chillus(line_strip)
        segments = _split_malayalam_english(processed_line)

        for part_text, is_mal in segments:
            run = p.add_run(part_text)
            rPr = run._r.get_or_add_rPr()
            rFonts = OxmlElement('w:rFonts')

            if is_mal:
                rFonts.set(qn('w:ascii'), 'AnjaliOldLipi')
                rFonts.set(qn('w:hAnsi'), 'AnjaliOldLipi')
                rFonts.set(qn('w:cs'), 'AnjaliOldLipi')
                rPr.append(rFonts)

                sz = OxmlElement('w:sz')
                sz.set(qn('w:val'), '26') # 13 pt
                rPr.append(sz)

                szCs = OxmlElement('w:szCs')
                szCs.set(qn('w:val'), '26')
                rPr.append(szCs)
            else:
                rFonts.set(qn('w:ascii'), 'Times New Roman')
                rFonts.set(qn('w:hAnsi'), 'Times New Roman')
                rFonts.set(qn('w:cs'), 'Times New Roman')
                rPr.append(rFonts)

                sz = OxmlElement('w:sz')
                sz.set(qn('w:val'), '22') # 11 pt
                rPr.append(sz)

                szCs = OxmlElement('w:szCs')
                szCs.set(qn('w:val'), '22')
                rPr.append(szCs)

    stream = io.BytesIO()
    doc.save(stream)
    return stream.getvalue()

def _handle_transcripts_export_docx(h, parsed_path: str) -> None:
    qs = parse_qs(urlparse(parsed_path).query)
    filename = (qs.get("filename", [""])[0]).strip()
    if not filename:
        _json_response(h, 400, {"error": "Missing filename parameter"})
        return

    filename = os.path.basename(filename)
    base_name = os.path.splitext(filename)[0]

    try:
        from db_cloud import _client
        result = (
            _client()
            .table("manuscript_transcripts")
            .select("content,filename")
            .eq("filename", filename)
            .execute()
        )
        data = result.data or []
        content_text = ""
        if data and data[0].get("content"):
            content_text = data[0]["content"]

        if not content_text:
            _json_response(h, 404, {"error": f"No transcript content found for {filename}"})
            return

        docx_bytes = _build_transcript_docx_bytes(content_text)

        h.send_response(200)
        h.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        h.send_header("Content-Disposition", f'attachment; filename="{base_name}_transcript.docx"')
        h.send_header("Content-Length", str(len(docx_bytes)))
        _send_cors_headers(h)
        h.end_headers()
        h.wfile.write(docx_bytes)
    except Exception as e:
        logger.error(f"export-docx error: {e}")
        _json_response(h, 500, {"error": f"Failed to export docx: {e}"})


def _handle_staff_resume(h, body: bytes) -> None:
    """POST /staff/resume — resume bot for a customer held by staff.

    Lifts the ``staff_hold`` (restores the prior step) and clears the
    ``needs_human`` SOS flag. Requires the admin password.
    """
    try:
        payload  = json.loads(body)
        phone    = payload.get("phone", "").strip()
        admin_pw = payload.get("admin_password", "").strip()
    except Exception:
        _json_response(h, 400, {"error": "Invalid JSON"})
        return

    if not _auth_admin_pw(admin_pw):
        _json_response(h, 403, {"error": "Unauthorized"})
        return

    if not phone:
        _json_response(h, 400, {"error": "phone required"})
        return

    from db_cloud import _client, save_session
    try:
        result = _client().table("bot_sessions").select("prev_step").eq("phone", phone).execute()
        if not result.data:
            _json_response(h, 404, {"error": "No session found for this phone"})
            return
        prev_step = result.data[0].get("prev_step") or "size"
        save_session("supabase", phone, step=prev_step, needs_human=False)
        _json_response(h, 200, {"ok": True, "message": f"Bot resumed for {phone} at step={prev_step}"})
        logger.info(f"Staff resumed bot for {phone} at step={prev_step}")
    except Exception as e:
        logger.error(f"staff-resume error: {e}")
        _json_response(h, 500, {"error": "Server error"})


# ── Admin handlers (extracted to api/handlers_admin.py) ─────────────────────
from api.handlers_admin import (  # noqa: E402
    _handle_admin_book_order_confirm,
    _handle_admin_balance_received,
    _handle_admin_book_order_create,
    _handle_admin_book_order_deliver,
    _handle_admin_book_order_dispatch,
    _handle_admin_book_order_edit,
    _handle_admin_book_order_pack,
    _handle_admin_import_manifest,
    _handle_admin_import_manifest_apply,
    _handle_admin_payments_to_verify,
    _handle_admin_verify_payment,
    _handle_admin_capture,
    _handle_admin_mark_paid,
    _handle_admin_book_order_settle_divya,
    _handle_admin_book_orders_list,
    _handle_admin_book_board,
    _handle_admin_book_order_cancel,
    _handle_admin_return_close,
    _handle_admin_return_create,
    _handle_admin_return_received,
    _handle_admin_return_settle,
    _handle_admin_returns_list,
    _handle_admin_dispatch_sheet,
    _handle_admin_contacts_seen,
    _handle_admin_contacts_search,
    _handle_admin_contact_note,
    _handle_admin_contact_note_delete,
    _handle_admin_contact_notes,
    _handle_admin_contact_pin,
    _handle_admin_conversations,
    _handle_admin_divya_ledger,
    _handle_admin_ads_report,
    _handle_admin_format_fixer,
    _handle_admin_health_models,
    _handle_admin_operator_queue_claim,
    _handle_admin_operator_queue_deliver,
    _handle_admin_operator_queue_depth,
    _handle_admin_operator_queue_get,
    _handle_admin_operator_queue_list,
    _handle_admin_reset_pin,
    _handle_admin_send,
    _handle_admin_start_book_order,
    _handle_admin_run_cart_nudge,
    _handle_admin_send_file,
    _handle_admin_thread,
    _handle_admin_upload_token,
    _handle_admin_notes_queue,
    _handle_admin_notes_moderate,
    _handle_admin_sign_storage,
)





# ── Academic project order endpoints ─────────────────────────────────────────

def _acad_auth_staff(h) -> bool:
    """Return True if X-Staff-Pin matches any active staff member in Supabase,
    or if X-Admin-Password is valid."""
    admin_pw = h.headers.get("X-Admin-Password", "").strip()
    if admin_pw and _auth_admin_pw(admin_pw):
        return True

    pin = h.headers.get("X-Staff-Pin", "").strip()
    if not pin:
        return False
    try:
        from db_cloud import _client
        result = (
            _client()
            .table("staff")
            .select("id,pin_hash,pin_salt")
            .eq("active", 1)
            .execute()
        )
        return any(
            _verify_pin(pin, r["pin_hash"], r.get("pin_salt"))
            for r in (result.data or [])
        )
    except Exception as e:
        logger.error(f"_acad_auth_staff Supabase error: {e}")
        return False


def _acad_auth_student(h, pid: str) -> bool:
    """Return True if X-Student-Phone matches the order's whatsapp_phone."""
    phone = h.headers.get("X-Student-Phone", "").strip()
    if not phone:
        return False
    try:
        from db_cloud_academic import get_order
        order = get_order(pid)
        return bool(order and order.get("whatsapp_phone") == phone)
    except Exception:
        return False


# ── Referral store-credit redemption (staff endpoints) ──────────────────────

# ── Referral handlers (extracted to api/handlers_referrals.py) ──────────────
from api.handlers_referrals import (  # noqa: E402
    _handle_referrals_balance,
    _handle_referrals_credits,
    _handle_referrals_leaderboard,
    _handle_referrals_redeem,
)









# ── Academic handlers (extracted to api/handlers_academic.py) ───────────────
from api.handlers_academic import (  # noqa: E402
    _handle_acad_approve_chapters,
    _handle_acad_approve_final,
    _handle_acad_deliver,
    _handle_acad_finalize,
    _handle_acad_generate,
    _handle_acad_order_get,
    _handle_acad_orders_get,
    _handle_acad_orders_post,
    _handle_acad_razorpay_webhook,
    _handle_acad_revise,
)



def _handle_track(h, code: str) -> None:
    """GET /api/track/<code> — public read-only order tracker.

    Returns minimum-PII status + (only after status='Ready') the pickup
    location. Pickup codes are 30^4=810k random tokens so brute-forcing is
    impractical; non-existent codes return 404 (no information leaked about
    code-validity vs. code-existence).
    """
    try:
        from pickup_code import is_valid_pickup_code
        if not is_valid_pickup_code(code):
            _json_response(h, 400, {"error": "invalid pickup code format"})
            return

        from db_cloud import _client
        client = _client()
        job_rows = (
            client.table("jobs")
            .select("status,customer_name,assigned_store_id,store_id,"
                    "received_at,pickup_ready_at,delivered_at,pickup_code")
            .eq("pickup_code", code)
            .limit(1)
            .execute()
        )
        rows = getattr(job_rows, "data", None) or []
        if not rows:
            _json_response(h, 404, {"error": "not found"})
            return

        job = rows[0]
        status = (job.get("status") or "").strip() or "Pending"
        is_ready_or_later = status in {"Ready", "Delivered", "Completed", "Printed"}

        partner_id = job.get("assigned_store_id") or job.get("store_id") or "OSP"
        pickup_label = None
        pickup_address = None
        if is_ready_or_later:
            partner_rows = (
                client.table("partners")
                .select("display_pickup_label,pickup_address,name")
                .eq("store_id", partner_id)
                .limit(1)
                .execute()
            )
            prows = getattr(partner_rows, "data", None) or []
            if prows:
                pickup_label = prows[0].get("display_pickup_label")
                pickup_address = prows[0].get("pickup_address") or prows[0].get("name")

        full_name = (job.get("customer_name") or "").strip()
        first_name = full_name.split()[0] if full_name else None

        _json_response(h, 200, {
            "pickup_code":     code,
            "status":          status,
            "first_name":      first_name,
            "received_at":     job.get("received_at"),
            "pickup_ready_at": job.get("pickup_ready_at"),
            "delivered_at":    job.get("delivered_at"),
            "pickup_label":    pickup_label,
            "pickup_address":  pickup_address,
        })
    except Exception as e:
        logger.error(f"track lookup error for {code!r}: {e}")
        _json_response(h, 500, {"error": "server error"})


























# ── Operator queue (P0 Day 2.5) ──────────────────────────────────────────────





def _report_undelivered_messages(hours: int = 24) -> dict:
    """Read the undelivered rollup and report it once. Never raises."""
    from db_cloud import undelivered_since
    snap = undelivered_since(hours)
    try:
        from ops_watchdog import report
        if not snap.get("ok"):
            report("whatsapp.delivery", False,
                   "could not check whether recent replies were delivered")
        elif snap["failed"]:
            report("whatsapp.delivery", False,
                   f"{snap['failed']} messages to {snap['recipients']} people "
                   f"were accepted by WhatsApp and never delivered in the last "
                   f"{hours}h — usually the 24h reply window closing, so those "
                   f"customers were answered into thin air.")
        else:
            report("whatsapp.delivery", True, "every recent reply was delivered")
    except Exception as exc:
        logger.error("could not report undelivered messages: %s", exc)
    return snap


def _instagram_waiting_line(lines: list) -> int:
    """Append the Instagram handoff queue to the digest. Returns the count.

    Reported through ops_watchdog as well, because a DM waiting on a person is
    the one thing on this channel nothing else watches: there is no SLA sweep
    over instagram_threads and no needs_human pill in the console.
    """
    from db_cloud import instagram_waiting
    snap = instagram_waiting()
    try:
        from ops_watchdog import report
        if not snap.get("ok"):
            report("instagram.queue", False,
                   "could not read the Instagram handoff queue")
        else:
            report("instagram.queue", snap["waiting"] == 0,
                   f"{snap['waiting']} Instagram DMs waiting on a person"
                   if snap["waiting"] else "no Instagram DM is waiting")
    except Exception as exc:
        logger.error("could not report the Instagram queue: %s", exc)

    if snap.get("waiting"):
        who = ", ".join(str(x) for x in snap["sample"])
        lines.append("")
        lines.append(f"\U0001F4F8 *Instagram DMs waiting: {snap['waiting']}* ({who})")
        lines.append("  Reply in the Instagram app — not in Conversations.")
    return snap.get("waiting", 0)


def _handle_cron_chat_audit(h) -> None:
    """GET /cron/chat-audit — twice-daily (10:00 & 18:00 IST) chat-health digest.

    Reports the human-handoff queue — chats the bot already auto-acked and handed
    to a person, which the SLA cron CANNOT see (the auto-ack counts as a reply) —
    plus any inbound still unanswered > 1h. Sends one digest to the alert
    recipient (Anu when ANU_ALERT_PHONE is set). Read-only; safe to run anytime.
    """
    expected = os.environ.get("CRON_SECRET", "")
    if expected and h.headers.get("Authorization", "") != f"Bearer {expected}":
        _json_response(h, 401, {"error": "Unauthorized"})
        return
    try:
        from db_cloud import chat_audit_snapshot
        from whatsapp_notify import _send

        from db_cloud import clear_needs_human

        snap = chat_audit_snapshot()
        handoffs = snap.get("open_handoffs", [])
        stale = snap.get("handled_stale", [])
        unanswered = snap.get("unanswered", [])
        pinned = snap.get("pinned", [])
        inbound_24h = (snap.get("counts") or {}).get("inbound", "?")

        # Self-heal: a human already replied to these (last outbound isn't an
        # ack), so the needs_human flag is stale — clear it.
        resolved = 0
        for s in stale:
            if clear_needs_human(s.get("phone")):
                resolved += 1

        lines = ["🗒️ *Printosky chat audit*", ""]
        # A sweep running on a lossy fallback is reported here rather than left
        # in a log: the digest is the channel a human already reads, and it is
        # bounded to twice a day (docs/FAIL_LOUD.md).
        degraded = snap.get("degraded") or []
        if degraded:
            lines.append("⚠️ *This audit is degraded*")
            for d in degraded:
                lines.append(f"• {d}")
            lines.append("")
        if handoffs:
            lines.append(f"🧑 *Waiting for a human: {len(handoffs)}*")
            for hf in handoffs[:10]:
                age = hf.get("age_hours")
                age_s = f"{age:.0f}h" if isinstance(age, (int, float)) else "?"
                step = f" ({hf['step']})" if hf.get("step") else ""
                lines.append(f"• {_fmt_phone(hf['phone'])} — {age_s}{step}")
            if len(handoffs) > 10:
                lines.append(f"  …and {len(handoffs) - 10} more")
        else:
            lines.append("🧑 Handoff queue: clear ✅")
        if resolved:
            lines.append(f"♻️ Auto-resolved {resolved} already-replied")
        lines.append("")
        if unanswered:
            sample = ", ".join("…" + (b.get("phone") or "")[-4:] for b in unanswered[:5])
            lines.append(f"⏰ *Unanswered > 1h: {len(unanswered)}* ({sample})")
        else:
            lines.append("⏰ Unanswered > 1h: none ✅")
        # Pinned chats staff flagged for manual follow-up — surfaced so a
        # promised "I'll sort this out later" isn't forgotten.
        if pinned:
            lines.append("")
            lines.append(f"📌 *Pinned for follow-up: {len(pinned)}*")
            for p in pinned[:10]:
                age = p.get("age_hours")
                if isinstance(age, (int, float)):
                    age_s = f"{age / 24:.0f}d" if age >= 24 else f"{age:.0f}h"
                else:
                    age_s = "?"
                # Strip WhatsApp markdown chars so a note can't mangle the digest.
                note = (p.get("last_note") or "").translate({ord(c): " " for c in "*_~`"})
                note_s = f" — {note[:40]}" if note.strip() else ""
                lines.append(f"• {_fmt_phone(p['phone'])} ({age_s}){note_s}")
            if len(pinned) > 10:
                lines.append(f"  …and {len(pinned) - 10} more")
        # Replies WhatsApp accepted and then dropped. Invisible everywhere else:
        # the send returns 200, the console says nothing, and the customer is
        # simply never answered. Reported here rather than from the status
        # callback because that runs on Vercel, where ops_watchdog keeps no
        # state between invocations and so could not dedup a burst.
        undelivered = _report_undelivered_messages()
        # Instagram threads have no reply box in the Conversations console and
        # no SLA sweep watching them, so the digest is the only routine thing
        # that will ever mention one.
        insta = _instagram_waiting_line(lines)
        lines.append("")
        if undelivered.get("failed"):
            sample = ", ".join("…" + (p or "")[-4:] for p in undelivered["sample"])
            lines.append(f"📵 *Not delivered (24h): {undelivered['failed']}* to "
                         f"{undelivered['recipients']} people ({sample})")
            lines.append("  Usually the 24h reply window — answer sooner, or "
                         "use a template.")
        lines.append(f"📥 Inbound (24h): {inbound_24h}")
        lines.append("Open printosky.com/admin → *Conversations* → 'Needs human'.")
        msg = "\n".join(lines)

        # Concise one-liner for the template ({{1}}); the full digest above is
        # the free-form fallback and also lives in the admin panel.
        oldest_h = max((hf.get("age_hours") or 0) for hf in handoffs) if handoffs else 0
        summary = (
            (f"{len(handoffs)} waiting for a human"
             + (f" (oldest {oldest_h:.0f}h)" if handoffs else ""))
            + f"; {len(unanswered)} unanswered >1h; {inbound_24h} inbound/24h"
            + (f"; {len(pinned)} pinned" if pinned else "")
            + (f"; auto-resolved {resolved}" if resolved else "")
        )
        from datetime import datetime, timezone, timedelta
        when = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%d %b %H:%M IST")
        from whatsapp_notify import send_ops_alert
        sent = send_ops_alert(_alert_phone(), summary, when, fallback=msg)
        _json_response(h, 200, {
            "ok": True,
            "handoffs": len(handoffs),
            "resolved": resolved,
            "unanswered": len(unanswered),
            "pinned": len(pinned),
            "undelivered": undelivered.get("failed", 0),
            "instagram_waiting": insta,
            "alerted": bool(sent),
        })
    except Exception as exc:
        logger.error("chat-audit cron error: %s", exc)
        _json_response(h, 500, {"error": str(exc)})


def _handle_cron_sla_check(h) -> None:
    """GET /cron/sla-check — Vercel cron entry point.

    Finds customers whose latest inbound is > 1h old without a reply, and pings
    OWNER_ALERT_PHONE so the owner knows to check the admin Conversations tab.
    Each customer is alerted at most once per 6h (cooldown).

    Auth: Vercel sends `Authorization: Bearer ${CRON_SECRET}` on cron requests
    when CRON_SECRET is set. If unset, the endpoint is reachable but harmless
    (it only reads + alerts).
    """
    expected = os.environ.get("CRON_SECRET", "")
    if expected:
        if h.headers.get("Authorization", "") != f"Bearer {expected}":
            _json_response(h, 401, {"error": "Unauthorized"})
            return
    try:
        from db_cloud import find_sla_breaches, mark_sla_alerted
        from whatsapp_notify import _send

        breaches = find_sla_breaches(threshold_hours=1, alert_cooldown_hours=6)
        sent = False
        if breaches:
            count = len(breaches)
            sample = ", ".join("…" + (b["phone"] or "")[-4:] for b in breaches[:5])
            msg = (
                "⏰ *Printosky SLA alert*\n\n"
                f"{count} customer{'s' if count != 1 else ''} waiting > 1 hour for a reply.\n"
                f"Numbers (last 4): {sample}\n\n"
                "Please check oxygen admin → *Conversations* tab and reply, "
                "or visit printosky.com/admin."
            )
            summary = (f"{count} customer{'s' if count != 1 else ''} waiting >1h "
                       f"for a reply (last4: {sample})")
            sent = _alert_ops(summary, msg)
            if sent:
                for b in breaches:
                    mark_sla_alerted(b["phone"])
            else:
                logger.warning("SLA alert send failed (template + free-form both failed)")
        _json_response(h, 200, {
            "ok": True,
            "breaches": len(breaches),
            "alerted": bool(sent and breaches),
        })
    except Exception as exc:
        logger.error("SLA cron error: %s", exc)
        _json_response(h, 500, {"error": str(exc)})


# ── Store-PC liveness watcher ─────────────────────────────────────────────────
# The store PC writes daily_summary.synced_at (naive IST wall-clock text) every
# ~5 min. This cron treats that as a heartbeat: if it goes stale the PC is down.
# We monitor OSP — the customer-facing store PC whose downtime blocks printing.
# PRIOFF (the Nattika office / back-office box, e.g. manuscript transcription) is
# not a heartbeating store PC, so it's intentionally not monitored here.
STORE_PC_MONITOR_ID  = os.environ.get("STORE_PC_MONITOR_ID", "OSP")
STORE_PC_OFFLINE_MIN = int(os.environ.get("STORE_PC_OFFLINE_MIN", "20"))

# Every store whose PC is watched for liveness. The one above additionally gets
# the opening/closing digest ritual; the rest get plain offline/online alerts.
# Nattika was absent from this list for its whole life, so a dead PRINTK PC
# could never have raised anything.
STORE_PC_MONITOR_IDS = [s.strip() for s in os.environ.get(
    "STORE_PC_MONITOR_IDS", "OSP,PRINTK,PRIOFF").split(",") if s.strip()]

# A live store PC writes printer counters every 5 minutes. When PRINTK's Epson
# moved to a new IP on ~11 Aug 2026 the PC kept syncing happily while its
# printer pipeline was dead — heartbeat green, counters frozen for a week. So
# liveness is not enough: the cloud also checks that the data is moving.
STORE_COUNTER_STALE_MIN = int(os.environ.get("STORE_COUNTER_STALE_MIN", "180"))

# A store PC only updates at boot, so being a few hours behind main is normal,
# not news. This is how long a box may keep running a build that is not the
# deployed one before that counts as an outage: one full overnight cycle plus
# most of a day.
STORE_BUILD_STALE_HOURS = float(os.environ.get("STORE_BUILD_STALE_HOURS", "36"))

# A device that stopped reporting is not a stale box, it is a retired one — the
# PRINTK row for the machine that became PRIOFF has not been seen since 19 Aug
# and must never alert. Only devices seen inside this window are judged.
STORE_BUILD_DEVICE_MAX_AGE_H = float(os.environ.get("STORE_BUILD_DEVICE_MAX_AGE_H", "24"))

# Stores that are not expected to write printer counters at all. PRIOFF is a
# back-office box sharing the Nattika counter's Epson with poll_printers=false,
# so it will never write a counter row — alerting that its "printer pipeline is
# dead" would be pure noise, every time, forever. These get liveness monitoring
# only. A store that HAS printers must never be listed here: silence about a
# real printer is the failure this whole change exists to prevent.
STORE_PC_NO_PRINTER_IDS = [s.strip() for s in os.environ.get(
    "STORE_PC_NO_PRINTER_IDS", "PRIOFF").split(",") if s.strip()]


def _sd_week_start(d):
    """Monday of d's week as 'YYYY-MM-DD'."""
    from datetime import timedelta
    return (d - timedelta(days=d.weekday())).strftime("%Y-%m-%d")


def _sd_summary_from_jobs(c, store_id, start_str, end_str):
    """Per-date summaries for [start_str, end_str] computed from the cloud `jobs`
    table — the source of truth — rather than the `daily_summary` rows the store
    PC writes from its LOCAL SQLite.

    The store-PC-written rows read ~₹0 because they miss every job created
    directly in the cloud (the order API) and split cash/upi with a
    case-sensitive payment_mode match. Aggregating jobs here fixes the owner's
    revenue logs for jobs of any origin. Returns {date_str: summary_row}.

    Range bound uses `< next-day-midnight` (not `<= end 23:59:59`) so both
    space- and 'T'-separated received_at timestamps land in the right day.
    """
    from datetime import timedelta
    import store_digest as sd

    end_excl = (datetime.strptime(end_str, "%Y-%m-%d").date()
                + timedelta(days=1)).strftime("%Y-%m-%d")
    rows = (c.table("jobs")
             .select("received_at,status,payment_mode,amount_collected")
             .eq("store_id", store_id)
             .gte("received_at", f"{start_str} 00:00:00")
             .lt("received_at", f"{end_excl} 00:00:00")
             .execute().data) or []
    return sd.summarize_jobs(rows, store_id)


def _sd_open_finishing(c, store_id):
    """Jobs this store has sent out for finishing and not got back.

    Only `sent` and `at_finisher` — a `returned` job is home and owes nobody an
    explanation.

    Scoped on `store_id`, which supabase_sync stamps with the PC that pushed the
    row: the sending store. That is the right one — the shop still holding the
    customer's promise is the shop that needs the reminder, not the one doing
    the binding (`finishing_store_id`, which has its own console queue).

    Returns [] on any failure rather than raising: a digest that does not send
    because one query broke is worse than a digest missing one section, and the
    failure is logged where the pipeline checks already look.
    """
    try:
        return (c.table("jobs")
                 .select("job_id,finishing_store_id,finishing_status,"
                         "finishing_sent_at,received_at")
                 .eq("store_id", store_id)
                 .in_("finishing_status", ["sent", "at_finisher"])
                 .execute().data) or []
    except Exception as exc:
        logger.warning("open-finishing lookup failed for %s: %s", store_id, exc)
        return []


def _sd_summary_row(c, store_id, date_str):
    got = _sd_summary_from_jobs(c, store_id, date_str, date_str).get(date_str)
    return got or {"store_id": store_id, "date": date_str, "total_jobs": 0,
                   "completed": 0, "pending": 0, "revenue": 0, "cash": 0, "upi": 0}


def _sd_summary_range(c, store_id, start_str, end_str):
    by_date = _sd_summary_from_jobs(c, store_id, start_str, end_str)
    return [by_date[d] for d in sorted(by_date)]


def _counters_age_min(c, store_id, now_ist):
    """Minutes since this store last wrote a printer counter, or None if never.

    A store PC can be perfectly alive and still have a dead printer pipeline —
    that is exactly what happened at Nattika — so the heartbeat alone does not
    prove the store is working.
    """
    from datetime import datetime
    try:
        r = (c.table("printer_counters").select("polled_at")
             .eq("store_id", store_id).order("polled_at", desc=True)
             .limit(1).execute())
    except Exception as exc:
        logger.warning("counters age lookup failed for %s: %s", store_id, exc)
        return None
    rows = r.data or []
    if not rows:
        return None
    try:
        last = datetime.strptime(str(rows[0]["polled_at"])[:19], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError, KeyError):
        return None
    return (now_ist - last).total_seconds() / 60.0


def _fmt_age(minutes):
    if minutes is None:
        return "never"
    if minutes < 90:
        return f"{int(minutes)} min"
    if minutes < 2880:
        return f"{minutes / 60:.1f} h"
    return f"{int(minutes // 1440)} days"


def _deployed_sha() -> str | None:
    """The commit this API is running, i.e. what every box should be on.

    Vercel builds from `main` on every push and sets VERCEL_GIT_COMMIT_SHA, so
    the deployed API *is* main's HEAD — no GitHub token, no extra call. See
    docs/ARCHITECTURE.md for the deploy pipeline.
    """
    return (os.environ.get("VERCEL_GIT_COMMIT_SHA")
            or os.environ.get("GITHUB_SHA")           # the cron workflows, in CI
            or None)


def _live_devices(c, store_id, now_iso):
    """Devices for this store that are actually reporting right now."""
    from datetime import datetime, timedelta, timezone

    rows = (c.table("store_devices").select("device_id,hostname,app_version,app_version_since,last_seen")
             .eq("store_id", store_id).execute()).data or []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=STORE_BUILD_DEVICE_MAX_AGE_H)
    live = []
    for row in rows:
        seen = _parse_ts(row.get("last_seen"))
        if seen is not None and seen >= cutoff:
            live.append(row)
    return live


def _parse_ts(value):
    """Parse a Supabase timestamptz into an aware datetime, or None."""
    from datetime import datetime, timezone

    if not value:
        return None
    text = str(value).strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _check_build_freshness(c, store_id, row, now_iso, sent):
    """Is this store running the code we think it is?

    OSP ran 21 August code for eight days without an alert: AUTO_UPDATE.bat
    reports a failed pull as `store_pc.boot_update`, but it only runs from the
    boot chain, and OSP is started with START_PRINTOSKY.bat, which has no git in
    it. A box without the boot chain reports nothing at all, so nothing alerts.
    This closes that from the cloud side, where the evidence already sits.

    Returns the value to persist in store_pc_status.stale_build_alerted.
    """
    from datetime import datetime, timezone
    import app_version as av

    current = _deployed_sha()
    already = row.get("stale_build_alerted")
    devices = _live_devices(c, store_id, now_iso)
    if not devices and current:
        return already                       # store is dark; the offline alert owns that

    now = datetime.now(timezone.utc)
    stale_bits, keys, recovered = [], [], False

    for dev in devices:
        since = _parse_ts(dev.get("app_version_since"))
        hours = ((now - since).total_seconds() / 3600.0) if since else None
        verdict = av.decide_build_staleness(
            reported=dev.get("app_version"), current=current,
            version_since_hours=hours, stale_after_hours=STORE_BUILD_STALE_HOURS,
            already_alerted=already,
        )
        if verdict["stale"]:
            host = dev.get("hostname") or dev.get("device_id")
            age = f" for {hours / 24:.0f}d" if hours else ""
            stale_bits.append(f"• {host} {verdict['reason']}{age}")
            keys.append(verdict["key"])
        elif verdict["recovered"]:
            recovered = True
        if verdict["key"] == "unknown-current" and verdict["alert"]:
            if _alert_ops("Build staleness cannot be checked", verdict["reason"]):
                sent.append("build_uncheckable")
            return "unknown-current"

    if stale_bits:
        key = ",".join(sorted(keys))
        if key != already:
            if _alert_ops(f"{store_id} is running old code",
                          f"🔴 *{store_id} store PC has not taken updates*\n\n"
                          + "\n".join(stale_bits)
                          + "\n\nA box only updates at boot, via SETUP_AUTOSTART.bat. "
                            "If it is started by hand with START_PRINTOSKY.bat there is "
                            "no update step at all — run PULL_UPDATE.bat, restart, then "
                            "SETUP_AUTOSTART.bat once as Administrator."):
                sent.append("build_stale")
        return key

    if recovered and already:
        if _alert_ops(f"{store_id} is up to date",
                      f"🟢 *{store_id} store PC is on the current build* "
                      f"({av.short_sha(current)})."):
            sent.append("build_ok")
    return None


def _store_pc_check_one(c, sd, store_id, now_ist, now_iso, digest: bool) -> dict:
    """One store's liveness + pipeline-freshness tick.

    `digest=True` adds the opening/closing summary ritual (the main store only).
    Every store, digest or not, gets:
      - offline / back-online alerts (the PC itself), and
      - counters-stale / counters-flowing alerts (the PC is up but its printer
        pipeline is dead — the failure mode that hid for a week at Nattika).

    Alert dedup rides on the existing `state` column, so no schema change:
    'up' | 'up_stale' | 'down'. Digest logic sees a normalised 'up'.
    """
    from datetime import datetime

    def _parse(ts):
        try:
            return datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            return None

    hb = c.table("daily_summary").select("synced_at").eq("store_id", store_id).execute()
    vals = [d.get("synced_at") for d in (hb.data or []) if d.get("synced_at")]
    last_hb_str = max(vals) if vals else None
    last_hb = _parse(last_hb_str)
    age_min = ((now_ist - last_hb).total_seconds() / 60.0) if last_hb else None
    online = age_min is not None and age_min < STORE_PC_OFFLINE_MIN

    st = c.table("store_pc_status").select("*").eq("store_id", store_id).limit(1).execute()
    row = st.data[0] if st.data else {}
    prev_raw = row.get("state", "unknown")
    prev_state = "up" if str(prev_raw).startswith("up") else prev_raw
    was_stale = prev_raw == "up_stale"
    clean = bool(row.get("clean_shutdown"))

    close_d = last_hb.date() if last_hb else now_ist.date()
    decision = sd.decide_transition(
        online=online, prev_state=prev_state,
        today_str=now_ist.strftime("%Y-%m-%d"),
        close_date_str=close_d.strftime("%Y-%m-%d"),
        opening_sent_date=row.get("opening_sent_date"),
        closing_sent_date=row.get("closing_sent_date"),
    )

    sent = []

    if digest:
        if decision["send_opening"]:
            _open_msg = sd.compose_opening_message(now_ist.date())
            if _alert_ops("Store is open — printers online", _open_msg):
                sent.append("opening")
        if decision["send_closing"]:
            close_str = close_d.strftime("%Y-%m-%d")
            daily = _sd_summary_row(c, store_id, close_str)
            weekly = (_sd_summary_range(c, store_id, _sd_week_start(close_d), close_str)
                      if sd.is_last_working_day_of_week(close_d) else None)
            monthly = (_sd_summary_range(c, store_id, close_str[:7] + "-01", close_str)
                       if sd.is_last_working_day_of_month(close_d) else None)
            # finishing_rows was added to compose_closing_message by B-8 and
            # never passed by anyone, so the over-48h line has been dead since
            # it shipped. It is silent on a normal day by design, which is
            # exactly why nobody noticed.
            finishing = _sd_open_finishing(c, store_id)
            msg = sd.compose_closing_message(close_d, daily, weekly, monthly,
                                             clean=clean, finishing_rows=finishing)
            if _alert_ops(f"Store closed {close_str} — daily summary ready", msg):
                sent.append("closing")
    else:
        # Secondary stores get plain liveness alerts instead of the digest.
        if decision["send_closing"]:
            if _alert_ops(f"{store_id} store PC offline",
                          f"🔴 *{store_id} store PC is offline*\n\n"
                          f"Last heartbeat: {last_hb_str or 'never'} "
                          f"({_fmt_age(age_min)} ago).\n"
                          "Nothing from that store is reaching the console."):
                sent.append("offline")
        if decision["send_opening"]:
            if _alert_ops(f"{store_id} store PC back online",
                          f"🟢 *{store_id} store PC is back online*\n\n"
                          f"Heartbeat resumed at {last_hb_str}."):
                sent.append("online")

    # Pipeline freshness — only meaningful while the PC is up, and only for a
    # store that owns printers in the first place.
    counters_age = _counters_age_min(c, store_id, now_ist)
    expects_counters = store_id not in STORE_PC_NO_PRINTER_IDS
    stale = bool(online and expects_counters
                 and (counters_age is None or counters_age > STORE_COUNTER_STALE_MIN))
    if online and stale and not was_stale:
        if _alert_ops(f"{store_id} printer data has stopped",
                      f"🔴 *{store_id}: printer pipeline dead*\n\n"
                      f"The PC is online and syncing, but no printer counters have "
                      f"been written for {_fmt_age(counters_age)}.\n\n"
                      "Usually the printer is off, or its IP changed — check the "
                      "printer panel, then epson_ip/konica_ip in store_config.json."):
            sent.append("counters_stale")
    elif online and was_stale and not stale:
        if _alert_ops(f"{store_id} printer data flowing again",
                      f"🟢 *{store_id}: printer counters are flowing again* "
                      f"(last write {_fmt_age(counters_age)} ago)."):
            sent.append("counters_ok")

    # Is the box running the code we think it is? Independent of liveness: OSP
    # was up, syncing and reporting all week while running eight-day-old code.
    try:
        stale_build = _check_build_freshness(c, store_id, row, now_iso, sent)
    except Exception as exc:
        logger.error("build freshness check failed for %s: %s", store_id, exc)
        stale_build = row.get("stale_build_alerted")

    new_state = decision["new_state"]
    if new_state == "up" and stale:
        new_state = "up_stale"

    update = {
        "store_id": store_id,
        "state": new_state,
        "stale_build_alerted": stale_build,
        "last_heartbeat_at": last_hb_str,
        "opening_sent_date": decision["opening_sent_date"],
        "closing_sent_date": decision["closing_sent_date"],
        "updated_at": now_iso,
    }
    if online:
        update["last_up_at"] = now_iso
        update["clean_shutdown"] = False
    else:
        update["last_down_at"] = now_iso
    c.table("store_pc_status").upsert(update).execute()

    return {
        "store_id": store_id, "online": online,
        "age_min": round(age_min, 1) if age_min is not None else None,
        "counters_age_min": round(counters_age, 1) if counters_age is not None else None,
        "counters_stale": stale, "counters_expected": expects_counters,
        "build_stale": stale_build, "state": new_state, "sent": sent,
    }


def _report_store_pc_sweep_failure(failures: list[str]) -> None:
    """Alert that the store-PC watchdog itself could not run.

    One alert for the whole sweep, not one per store: when the cause is shared
    — the database refusing every read, as from 2026-10-17 — every store fails
    identically and three messages carry nothing the first did not.

    ops_watchdog keeps no state between invocations on Vercel, so this cannot
    dedup to the usual 6-hourly repeat and will fire on every 30-minute run
    while the sweep is broken. That is the lesser fault: what it replaces is
    fourteen days of silence. The channel that does dedup is the cron job
    itself going red in Actions, which the non-200 status now causes.
    """
    detail = (f"the store-PC watchdog could not check {len(failures)} store(s), "
              "so it is blind — it is not reporting their health either way:\n"
              + "\n".join(f"• {f}" for f in failures))
    try:
        from ops_watchdog import report
        report("store_pc_check.sweep", False, detail)
    except Exception as exc:
        logger.error("could not report the store-pc-check sweep failure: %s", exc)


def _report_store_pc_sweep_ok() -> None:
    """Close the sweep check, so a recovery is announced where state survives."""
    try:
        from ops_watchdog import report
        report("store_pc_check.sweep", True,
               "the store-PC watchdog checked every store")
    except Exception as exc:
        logger.error("could not report the store-pc-check sweep recovery: %s", exc)


def _handle_cron_store_pc_check(h) -> None:
    """GET /cron/store-pc-check — per-store liveness + pipeline-freshness watcher.

    Runs over every store in STORE_PC_MONITOR_IDS (not just the one that gets
    the digest). For each: reads the heartbeat (latest daily_summary.synced_at)
    and how long ago the store last wrote a printer counter, then alerts on the
    transitions —
      - down -> up : opening message (digest store) or "PC back online"
      - up -> down : closing message + day log (digest store) or "PC offline"
      - up but counters frozen -> "printer pipeline dead", and its recovery
    Catches every shutdown type (clean, crash, power cut), plus the nastier case
    of a PC that is alive and syncing while its printers are unreachable.

    Auth: optional `Authorization: Bearer ${CRON_SECRET}` when CRON_SECRET is set.
    """
    expected = os.environ.get("CRON_SECRET", "")
    if expected and h.headers.get("Authorization", "") != f"Bearer {expected}":
        _json_response(h, 401, {"error": "Unauthorized"})
        return
    try:
        from datetime import timedelta, timezone
        import store_digest as sd
        from db_cloud import _client
        from whatsapp_notify import _send

        now_ist = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=5, minutes=30)
        now_iso = datetime.now(timezone.utc).isoformat()
        c = _client()

        # One store's lookup failing must not stop the others being checked, so
        # the loop carries on and collects what broke. The status is decided
        # after it, from `failures` — not per store.
        results = []
        failures = []
        for sid in STORE_PC_MONITOR_IDS:
            try:
                results.append(_store_pc_check_one(
                    c, sd, sid, now_ist, now_iso, digest=(sid == STORE_PC_MONITOR_ID)))
            except Exception as exc:
                logger.error("store-pc-check failed for %s: %s", sid, exc)
                results.append({"store_id": sid, "error": str(exc)})
                failures.append(f"{sid}: {exc}")

        # A store PC being *down* is this check working: it alerts and answers
        # 200. A store's check *raising* means the watchdog cannot see that
        # store at all, which until 2026-11-01 was written to the log and then
        # answered 200 — so the sweep reported success while blind. From
        # 2026-10-17 every store raised on every run for fourteen days, the
        # endpoint said 200 each time, and nobody was told. A watchdog that
        # cannot see must say so in its status, not just in a log line.
        if failures:
            _report_store_pc_sweep_failure(failures)
            _json_response(h, 503, {
                "error": f"store-pc-check could not check {len(failures)} "
                         f"of {len(STORE_PC_MONITOR_IDS)} store(s)",
                "failed": failures,
                "stores": results,
            })
            return

        _report_store_pc_sweep_ok()
        _json_response(h, 200, {"stores": results})
    except Exception as exc:
        # The sweep could not start at all (no client, store_digest import, …).
        # It already answered 500; it must also say so out loud.
        logger.error("store-pc-check cron error: %s", exc)
        _report_store_pc_sweep_failure([f"sweep did not run: {exc}"])
        _json_response(h, 500, {"error": str(exc)})


def _handle_cron_pc_shutdown(h) -> None:
    """GET /cron/pc-shutdown — best-effort clean-shutdown ping from the store PC.

    The store PC curls this as it powers down so the next store-pc-check can word
    the closing message as a clean shutdown rather than an unexpected offline.
    Auth: optional Bearer CRON_SECRET.
    """
    expected = os.environ.get("CRON_SECRET", "")
    if expected and h.headers.get("Authorization", "") != f"Bearer {expected}":
        _json_response(h, 401, {"error": "Unauthorized"})
        return
    try:
        from datetime import timezone
        from db_cloud import _client
        store_id = STORE_PC_MONITOR_ID
        _client().table("store_pc_status").upsert({
            "store_id": store_id,
            "clean_shutdown": True,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
        _json_response(h, 200, {"store_id": store_id, "clean_shutdown": True})
    except Exception as exc:
        logger.error("pc-shutdown cron error: %s", exc)
        _json_response(h, 500, {"error": str(exc)})


def _handle_cron_abandoned_carts(h) -> None:
    """GET /cron/abandoned-carts — nudge customers who left a book order unfinished.

    Sweeps book_orders for open carts (collecting / awaiting_payment) that have
    been idle a couple of hours but are still within WhatsApp's 24-hour window,
    and sends each a one-time 'finish your order' reminder.
    Auth: optional `Authorization: Bearer ${CRON_SECRET}` when CRON_SECRET is set.
    """
    expected = os.environ.get("CRON_SECRET", "")
    if expected and h.headers.get("Authorization", "") != f"Bearer {expected}":
        _json_response(h, 401, {"error": "Unauthorized"})
        return
    try:
        from book_bot import books_paused, run_cart_reminders
        # Chasing someone for payment on a book we have stopped selling is the
        # worst message this cron could send. It runs hourly through the day,
        # so without this a cart opened before the pause keeps being nudged.
        if books_paused():
            _json_response(h, 200, {"ok": True, "skipped": "books_sale_paused",
                                    "nudged": 0})
            return
        result = run_cart_reminders()
        _json_response(h, 200, {"ok": True, **result})
    except Exception as exc:
        logger.error("abandoned-carts cron error: %s", exc)
        _json_response(h, 500, {"error": str(exc)})


def _handle_cron_referral_credits(h) -> None:
    """GET /cron/referral-credits — award credit for referred orders paid any way.

    _credit_referrer only ever fires from the Razorpay webhook, so a referred
    classmate who pays cash at the counter earns the referrer nothing. This
    sweep catches those. Idempotent, so a missed run costs only time.
    Auth: optional `Authorization: Bearer ${CRON_SECRET}` when CRON_SECRET is set.
    """
    expected = os.environ.get("CRON_SECRET", "")
    if expected and h.headers.get("Authorization", "") != f"Bearer {expected}":
        _json_response(h, 401, {"error": "Unauthorized"})
        return
    try:
        from api.handlers_referrals import sweep_referral_credits
        _json_response(h, 200, {"ok": True, **sweep_referral_credits()})
    except Exception as exc:
        logger.error("referral-credits cron error: %s", exc)
        _json_response(h, 500, {"error": str(exc)})


def _handle_cron_dropoff_sweep(h) -> None:
    """GET /cron/dropoff-sweep — nudge, then cancel, un-received drop-off bookings.

    A drop-off booking is a service job whose item has not arrived yet
    (`item_received_at IS NULL`, plan §4.8). The customer booked lamination or
    binding online and is meant to bring the paper in. Some never do, and a
    booking that sits open forever is a queue nobody trusts.

    The decisions live in `dropoff.py` and are pure; this does the sending and
    the writing. What it will not do, in order of how badly it would go wrong:

      * cancel a booking the customer was never warned about — the reminder is
        a promise, so a missed run delays the cancellation rather than skipping
        the warning;
      * auto-cancel a booking with money on it — that goes to the owner instead;
      * touch a booking whose item has arrived.

    Auth: `Authorization: Bearer ${CRON_SECRET}` when CRON_SECRET is set.
    """
    expected = os.environ.get("CRON_SECRET", "")
    if expected and h.headers.get("Authorization", "") != f"Bearer {expected}":
        _json_response(h, 401, {"error": "Unauthorized"})
        return

    from datetime import datetime

    import dropoff

    try:
        from db_cloud import _client
        from whatsapp_notify import _send
        c = _client()

        rows = (c.table("jobs")
                 .select("job_id,sender,service_kind,service_type,status,"
                         "received_at,item_received_at,dropoff_reminded_at,"
                         "amount_collected,notes")
                 .not_.is_("service_kind", "null")
                 .is_("item_received_at", "null")
                 .execute().data) or []
    except Exception as exc:
        logger.error("dropoff-sweep read failed: %s", exc)
        _json_response(h, 500, {"error": str(exc)})
        return

    now = datetime.now()
    plan = dropoff.sweep(rows, now)
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    reminded = cancelled = unreachable = 0

    for row in plan[dropoff.REMIND]:
        phone = str(row.get("sender") or "").strip()
        if not phone:
            # No number is not a reason to cancel later without warning: the
            # marker is set so the clock still runs, and the owner is told,
            # because a booking nobody can reach still owes the customer an
            # answer at the counter.
            unreachable += 1
        else:
            try:
                _send(phone, dropoff.reminder_message(row, now))
            except Exception as exc:
                logger.error("dropoff reminder send failed for %s: %s",
                             row.get("job_id"), exc)
                continue        # try again next run rather than marking it sent
        try:
            c.table("jobs").update({"dropoff_reminded_at": now_str}) \
                .eq("job_id", row["job_id"]).execute()
            reminded += 1
        except Exception as exc:
            logger.error("dropoff reminder mark failed for %s: %s",
                         row.get("job_id"), exc)

    for row in plan[dropoff.EXPIRE]:
        reason = dropoff.expiry_reason(row)
        note = " | ".join(x for x in [row.get("notes"), reason] if x)
        try:
            c.table("jobs").update({"status": dropoff.CANCELLED, "notes": note}) \
                .eq("job_id", row["job_id"]).execute()
            cancelled += 1
        except Exception as exc:
            logger.error("dropoff cancel failed for %s: %s", row.get("job_id"), exc)
            continue
        phone = str(row.get("sender") or "").strip()
        if phone:
            try:
                _send(phone, dropoff.expiry_message(row))
            except Exception as exc:
                logger.error("dropoff cancel notice failed for %s: %s",
                             row.get("job_id"), exc)

    # Paid bookings out of time are a person's call, never a script's.
    needs_human = plan[dropoff.NEEDS_HUMAN]
    if needs_human:
        _alert_ops(f"{len(needs_human)} paid drop-off booking(s) need a decision",
                   dropoff.format_needs_human(needs_human))
    if unreachable:
        logger.warning("dropoff-sweep: %d booking(s) have no phone to remind",
                       unreachable)

    _json_response(h, 200, {
        "ok": True, "open": len(rows), "reminded": reminded,
        "cancelled": cancelled, "needs_human": len(needs_human),
        "unreachable": unreachable, "waiting": len(plan[dropoff.WAITING]),
    })


def _handle_cron_payment_review_reminders(h) -> None:
    """GET /cron/payment-review-reminders — re-surface payment screenshots that
    Anu hasn't verified yet, so orders don't strand in payment_review.

    The original verification prompt is fire-and-forget; if Anu misses it (lands
    at night, or stacks behind another prompt) nothing re-pings her. This sweep
    re-sends the actionable prompt, once per cooldown.
    Auth: optional `Authorization: Bearer ${CRON_SECRET}` when CRON_SECRET is set.
    """
    expected = os.environ.get("CRON_SECRET", "")
    if expected and h.headers.get("Authorization", "") != f"Bearer {expected}":
        _json_response(h, 401, {"error": "Unauthorized"})
        return
    try:
        from book_bot import send_verifier_reminders
        result = send_verifier_reminders()
        _json_response(h, 200, {"ok": True, **result})
    except Exception as exc:
        logger.error("payment-review-reminders cron error: %s", exc)
        _json_response(h, 500, {"error": str(exc)})


def _handle_cron_waba_window(h) -> None:
    """GET /cron/waba-window — keep Anu's 24h WhatsApp window from shutting.

    Meta only delivers free-form messages within 24h of the recipient's last
    message. Every payment screenshot and Full/Part prompt the bot sends Anu is
    free-form, so when that window shuts they stop arriving — while the sends
    still report success. This nudges her before it closes, through the
    approved template, which still gets through after it has.
    Auth: optional `Authorization: Bearer ${CRON_SECRET}` when CRON_SECRET is set.
    """
    expected = os.environ.get("CRON_SECRET", "")
    if expected and h.headers.get("Authorization", "") != f"Bearer {expected}":
        _json_response(h, 401, {"error": "Unauthorized"})
        return
    try:
        import waba_window
        _json_response(h, 200, waba_window.check_and_remind())
    except Exception as exc:
        logger.error("waba-window cron error: %s", exc)
        _json_response(h, 500, {"error": str(exc)})


def _handle_cron_book_board(h) -> None:
    """GET /cron/book-board — once a day, tell the owner which book orders are late.

    Silent when nothing is. An alert that cannot be sent is a 500, so the
    workflow goes red: a digest nobody received is the silent failure this is
    here to prevent. Once a day by schedule rather than through
    ops_watchdog.report(), whose state does not survive between lambdas and
    would repeat the alert on every cold start.
    Auth: optional `Authorization: Bearer ${CRON_SECRET}` when CRON_SECRET is set.
    """
    expected = os.environ.get("CRON_SECRET", "")
    if expected and h.headers.get("Authorization", "") != f"Bearer {expected}":
        _json_response(h, 401, {"error": "Unauthorized"})
        return
    try:
        import book_board
        board = book_board.load()
        summary = book_board.digest(board)
        if summary and not _alert_ops(summary, f"📚 *{summary}*\n\n"
                                               "Open printosky.com/admin → Book Orders."):
            logger.error("book-board digest could not be sent")
            _json_response(h, 500, {"error": "digest could not be sent", "late": board["late"]})
            return
        # Counts only: this body is printed in a public workflow log.
        _json_response(h, 200, {"ok": True, "total": board["total"], "late": board["late"],
                                "old": board["old"], "alerted": bool(summary)})
    except Exception as exc:
        logger.error("book-board cron error: %s", exc)
        _json_response(h, 500, {"error": "book board could not be read"})


def _handle_admin_courier_slips(h) -> None:
    """GET /admin/book-orders/courier-slips — branded A4-landscape courier slips
    + Thank-You insert for confirmed, undispatched orders (one per page, ready to
    print and stick on parcels). Auth via X-Admin-Password header or
    ?admin_password= query (so it can be opened directly in a browser tab).
    """
    pw = h.headers.get("X-Admin-Password", "").strip()
    if not pw:
        from urllib.parse import parse_qs, urlparse
        pw = parse_qs(urlparse(h.path).query).get("admin_password", [""])[0]
    if not _auth_admin_pw(pw):
        _json_response(h, 403, {"error": "Unauthorized"})
        return
    try:
        from datetime import datetime, timezone
        from db_cloud import list_fulfillable_book_orders
        from dispatch_render import build_courier_slips
        orders  = list_fulfillable_book_orders(limit=200)
        pending = [o for o in orders if not o.get("dispatched_at")]
        # Courier slips must read in English even when the customer gave their
        # name/address in Malayalam. Batch-transliterate; fail soft to originals.
        try:
            from courier_ai import transliterate_fields, has_malayalam
            flat = [v for o in pending for v in (o.get("name") or "", o.get("address") or "")]
            if any(has_malayalam(v) for v in flat):
                eng = transliterate_fields(flat)
                pending = [dict(o, name=eng[2 * i], address=eng[2 * i + 1])
                           for i, o in enumerate(pending)]
        except Exception as exc:
            logger.error("courier-slips transliterate skipped: %s", exc)
        generated = datetime.now(timezone.utc).strftime("%d %b %Y, %I:%M %p UTC")
        html = build_courier_slips(pending, generated=generated)
        encoded = html.encode("utf-8")
        h.send_response(200)
        h.send_header("Content-Type", "text/html; charset=utf-8")
        h.send_header("Content-Length", str(len(encoded)))
        _send_cors_headers(h)   # opened cross-origin (admin.html on printosky.com) -> need ACAO
        h.end_headers()
        h.wfile.write(encoded)
    except Exception as exc:
        logger.error("courier-slips error: %s", exc)
        _json_response(h, 500, {"error": str(exc)})


def _handle_cron_daily_activity(h) -> None:
    """GET /cron/daily-activity — once-daily 'is the pipeline alive?' check.

    Counts inbound WhatsApp messages (and print jobs) in the last 24h. Zero
    inbound messages on a normal day almost always means the Meta webhook has
    silently stopped delivering — a failure the store-PC heartbeat and SLA
    crons can't see. Alerts the owner on WhatsApp when inbound is zero.

    Intended schedule: once per evening (e.g. 21:00 IST) via GitHub Actions.
    Auth: optional `Authorization: Bearer ${CRON_SECRET}` when CRON_SECRET set.
    """
    expected = os.environ.get("CRON_SECRET", "")
    if expected and h.headers.get("Authorization", "") != f"Bearer {expected}":
        _json_response(h, 401, {"error": "Unauthorized"})
        return
    try:
        from db_cloud import activity_counts
        from whatsapp_notify import _send

        counts = activity_counts(hours=24)
        inbound, jobs = counts["inbound"], counts["jobs"]

        # Only alert on a confident zero (query succeeded and returned 0).
        dead = inbound == 0
        alerted = False
        if dead:
            msg = (
                "🚨 *Printosky activity alert*\n\n"
                "*Zero* inbound WhatsApp messages in the last 24 hours.\n"
                "The Meta webhook may have stopped delivering — customers' "
                "messages might not be reaching the bot.\n\n"
                "Check: printosky.com/admin → Conversations, and the Meta "
                "webhook status in Business Manager."
            )
            alerted = _alert_ops("Zero inbound WhatsApp in 24h — webhook may be down", msg)
            if not alerted:
                logger.warning("daily-activity alert send failed (template + free-form both failed)")

        _json_response(h, 200, {
            "ok": True,
            "inbound_24h": inbound,
            "jobs_24h": jobs,
            "dead": dead,
            "alerted": alerted,
        })
    except Exception as exc:
        logger.error("daily-activity cron error: %s", exc)
        _json_response(h, 500, {"error": str(exc)})
































# ── Project Builder helpers ──────────────────────────────────────────────────





# ── Project-builder handlers (extracted to api/handlers_pb.py) ───────────────
from api.handlers_pb import (  # noqa: E402
    _handle_pb_analyse,
    _handle_pb_availability,
    _handle_pb_create_order,
    _handle_pb_format_job_create,
    _handle_pb_format_job_status,
    _handle_pb_format_preview,
    _handle_pb_format_preview_v2,
    _handle_pb_format_preview_v3,
    _handle_pb_order_get,
    _handle_pb_order_resend,
    _handle_pb_orders_admin,
    _handle_pb_process,
    _handle_pb_template_download,
    _handle_pb_templates_get,
    _handle_pb_upload_sign,
)
from api.handlers_order import (
    _handle_order_scale_rect,
    _handle_order_upload_sign,
    _handle_order_quote,
    _handle_order_create,
    _handle_order_book_service,
    _handle_order_booking_payment,
    _handle_order_receive_item,
    _handle_order_service_quote,
    _handle_order_staff_create,
    _handle_order_staff_photocopy,
    _handle_order_staff_service,
    _handle_order_reorder,
    _handle_order_convert_docx,
)
from api.handlers_resume import (
    _handle_resume_coach,
    _handle_resume_parse,
)

# ── Vercel request handler ────────────────────────────────────────────────────

class handler(BaseHTTPRequestHandler):

    def log_message(self, format, *args):  # suppress default stderr output
        logger.debug("HTTP: " + format % args)

    def do_GET(self):
        # Both products verify the same way, with the same token. Instagram
        # gets its own path because the App Dashboard configures a callback URL
        # per product and "/whatsapp-webhook" in the Instagram box is the kind
        # of thing nobody ever un-confuses.
        if (self.path.startswith("/whatsapp-webhook")
                or self.path.startswith("/instagram-webhook")):
            params       = parse_qs(urlparse(self.path).query)
            verify_token = params.get("hub.verify_token", [""])[0]
            challenge    = params.get("hub.challenge",    [""])[0]

            if verify_token == META_WEBHOOK_VERIFY_TOKEN and challenge:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(challenge.encode())
                logger.info("Meta webhook verification challenge passed")
            else:
                self.send_response(403)
                self.end_headers()
                logger.warning("Meta webhook verify failed — token mismatch")
            return

        # ── v4 job status poll ──────────────────────────────────────────────
        if self.path.startswith("/order/scale-rect"):
            _handle_order_scale_rect(self, self.path)
            return

        if self.path.startswith("/order/service-quote"):
            _handle_order_service_quote(self, self.path)
            return

        if self.path.startswith("/project-builder/format-job-status"):
            qs = parse_qs(urlparse(self.path).query)
            _handle_pb_format_job_status(self, qs)
            return

        # ── Transcripts DOCX export ─────────────────────────────────────────
        if self.path.startswith("/api/transcripts/export-docx"):
            _handle_transcripts_export_docx(self, self.path)
            return

        # ── Public order tracker (no auth) ───────────────────────────────────
        if self.path.startswith("/api/track/"):
            m = re.match(r"^/api/track/([^/?]+)$", self.path.split("?")[0])
            if m:
                _handle_track(self, m.group(1))
            else:
                _json_response(self, 400, {"error": "missing pickup code"})
            return

        # ── Academic project orders ──────────────────────────────────────────
        if self.path.startswith("/academic/orders"):
            m = re.match(r"^/academic/orders/([^/?]+)$", self.path.split("?")[0])
            if m:
                _handle_acad_order_get(self, m.group(1))
            else:
                _handle_acad_orders_get(self)
            return

        # ── Referral store-credit balance lookup (staff) ─────────────────────
        if self.path.startswith("/referrals/balance"):
            _handle_referrals_balance(self)
            return

        # ── Referral leaderboard (staff) ─────────────────────────────────────
        if self.path.startswith("/referrals/leaderboard"):
            _handle_referrals_leaderboard(self)
            return

        # ── Referral drill-in credits (staff) ────────────────────────────────
        if self.path.startswith("/referrals/credits"):
            _handle_referrals_credits(self)
            return

        # ── Admin inbox (conversations) ───────────────────────────────────────
        if self.path.startswith("/admin/conversations"):
            _handle_admin_conversations(self)
            return
        if self.path.startswith("/admin/thread"):
            _handle_admin_thread(self)
            return
        if self.path.startswith("/admin/contacts/notes"):
            _handle_admin_contact_notes(self)
            return
        if self.path.startswith("/admin/contacts/search"):
            _handle_admin_contacts_search(self)
            return
        if self.path.startswith("/admin/health/models"):
            _handle_admin_health_models(self)
            return

        # ── book orders ────────────────────────────────────────────────
        # Exact path (+ optional query) only, so a GET to a sub-route like
        # /admin/book-orders/<code>/confirm is not swallowed by the list handler.
        if self.path == "/admin/book-orders" or self.path.startswith("/admin/book-orders?"):
            _handle_admin_book_orders_list(self)
            return

        # Everything waiting on staff, across every stream (admin-only).
        if self.path == "/admin/book-orders/board" or self.path.startswith("/admin/book-orders/board?"):
            _handle_admin_book_board(self)
            return

        # Returns / replacements list (admin-only).
        if self.path == "/admin/returns" or self.path.startswith("/admin/returns?"):
            _handle_admin_returns_list(self)
            return

        # Payments awaiting Full/Part/Not-received verification (admin-only).
        if self.path == "/admin/book-orders/payments-to-verify" or self.path.startswith("/admin/book-orders/payments-to-verify?"):
            _handle_admin_payments_to_verify(self)
            return

        # Divya teacher settlement statement (admin-only).
        if self.path == "/admin/ads/report" or self.path.startswith("/admin/ads/report?"):
            _handle_admin_ads_report(self)
            return

        if self.path == "/admin/book-orders/divya-ledger" or self.path.startswith("/admin/book-orders/divya-ledger?"):
            _handle_admin_divya_ledger(self)
            return

        # Printable dispatch sheet: pick list + packing slips for confirmed orders.
        if self.path == "/admin/book-orders/dispatch-sheet" or self.path.startswith("/admin/book-orders/dispatch-sheet?"):
            _handle_admin_dispatch_sheet(self)
            return

        # Branded courier slips (A4 landscape + Thank-You insert) for parcels.
        if self.path == "/admin/book-orders/courier-slips" or self.path.startswith("/admin/book-orders/courier-slips?"):
            _handle_admin_courier_slips(self)
            return

        # ── SLA watchdog (GitHub Actions cron, every 30 min) ──────────────────
        # ── Notes marketplace: moderation queue ───────────────────────────────
        if self.path == "/admin/notes-queue" or self.path.startswith("/admin/notes-queue?"):
            _handle_admin_notes_queue(self)
            return

        if self.path.startswith("/admin/storage/sign"):
            _handle_admin_sign_storage(self)
            return

        if self.path == "/cron/sla-check" or self.path.startswith("/cron/sla-check?"):
            _handle_cron_sla_check(self)
            return

        # ── Abandoned book-cart reminders (GitHub Actions cron) ───────────────
        if self.path == "/cron/abandoned-carts" or self.path.startswith("/cron/abandoned-carts?"):
            _handle_cron_abandoned_carts(self)
            return

        # ── Drop-off bookings: remind, then cancel (GitHub Actions cron) ──────
        if self.path == "/cron/referral-credits" or self.path.startswith("/cron/referral-credits?"):
            _handle_cron_referral_credits(self)
            return

        if self.path == "/cron/dropoff-sweep" or self.path.startswith("/cron/dropoff-sweep?"):
            _handle_cron_dropoff_sweep(self)
            return

        # ── Payment-review reminders to Anu (GitHub Actions cron) ─────────────
        if self.path == "/cron/waba-window" or self.path.startswith("/cron/waba-window?"):
            _handle_cron_waba_window(self)
            return
        if self.path == "/cron/book-board" or self.path.startswith("/cron/book-board?"):
            _handle_cron_book_board(self)
            return
        if self.path == "/cron/payment-review-reminders" or self.path.startswith("/cron/payment-review-reminders?"):
            _handle_cron_payment_review_reminders(self)
            return

        # ── Store-PC liveness watcher (GitHub Actions cron) ───────────────────
        if self.path == "/cron/store-pc-check" or self.path.startswith("/cron/store-pc-check?"):
            _handle_cron_store_pc_check(self)
            return

        # ── Store-PC clean-shutdown ping (curled by the store PC on shutdown) ──
        if self.path == "/cron/pc-shutdown" or self.path.startswith("/cron/pc-shutdown?"):
            _handle_cron_pc_shutdown(self)
            return

        # ── Daily activity liveness (GitHub Actions cron, once/day) ───────────
        if self.path == "/cron/daily-activity" or self.path.startswith("/cron/daily-activity?"):
            _handle_cron_daily_activity(self)
            return

        if self.path == "/cron/chat-audit" or self.path.startswith("/cron/chat-audit?"):
            _handle_cron_chat_audit(self)
            return

        # ── Operator queue (P0 Day 2.5) ──────────────────────────────────────
        # Order matters: more-specific paths first.
        if self.path.startswith("/admin/operator-queue/depth"):
            _handle_admin_operator_queue_depth(self)
            return
        _opq_match = re.match(
            r"^/admin/operator-queue/([0-9a-f-]{36})(\?.*)?$",
            self.path,
        )
        if _opq_match:
            _handle_admin_operator_queue_get(self, _opq_match.group(1))
            return
        if self.path.startswith("/admin/operator-queue"):
            _handle_admin_operator_queue_list(self)
            return

        if self.path.startswith("/api/health") or self.path.startswith("/health"):
            _handle_health(self)
            return

        # ── Project Builder ──────────────────────────────────────────────────
        if self.path == "/project-builder/availability":
            _handle_pb_availability(self)
            return
        if self.path == "/project-builder/templates":
            _handle_pb_templates_get(self)
            return

        _pb = re.match(r"^/project-builder/templates/([^/?]+)$", self.path.split("?")[0])
        if _pb:
            _handle_pb_template_download(self, _pb.group(1))
            return

        # ── Project Builder — order retrieval ────────────────────────────────
        if self.path == "/project-builder/orders":
            _handle_pb_orders_admin(self)
            return

        _pb_order = re.match(r"^/project-builder/orders/([^/?]+)$", self.path.split("?")[0])
        if _pb_order:
            _handle_pb_order_get(self, _pb_order.group(1))
            return

        # Health check
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Printosky webhook OK (cloud)")

    def do_OPTIONS(self):
        # CORS preflight — allow any origin, advertise supported methods/headers.
        self.send_response(204)
        _send_cors_headers(self)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body   = self.rfile.read(length)

        # ── Meta WhatsApp Cloud API + Instagram Direct ───────────────────────
        # One handler: the payload's `object` says which product sent it, so
        # either URL accepts either product and a mis-pasted callback URL still
        # works rather than silently dropping a customer.
        if self.path in ("/whatsapp-webhook", "/instagram-webhook"):
            # Must return 200 immediately or Meta retries
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")

            sig = self.headers.get("X-Hub-Signature-256", "")
            if not _verify_meta_sig(body, sig):
                logger.warning("Meta signature verification failed — dropping")
                return
            try:
                _process_meta_webhook(json.loads(body))
            except Exception as e:
                logger.error(f"Meta webhook processing error: {e}")
            return

        # ── Razorpay payment ─────────────────────────────────────────────────
        if self.path == "/webhook/razorpay":
            from razorpay_integration import verify_webhook
            sig = self.headers.get("X-Razorpay-Signature", "")
            if not verify_webhook(body, sig):
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"Invalid signature")
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")
            try:
                _process_razorpay_payment(json.loads(body))
            except Exception as e:
                logger.error(f"Razorpay webhook processing error: {e}")
            return

        # ── Staff PIN self-service ───────────────────────────────────────────
        # ── Academic project orders ──────────────────────────────────────────
        if self.path == "/academic/orders":
            _handle_acad_orders_post(self, body)
            return

        _am = re.match(r"^/academic/orders/([^/]+)/generate/(phase[12])$", self.path)
        if _am:
            _handle_acad_generate(self, body, _am.group(1), _am.group(2))
            return

        _am = re.match(r"^/academic/orders/([^/]+)/approve/chapters$", self.path)
        if _am:
            _handle_acad_approve_chapters(self, body, _am.group(1))
            return

        _am = re.match(r"^/academic/orders/([^/]+)/finalize$", self.path)
        if _am:
            _handle_acad_finalize(self, body, _am.group(1))
            return

        _am = re.match(r"^/academic/orders/([^/]+)/approve/final$", self.path)
        if _am:
            _handle_acad_approve_final(self, body, _am.group(1))
            return

        _am = re.match(r"^/academic/orders/([^/]+)/revise$", self.path)
        if _am:
            _handle_acad_revise(self, body, _am.group(1))
            return

        _am = re.match(r"^/academic/orders/([^/]+)/deliver$", self.path)
        if _am:
            _handle_acad_deliver(self, body, _am.group(1))
            return

        if self.path == "/academic/razorpay-webhook":
            _handle_acad_razorpay_webhook(self, body)
            return

        # ── Staff PIN self-service ───────────────────────────────────────────
        if self.path == "/api/internal/notify-owner":
            _handle_internal_notify_owner(self, body)
            return

        if self.path == "/staff/set-pin":
            _handle_staff_set_pin(self, body)
            return

        if self.path in ("/.netlify/functions/auth", "/auth", "/auth/login"):
            _handle_auth_legacy(self, body)
            return

        if self.path == "/staff/login":
            _handle_staff_login(self, body)
            return

        if self.path == "/admin/reset-pin":
            _handle_admin_reset_pin(self, body)
            return

        if self.path == "/admin/mark-paid":
            _handle_admin_mark_paid(self, body)
            return

        if self.path == "/staff/resume":
            _handle_staff_resume(self, body)
            return

        if self.path == "/admin/send":
            _handle_admin_send(self, body)
            return

        if self.path == "/admin/upload-token":
            _handle_admin_upload_token(self, body)
            return
        if self.path == "/admin/send-file":
            _handle_admin_send_file(self, body)
            return

        if self.path == "/admin/format-fixer":
            _handle_admin_format_fixer(self, body)
            return

        # ── Chat triage: pin + follow-up notes ───────────────────────────────
        if self.path == "/admin/contacts/pin":
            _handle_admin_contact_pin(self, body)
            return
        if self.path == "/admin/contacts/note":
            _handle_admin_contact_note(self, body)
            return
        if self.path == "/admin/contacts/note/delete":
            _handle_admin_contact_note_delete(self, body)
            return

        # ── Operator queue claim / deliver (P0 Day 2.5) ──────────────────────
        _opq_claim = re.match(
            r"^/admin/operator-queue/([0-9a-f-]{36})/claim$", self.path,
        )
        if _opq_claim:
            _handle_admin_operator_queue_claim(self, body, _opq_claim.group(1))
            return
        _opq_deliver = re.match(
            r"^/admin/operator-queue/([0-9a-f-]{36})/deliver$", self.path,
        )
        if _opq_deliver:
            _handle_admin_operator_queue_deliver(self, body, _opq_deliver.group(1))
            return

        # ── book order: staff start the bilingual order flow ───────────
        if self.path == "/admin/book-orders/start":
            _handle_admin_start_book_order(self, body)
            return

        # ── book carts: staff fire the abandoned-cart reminder sweep ───
        if self.path == "/admin/run-cart-nudge":
            _handle_admin_run_cart_nudge(self, body)
            return

        # ── book order: owner confirms payment ─────────────────────────
        if self.path == "/admin/book-orders/from-chat":
            from api.handlers_admin import _handle_admin_book_order_from_chat
            _handle_admin_book_order_from_chat(self, body)
            return
        if self.path == "/admin/book-orders/create":
            _handle_admin_book_order_create(self, body)
            return
        _book_confirm = re.match(
            r"^/admin/book-orders/([A-Za-z0-9\-]+)/confirm$", self.path,
        )
        if _book_confirm:
            _handle_admin_book_order_confirm(self, _book_confirm.group(1))
            return
        _book_balance = re.match(
            r"^/admin/book-orders/([A-Za-z0-9\-]+)/balance-received$", self.path,
        )
        if _book_balance:
            _handle_admin_balance_received(self, _book_balance.group(1))
            return
        _book_dispatch = re.match(
            r"^/admin/book-orders/([A-Za-z0-9\-]+)/dispatch$", self.path,
        )
        if _book_dispatch:
            _handle_admin_book_order_dispatch(self, body, _book_dispatch.group(1))
            return
        _book_deliver = re.match(
            r"^/admin/book-orders/([A-Za-z0-9\-]+)/deliver$", self.path,
        )
        if _book_deliver:
            _handle_admin_book_order_deliver(self, _book_deliver.group(1))
            return
        _book_cancel = re.match(
            r"^/admin/book-orders/([A-Za-z0-9\-]+)/cancel$", self.path,
        )
        if _book_cancel:
            _handle_admin_book_order_cancel(self, _book_cancel.group(1))
            return
        _book_pack = re.match(
            r"^/admin/book-orders/([A-Za-z0-9\-]+)/pack$", self.path,
        )
        if _book_pack:
            _handle_admin_book_order_pack(self, _book_pack.group(1))
            return
        if self.path == "/admin/book-orders/import-manifest/apply":
            _handle_admin_import_manifest_apply(self, body)
            return
        if self.path == "/admin/book-orders/import-manifest":
            _handle_admin_import_manifest(self, body)
            return
        _capture = re.match(r"^/admin/book-orders/captures/(\d+)/(match|dismiss)$", self.path)
        if _capture:
            _handle_admin_capture(self, body, int(_capture.group(1)), _capture.group(2))
            return
        _verify_payment = re.match(
            r"^/admin/book-orders/payments/(\d+)/verify$", self.path,
        )
        if _verify_payment:
            _handle_admin_verify_payment(self, body, _verify_payment.group(1))
            return
        _book_settle = re.match(
            r"^/admin/book-orders/([A-Za-z0-9\-]+)/settle-divya$", self.path,
        )
        if _book_settle:
            _handle_admin_book_order_settle_divya(self, body, _book_settle.group(1))
            return
        _book_edit = re.match(
            r"^/admin/book-orders/([A-Za-z0-9\-]+)/edit$", self.path,
        )
        if _book_edit:
            _handle_admin_book_order_edit(self, body, _book_edit.group(1))
            return

        # ── book returns / replacements (admin-only) ─────────────────────────
        if self.path == "/admin/returns/create":
            _handle_admin_return_create(self, body)
            return
        _return_received = re.match(
            r"^/admin/returns/([A-Za-z0-9\-]+)/received$", self.path,
        )
        if _return_received:
            _handle_admin_return_received(self, body, _return_received.group(1))
            return
        _return_settle = re.match(
            r"^/admin/returns/([A-Za-z0-9\-]+)/settle$", self.path,
        )
        if _return_settle:
            _handle_admin_return_settle(self, body, _return_settle.group(1))
            return
        _return_close = re.match(
            r"^/admin/returns/([A-Za-z0-9\-]+)/close$", self.path,
        )
        if _return_close:
            _handle_admin_return_close(self, _return_close.group(1))
            return

        # ── Referral store-credit redemption (staff) ─────────────────────────
        # ── Notes marketplace: approve / reject ────────────────────────────────
        _note_moderate = re.match(
            r"^/admin/notes/([A-Za-z0-9\-]+)/(approve|reject)$", self.path,
        )
        if _note_moderate:
            _handle_admin_notes_moderate(self, body, _note_moderate.group(1), _note_moderate.group(2))
            return

        # ── Notes: WhatsApp OTP auth ────────────────────────────────────────────
        if self.path == "/auth/wa-otp/request":
            _handle_wa_otp_request(self, body)
            return
        if self.path == "/auth/wa-otp/verify":
            _handle_wa_otp_verify(self, body)
            return

        # ── Account: personal space summary + phone linking ─────────────────────
        if self.path == "/account/summary":
            _handle_account_summary(self, body)
            return
        if self.path == "/account/referral":
            _handle_account_referral(self, body)
            return
        if self.path == "/account/link-phone/verify":
            _handle_account_link_phone(self, body)
            return

        # ── Notes: reserve upload slot + finalize ───────────────────────────
        if self.path == "/notes/reserve":
            _handle_notes_reserve(self, body)
            return
        if self.path == "/notes/submit":
            _handle_notes_submit(self, body)
            return

        if self.path == "/referrals/redeem":
            _handle_referrals_redeem(self, body)
            return

        # ── Project Builder ──────────────────────────────────────────────────
        if self.path == "/project-builder/analyse":
            _handle_pb_analyse(self, body)
            return

        if self.path == "/project-builder/format-preview":
            _handle_pb_format_preview(self, body)
            return

        if self.path == "/project-builder/format-preview-v2":
            _handle_pb_format_preview_v2(self, body)
            return

        if self.path == "/project-builder/format-preview-v3":
            _handle_pb_format_preview_v3(self, body)
            return

        if self.path == "/project-builder/format-job-create":
            _handle_pb_format_job_create(self, body)
            return

        if self.path == "/project-builder/upload-sign":
            _handle_pb_upload_sign(self, body)
            return

        if self.path == "/project-builder/create-order":
            _handle_pb_create_order(self, body)
            return

        if self.path == "/project-builder/process":
            _handle_pb_process(self, body)
            return

        if self.path == "/resume/coach":
            _handle_resume_coach(self, body)
            return

        if self.path == "/resume/parse":
            _handle_resume_parse(self, body)
            return

        _pb_resend = re.match(r"^/project-builder/orders/([^/?]+)/resend$", self.path.split("?")[0])
        if _pb_resend:
            _handle_pb_order_resend(self, _pb_resend.group(1))
            return

        if self.path == "/order/upload-sign":
            _handle_order_upload_sign(self, body)
            return
        if self.path == "/order/quote":
            _handle_order_quote(self, body)
            return
        if self.path == "/order/create":
            _handle_order_create(self, body)
            return
        if self.path == "/order/staff-create":
            _handle_order_staff_create(self, body)
            return
        if self.path == "/order/book":
            from api.handlers_webbook import _handle_web_book_order
            _handle_web_book_order(self, body)
            return
        if self.path == "/order/book/payment":
            from api.handlers_webbook import _handle_web_book_payment
            _handle_web_book_payment(self, body)
            return
        if self.path == "/order/book/proof":
            from api.handlers_webbook import _handle_web_book_proof
            _handle_web_book_proof(self, body)
            return
        if self.path == "/order/book-service":
            _handle_order_book_service(self, body)
            return
        if self.path == "/order/booking-payment":
            _handle_order_booking_payment(self, body)
            return
        if self.path == "/order/receive-item":
            _handle_order_receive_item(self, body)
            return
        if self.path == "/order/staff-service":
            _handle_order_staff_service(self, body)
            return
        if self.path == "/order/staff-photocopy":
            _handle_order_staff_photocopy(self, body)
            return
        if self.path == "/order/reorder":
            _handle_order_reorder(self, body)
            return
        if self.path == "/order/convert-docx":
            _handle_order_convert_docx(self, body)
            return

        self.send_response(404)
        self.end_headers()

    def do_PATCH(self):
        length = int(self.headers.get("Content-Length", 0))
        body   = self.rfile.read(length)
        if self.path == "/admin/contacts/seen":
            _handle_admin_contacts_seen(self, body)
            return
        _json_response(self, 404, {"error": "Not found"})
