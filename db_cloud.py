"""
PRINTOSKY CLOUD DB ADAPTER
===========================
Supabase backend for whatsapp_bot.py and webhook_receiver.py.
Activated when SUPABASE_URL env var is set (Vercel deployment).
The store PC continues to use the SQLite path (no SUPABASE_URL).

All functions mirror the SQLite function signatures exactly so
whatsapp_bot.py can swap backends transparently.
"""

import os
import re
import logging
from datetime import datetime, timezone, timedelta

# Note: pickup_code and routing.engine are imported lazily inside
# update_job_paid (see below). Keeping them out of module-top means a
# missing module in deployment cannot kill every db_cloud importer.

logger = logging.getLogger("db_cloud")

# ── Supabase client (lazy singleton) ─────────────────────────────────────────

_sb = None


def _client():
    global _sb
    if _sb is None:
        from supabase import create_client
        url = os.environ["SUPABASE_URL"]
        key = os.environ.get("SUPABASE_SERVICE_KEY") or os.environ["SUPABASE_KEY"]
        _sb = create_client(url, key)
    return _sb


# ── bot_sessions ──────────────────────────────────────────────────────────────

def get_session(db_path: str, phone: str) -> dict:
    """Fetch bot session from Supabase (db_path is ignored in cloud mode)."""
    try:
        result = _client().table("bot_sessions").select("*").eq("phone", phone).execute()
        return result.data[0] if result.data else {}
    except Exception as e:
        logger.error(f"get_session error for {phone}: {e}")
        return {}


def save_session(db_path: str, phone: str, **kwargs) -> None:
    """Upsert bot session into Supabase, updating only the provided fields."""
    kwargs["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        # UPDATE existing row; if no rows matched, INSERT a new one.
        result = _client().table("bot_sessions").update(kwargs).eq("phone", phone).execute()
        if not result.data:
            kwargs["phone"] = phone
            _client().table("bot_sessions").insert(kwargs).execute()
    except Exception as e:
        logger.error(f"save_session error for {phone}: {e}")


def clear_session(db_path: str, phone: str) -> None:
    """Delete bot session from Supabase."""
    try:
        _client().table("bot_sessions").delete().eq("phone", phone).execute()
    except Exception as e:
        logger.error(f"clear_session error for {phone}: {e}")


# ── customer_profiles ─────────────────────────────────────────────────────────

def save_customer_profile(phone: str, settings: dict, db_path: str) -> None:
    """Upsert customer's last-used print settings."""
    row = {
        "phone":          phone,
        "last_size":      settings["size"],
        "last_colour":    settings["colour"],
        "last_layout":    settings["layout"],
        "last_copies":    settings["copies"],
        "last_finishing": settings["finishing"],
        "last_delivery":  int(settings["delivery"]),
        "updated_at":     datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        _client().table("customer_profiles").upsert(row, on_conflict="phone").execute()
    except Exception as e:
        logger.error(f"save_customer_profile error for {phone}: {e}")


# ── jobs ──────────────────────────────────────────────────────────────────────

def get_job(job_id: str) -> dict:
    """Fetch a single job row."""
    try:
        result = _client().table("jobs").select("*").eq("job_id", job_id).execute()
        return result.data[0] if result.data else {}
    except Exception as e:
        logger.error(f"get_job error for {job_id}: {e}")
        return {}


def get_job_filepath(job_id: str) -> str | None:
    """Return file_url (cloud) or filepath (store PC) for a job."""
    job = get_job(job_id)
    return job.get("file_url") or job.get("filepath")


def get_job_sender(job_id: str) -> str | None:
    """Return the customer phone for a job."""
    return get_job(job_id).get("sender")


def list_jobs_by_sender(phone: str, limit: int = 20) -> list:
    """A customer's own print orders, newest first — for account order history.

    Keyed on jobs.sender (the customer phone), capped to the most recent `limit`.
    """
    try:
        result = (
            _client().table("jobs")
            .select("job_id,received_at,filename,status,page_count,copies,"
                    "colour,finishing,amount_quoted,amount_collected,"
                    "pickup_code,delivery")
            .eq("sender", phone)
            .order("received_at", desc=True)
            .limit(limit)
            .execute()
        )
        return result.data or []
    except Exception as exc:
        logger.error("list_jobs_by_sender error %s: %s", phone, exc)
        return []


def update_job_settings(job_id: str, amount_quoted: float, copies: int,
                        finishing: str, size: str, colour: str, layout: str) -> None:
    """Persist quoted price and print settings onto a job row."""
    try:
        _client().table("jobs").update({
            "amount_quoted": amount_quoted,
            "copies":        copies,
            "finishing":     finishing,
            "size":          size,
            "colour":        colour,
            "layout":        layout,
        }).eq("job_id", job_id).execute()
    except Exception as e:
        logger.error(f"update_job_settings error for {job_id}: {e}")


def update_job_delivery(job_id: str, delivery: int) -> None:
    """Set delivery flag on a single job."""
    try:
        _client().table("jobs").update({"delivery": delivery}).eq("job_id", job_id).execute()
    except Exception as e:
        logger.error(f"update_job_delivery error for {job_id}: {e}")


def update_job_paid(job_id: str, amount: float, method: str, pay_id: str) -> None:
    """Mark a job as Paid and record payment details.

    Idempotently claims a pickup_code for this job if one is not already
    set. Razorpay can fire the same webhook more than once; calling this
    twice for the same job_id will not generate a second pickup code.
    """
    client = _client()

    update_payload: dict[str, object] = {
        "status":              "Paid",
        "amount_collected":    amount,
        "payment_mode":        method,
        "razorpay_payment_id": pay_id,
    }

    try:
        existing = (
            client.table("jobs")
            .select("pickup_code")
            .eq("job_id", job_id)
            .limit(1)
            .execute()
        )
        rows = getattr(existing, "data", None) or []
        existing_code = rows[0].get("pickup_code") if rows else None
        if not existing_code:
            try:
                # Lazy import: a missing pickup_code module must not kill
                # every db_cloud importer.
                from pickup_code import claim_unique_pickup_code
                update_payload["pickup_code"] = claim_unique_pickup_code(client)
            except Exception as e:
                logger.error(
                    f"update_job_paid: could not claim pickup_code for {job_id}: {e}; "
                    "payment status will still be recorded but the customer cannot be "
                    "given a pickup code automatically"
                )
    except Exception as e:
        logger.error(f"update_job_paid: pickup_code lookup failed for {job_id}: {e}")

    # Routing decision (block 3). Gated by MULTISTORE_ROUTING_ENABLED so a
    # bad deploy can be reverted without code rollback — flip the env var
    # to false and the path becomes a no-op.
    if os.environ.get("MULTISTORE_ROUTING_ENABLED", "").lower() in ("1", "true", "yes"):
        try:
            # Lazy import: a missing routing/ package must not kill every
            # db_cloud importer.
            from routing.engine import (
                JobSpec,
                decide as _routing_decide,
                load_eligible_partners as _routing_load_partners,
                record_decision as _routing_record,
            )
            candidates = _routing_load_partners(client)
            spec = JobSpec(job_id=job_id)
            decision = _routing_decide(spec, candidates)
            _routing_record(client, decision)
            if decision.chosen_store_id:
                update_payload["assigned_store_id"] = decision.chosen_store_id
                # Block 5: dispatch the job to the chosen store's owner.
                # Best-effort — a dispatch failure does not block payment
                # status from being recorded. The store dispatcher uses
                # WhatsApp; no software install required at the store.
                try:
                    from store_dispatch import dispatch_job
                    chosen = next(
                        (c for c in candidates
                         if c.store_id == decision.chosen_store_id),
                        None,
                    )
                    if chosen is not None:
                        job_after = (
                            client.table("jobs")
                            .select("job_id,pickup_code,customer_name,"
                                    "page_count,copies,colour,size,"
                                    "finishing,file_url")
                            .eq("job_id", job_id)
                            .limit(1)
                            .execute()
                        )
                        rows_after = getattr(job_after, "data", None) or []
                        job_row = rows_after[0] if rows_after else {"job_id": job_id}
                        if "pickup_code" in update_payload:
                            job_row["pickup_code"] = update_payload["pickup_code"]
                        partner_rows = (
                            client.table("partners")
                            .select("store_id,dispatch_whatsapp")
                            .eq("store_id", chosen.store_id)
                            .limit(1)
                            .execute()
                        )
                        prows = getattr(partner_rows, "data", None) or []
                        partner_row = prows[0] if prows else {
                            "store_id": chosen.store_id,
                            "dispatch_whatsapp": "",
                        }
                        file_url = job_row.get("file_url") or ""
                        dispatch_job(job_row, partner_row, file_url)
                except Exception as e:
                    logger.error(
                        f"update_job_paid: dispatch failed for {job_id}: {e}"
                    )
        except Exception as e:
            logger.error(f"update_job_paid: routing failed for {job_id}: {e}")

    try:
        client.table("jobs").update(update_payload).eq("job_id", job_id).execute()
    except Exception as e:
        logger.error(f"update_job_paid error for {job_id}: {e}")


# Statuses at or past "paid" — a manual mark-paid must not clobber these (esp.
# a real gateway payment already recorded on the row).
_PAID_OR_LATER = ("Paid", "Printed", "Ready", "Completed", "Delivered")


def mark_job_paid_manual(job_id: str, amount: float, method: str) -> dict:
    """Record an in-store manual payment (cash / UPI QR not tracked by a gateway
    webhook) and flip the job to Paid so the store puller pulls + prints it.

    Unlike update_job_paid this deliberately does NOT run the routing engine
    (the fulfilling store was already chosen by the pickup picker) and does NOT
    touch razorpay_payment_id (this isn't a Razorpay payment). Claims a
    pickup_code if the row lacks one. Idempotent: if the job is already Paid or
    beyond, it is left untouched (so a manual tap can't overwrite a real gateway
    payment) and the current state is returned.

    Returns {"ok", "status", "pickup_code", "payment_mode", "already"?}.
    Raises ValueError if the job_id does not exist.
    """
    method = (method or "").strip().lower()
    if method not in ("cash", "upi"):
        raise ValueError("method must be 'cash' or 'upi'")

    client = _client()
    existing = (
        client.table("jobs")
        .select("status,pickup_code,sender")
        .eq("job_id", job_id)
        .limit(1)
        .execute()
    )
    rows = getattr(existing, "data", None) or []
    if not rows:
        raise ValueError(f"job {job_id} not found")

    cur_status = rows[0].get("status") or ""
    pickup_code = rows[0].get("pickup_code")
    sender = rows[0].get("sender") or ""
    if cur_status in _PAID_OR_LATER:
        return {"ok": True, "already": cur_status, "status": cur_status,
                "pickup_code": pickup_code, "payment_mode": method}

    payload: dict[str, object] = {
        "status":           "Paid",
        "amount_collected": amount,
        "payment_mode":     method,
    }
    if not pickup_code:
        try:
            from pickup_code import claim_unique_pickup_code
            pickup_code = claim_unique_pickup_code(client)
            payload["pickup_code"] = pickup_code
        except Exception as e:
            logger.error(
                f"mark_job_paid_manual: could not claim pickup_code for {job_id}: {e}; "
                "payment recorded but no pickup code assigned"
            )

    client.table("jobs").update(payload).eq("job_id", job_id).execute()

    # Cash and counter UPI convert an ad click exactly as a gateway payment
    # does, and this is the only path they take. Reporting only the Razorpay
    # ones would teach Meta that half our customers are worth nothing. The
    # early return above means an already-Paid job never reaches here twice.
    try:
        from meta_capi import report_purchase
        report_purchase(sender, job_id, amount)
    except Exception as e:
        logger.error(
            f"mark_job_paid_manual: ad conversion not reported for {job_id}: {e}"
        )

    return {"ok": True, "status": "Paid", "pickup_code": pickup_code,
            "payment_mode": method}


def update_jobs_payment_link(job_ids: list, link_id: str, link_sent_at: str) -> None:
    """Set the Razorpay link ID on multiple jobs (single batched query)."""
    if not job_ids:
        return
    try:
        _client().table("jobs").update({
            "razorpay_link_id": link_id,
            "link_sent_at":     link_sent_at,
        }).in_("job_id", list(job_ids)).execute()
    except Exception as e:
        logger.error(f"update_jobs_payment_link error: {e}")


def insert_job_from_webhook(job_id: str, sender: str, filename: str,
                            file_url: str) -> None:
    """Insert a new Pending job row when a file arrives via WhatsApp webhook."""
    try:
        _client().table("jobs").upsert({
            "job_id":      job_id,
            "sender":      sender,
            "filename":    filename,
            "file_url":    file_url,
            "status":      "Pending",
            "received_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }, on_conflict="job_id").execute()
    except Exception as e:
        logger.error(f"insert_job_from_webhook error for {job_id}: {e}")


# ── job_batches ───────────────────────────────────────────────────────────────

def get_batch(batch_id: str) -> dict:
    """Fetch a job batch row."""
    try:
        result = _client().table("job_batches").select("*").eq("batch_id", batch_id).execute()
        return result.data[0] if result.data else {}
    except Exception as e:
        logger.error(f"get_batch error for {batch_id}: {e}")
        return {}


def update_batch_payment(batch_id: str, total_amount: float,
                         link_id: str, link_sent_at: str) -> None:
    """Record payment link details on a batch."""
    try:
        _client().table("job_batches").update({
            "total_amount":     total_amount,
            "razorpay_link_id": link_id,
            "link_sent_at":     link_sent_at,
            "status":           "awaiting_payment",
        }).eq("batch_id", batch_id).execute()
    except Exception as e:
        logger.error(f"update_batch_payment error for {batch_id}: {e}")


def update_batch_paid(batch_id: str) -> None:
    """Mark a batch as paid."""
    try:
        _client().table("job_batches").update(
            {"status": "paid"}
        ).eq("batch_id", batch_id).execute()
    except Exception as e:
        logger.error(f"update_batch_paid error for {batch_id}: {e}")


# ── job_reviews ───────────────────────────────────────────────────────────────

def get_pending_review(phone: str) -> dict | None:
    """Return a pending (unsent rating) review row for a customer, or None."""
    try:
        result = (
            _client().table("job_reviews")
            .select("id")
            .eq("phone", phone)
            .is_("rating", "null")
            .eq("review_sent", True)
            .limit(1)
            .execute()
        )
        return result.data[0] if result.data else None
    except Exception as e:
        logger.error(f"get_pending_review error for {phone}: {e}")
        return None


# ── Supabase Storage (replaces C:\Printosky\Jobs\Incoming\) ──────────────────

INCOMING_BUCKET = "incoming-files"


def upload_file(filename: str, content: bytes, mime_type: str) -> str:
    """
    Upload a customer file to Supabase Storage.
    Returns the public URL (store PC polls Supabase and downloads from here).
    """
    try:
        _client().storage.from_(INCOMING_BUCKET).upload(
            path=filename,
            file=content,
            file_options={"content-type": mime_type, "upsert": "true"},
        )
        return _client().storage.from_(INCOMING_BUCKET).get_public_url(filename)
    except Exception as e:
        logger.error(f"upload_file error for {filename}: {e}")
        return ""


# ── signed URLs ───────────────────────────────────────────────────────────────
#
# The buckets are moving from public to private. Rows written over the last
# months hold a permanent `/object/public/<bucket>/<key>` URL, so readers cannot
# simply be pointed at a new column: they have to turn whatever a row happens to
# carry into a bucket + object key, then mint a short-lived signed URL for it.
# `storage_ref()` does the parsing, `signed_url()` does the minting.
#
# Deliberately fail-soft while the buckets are still public: if signing fails,
# alert through ops_watchdog and hand back the original reference. That way this
# code can be deployed to the store PCs *before* the buckets are flipped without
# any risk to printing — and once they are flipped, a signing failure is loud
# and the download fails cleanly instead of printing the wrong thing.

SIGNED_URL_TTL = 3600          # 1 hour; a download starts within seconds of minting
_KNOWN_BUCKETS = ("incoming-files", "manuscripts", "academic-outputs", "notes")


def storage_ref(url_or_path: str, bucket: str = INCOMING_BUCKET) -> tuple[str, str]:
    """Reduce a stored storage reference to ``(bucket, object_key)``.

    Accepts every form the database actually holds:

    * ``https://<ref>.supabase.co/storage/v1/object/public/incoming-files/a/b.pdf``
    * the same with a trailing ``?`` (roughly a third of `jobs.file_url` rows)
      or percent-encoded spaces
    * an already-signed ``/object/sign/<bucket>/<key>?token=...`` URL
    * a bare object key such as ``project-builder/orders/X.docx``

    ``bucket`` is the fallback for a bare key; a bucket named in the URL wins.
    Mirrors ``tools/storage_cleanup.py:object_key()``, which learned the hard way
    that comparing raw URL strings reports live files as unreferenced.
    """
    from urllib.parse import unquote, urlsplit

    ref = (url_or_path or "").strip()
    if not ref:
        return bucket, ""

    if "://" in ref:
        path = urlsplit(ref).path
        for marker in ("/storage/v1/object/public/", "/storage/v1/object/sign/",
                       "/storage/v1/object/"):
            idx = path.find(marker)
            if idx == -1:
                continue
            rest = path[idx + len(marker):]
            head, _, tail = rest.partition("/")
            if head in _KNOWN_BUCKETS and tail:
                return head, unquote(tail).strip().lstrip("/")
            return bucket, unquote(rest).strip().lstrip("/")
        return bucket, unquote(path).strip().lstrip("/")

    key = ref.split("?", 1)[0]
    head, _, tail = key.partition("/")
    if head in _KNOWN_BUCKETS and tail:
        return head, unquote(tail).strip().lstrip("/")
    return bucket, unquote(key).strip().lstrip("/")


def signed_url(url_or_path: str, bucket: str = INCOMING_BUCKET,
               ttl: int = SIGNED_URL_TTL) -> str:
    """Short-lived signed download URL for a stored object.

    Takes a bare object key or any stored public/signed URL (see
    ``storage_ref``). On failure it alerts and returns ``url_or_path``
    unchanged, so a caller on a still-public bucket keeps working — see the
    note above this function.
    """
    target_bucket, key = storage_ref(url_or_path, bucket)
    if not key:
        return url_or_path or ""
    try:
        result = _client().storage.from_(target_bucket).create_signed_url(key, ttl)
        url = ""
        if isinstance(result, dict):
            url = result.get("signedURL") or result.get("signed_url") or ""
        if not url:
            raise RuntimeError(f"no signedURL in response: {result!r}")
        _report_storage("storage.sign", True, "")
        return url
    except Exception as exc:
        logger.error("signed_url error for %s/%s: %s", target_bucket, key, exc)
        _report_storage(
            "storage.sign", False,
            f"could not sign {target_bucket}/{key} — {exc}. "
            "Falling back to the stored URL; that only works while the bucket "
            "is public, so downloads break once it is flipped."
        )
        return url_or_path or ""


def _report_storage(check: str, ok: bool, detail: str) -> None:
    """Alert through ops_watchdog, without making db_cloud depend on it."""
    try:
        from ops_watchdog import report
        report(check, ok, detail)
    except Exception:
        # ops_watchdog is unavailable on Vercel (no sqlite state dir). The
        # logger.error above is still emitted, so this is not a silent failure.
        logger.warning("ops_watchdog unavailable for %s (ok=%s): %s", check, ok, detail)


# ── conversation_log ──────────────────────────────────────────────────────────

def last_inbound_at(phone: str):
    """When `phone` last messaged us, as an aware UTC datetime, or None.

    Used to work out how much of Meta's 24h customer-service window is left.
    Returns None both when there is no such row and when the query fails: the
    caller treats an unknown window as shut, which alerts, rather than as open,
    which would hide a live outage.
    """
    from datetime import datetime, timezone
    try:
        res = (
            _client()
            .table("conversation_log")
            .select("created_at")
            .eq("phone", phone)
            .eq("direction", "inbound")
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        rows = res.data or []
        if not rows:
            return None
        dt = datetime.fromisoformat(str(rows[0]["created_at"]).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception as exc:
        logger.error("last_inbound_at(%s) failed: %s", phone, exc)
        return None


def outbound_contains_since(phone: str, since, marker: str) -> bool:
    """True if we sent `phone` a message containing `marker` at or after `since`.

    How a once-per-window reminder stays once-per-window without any stored
    state: the reminder we already sent is itself in the log. On failure it
    returns True \u2014 a missed reminder is a smaller harm than hammering Anu with
    one every hour because the dedup query is down.
    """
    try:
        ts = since.isoformat() if hasattr(since, "isoformat") else str(since)
        res = (
            _client()
            .table("conversation_log")
            .select("id")
            .eq("phone", phone)
            .eq("direction", "outbound")
            .gte("created_at", ts)
            .ilike("body", f"%{marker}%")
            .limit(1)
            .execute()
        )
        return bool(res.data)
    except Exception as exc:
        logger.error("outbound_contains_since(%s) failed: %s", phone, exc)
        return True



def log_message(phone: str, direction: str, body: str,
                message_type: str = "text", filename: str | None = None,
                job_id: str | None = None,
                media_url: str | None = None,
                channel: str = "whatsapp") -> None:
    """Insert a row into conversation_log. Silent on error — never raises.

    `channel` (v45) defaults to whatsapp, which is what every row written
    before it existed means. An Instagram thread puts the IGSID in `phone`:
    it is the only identity that person has, and the Conversations console
    needs the channel to know it cannot dial it.
    """
    try:
        _client().table("conversation_log").insert({
            "phone":        phone,
            "channel":      channel,
            "direction":    direction,
            "message_type": message_type,
            "body":         (body or "")[:2000],
            "filename":     filename,
            "job_id":       job_id,
            "media_url":    media_url,
        }).execute()
    except Exception as e:
        logger.warning(f"log_message error ({direction} {phone}): {e}")


def has_recent_outbound(phone: str, minutes: int = 5) -> bool:
    """True if there is an outbound message for this phone in the last N minutes.
    Used to suppress redundant inbound alerts when the bot is actively replying."""
    try:
        from datetime import datetime, timezone, timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
        res = (
            _client()
            .table("conversation_log")
            .select("id", count="exact")
            .eq("phone", phone)
            .eq("direction", "outbound")
            .gte("created_at", cutoff)
            .limit(1)
            .execute()
        )
        return (res.count or 0) > 0
    except Exception:
        return False


# Meta lets a business send free-form text only within 24h of the customer's
# last message. Past that, the API still returns 200 and the message is
# silently dropped — which is how an ad lead who asked a question at 09:53 on
# 19 Sep got their answer typed at 13:08 the next day, 27h15m later, into
# nothing at all.
WA_SERVICE_WINDOW_HOURS = 24.0
WA_WINDOW_WARN_HOURS = 20.0


def hours_since_last_inbound(phone: str) -> float | None:
    """Age in hours of this customer's most recent message to us.

    None when we have never heard from them, or the lookup failed — the caller
    must treat that as "unknown", never as "plenty of time left".
    """
    try:
        from datetime import datetime, timezone
        rows = (_client().table("conversation_log")
                .select("created_at")
                .eq("phone", phone).eq("direction", "inbound")
                .order("created_at", desc=True).limit(1).execute())
        if not rows.data:
            return None
        last = datetime.fromisoformat(str(rows.data[0]["created_at"]).replace("Z", "+00:00"))
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - last).total_seconds() / 3600.0
    except Exception as exc:
        logger.warning("hours_since_last_inbound(%s) failed: %s", phone, exc)
        return None


# ── WhatsApp (Meta) per-message cost tracking ─────────────────────────────────
# Meta never returns a money amount, but each outbound message's status callback
# carries a `pricing` object: category (service / marketing / utility /
# authentication) + a `billable` flag. We honour `billable` (service and
# in-window utility are free) and apply this rate card to ESTIMATE the INR spend.
# VERIFY rates against Meta's current India price list — they change; only the
# `billable` flag from Meta is authoritative for whether a message is charged.
WA_RATE_CARD_INR: dict[str, float] = {
    "marketing":      0.78,
    "utility":        0.12,
    "authentication": 0.12,
    "service":        0.00,
}


def wa_estimated_cost_inr(category: str | None, billable: bool | None) -> float:
    """Estimated INR for one message given Meta's category + billable flag."""
    if not billable:
        return 0.0
    return float(WA_RATE_CARD_INR.get((category or "").lower(), 0.0))


def record_wa_message_cost(wamid: str, recipient: str | None, status: str | None,
                           pricing: dict | None = None,
                           conversation: dict | None = None) -> None:
    """Upsert a per-message WhatsApp cost row from a Meta status callback.

    Keyed by wamid; called for every status (sent / delivered / read / failed).
    The `pricing` object usually arrives on 'sent'. Cost fields are written only
    when `pricing` is present, so a later status without pricing never clears an
    earlier estimate. Silent on error — cost telemetry must never break the
    webhook.
    """
    if not wamid:
        return
    row: dict = {
        "wamid":      wamid,
        "recipient":  recipient,
        "status":     status,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if pricing:
        category = pricing.get("category")
        billable = pricing.get("billable")
        row["category"]      = category
        row["billable"]      = billable
        row["pricing_model"] = pricing.get("pricing_model")
        row["est_cost_inr"]  = wa_estimated_cost_inr(category, billable)
    if conversation:
        row["conversation_id"] = conversation.get("id")
        row["origin_type"]     = (conversation.get("origin") or {}).get("type")
    try:
        _client().table("wa_message_costs").upsert(row, on_conflict="wamid").execute()
    except Exception as exc:
        logger.warning("record_wa_message_cost error for %s: %s", wamid, exc)

    if (status or "").lower() == "failed":
        logger.warning("WhatsApp would not deliver %s to %s", wamid[:24],
                       recipient or "?")


def undelivered_since(hours: int = 24) -> dict:
    """Messages Meta accepted and then did not deliver, over a recent window.

    A 'failed' status means the send returned 200 and the customer got
    nothing — almost always the 24-hour reply window closing, which no error at
    send time can report. It was being written to a table nobody reads: 118 of
    September's 761 messages, 15.5%, never arrived, including the staff answer
    to an ad lead who had been waiting 27 hours.

    This is a ROLLUP on purpose. The obvious place for the alert is the status
    callback itself, but that runs on Vercel, where ops_watchdog has no SQLite
    to remember an alert in and so cannot dedup — the 116 failures of 10 Sep
    would have been 116 WhatsApps. The chat-audit cron reads this twice a day
    and reports it once, which is also what lets the check announce its own
    recovery.

    Returns {"failed", "recipients", "sample", "window_hours"}; all zero/empty
    when the lookup fails, with `ok` False so the caller does not read a broken
    query as good news.
    """
    out = {"failed": 0, "recipients": 0, "sample": [], "window_hours": hours,
           "ok": False}
    try:
        from datetime import datetime, timezone, timedelta
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        rows = (_client().table("wa_message_costs")
                .select("recipient,created_at")
                .eq("status", "failed").gte("created_at", since)
                .order("created_at", desc=True).limit(500).execute())
        people = [r.get("recipient") for r in (rows.data or []) if r.get("recipient")]
        out.update(failed=len(rows.data or []),
                   recipients=len(set(people)),
                   sample=sorted(set(people))[:5],
                   ok=True)
    except Exception as exc:
        logger.warning("undelivered_since(%s) failed: %s", hours, exc)
    return out



def record_ad_click(phone: str, wamid: str, referral: dict,
                    channel: str = "whatsapp", igsid: str | None = None) -> bool:
    """Store a click-to-WhatsApp arrival and stamp first touch on the contact.

    Meta attaches `referral` to the first message after someone taps a
    click-to-WhatsApp ad. It carries the ad id (`source_id`) and the click id
    (`ctwa_clid`) -- the only link between money spent on an ad and anything
    that customer later buys. Meta sends it once and never resends it.

    Unlike the best-effort recorders around it, this one lets the caller know it
    failed: errors propagate and api/index.py alerts on them. A cost row can be
    reconstructed from Meta's own billing later; a dropped referral cannot be
    reconstructed from anywhere.

    Returns True when the click was stored.
    """
    # Instagram identifies a person by IGSID and issues no phone number at all,
    # so v45 made `phone` nullable behind a CHECK that one of the two is
    # present. One identity or the other; never neither.
    igsid = (igsid or "").strip() or None
    if not (phone or igsid) or not referral:
        return False

    row = {
        "phone":       phone or None,
        "igsid":       igsid,
        "channel":     channel,
        "wamid":       wamid or None,
        "source_type": referral.get("source_type"),
        "source_id":   referral.get("source_id"),
        "source_url":  referral.get("source_url"),
        "ctwa_clid":   referral.get("ctwa_clid"),
        "headline":    referral.get("headline"),
        "body":        referral.get("body"),
    }
    client = _client()

    # The webhook's wamid guard already drops Meta's retries, so this upsert is
    # a second line of defence rather than the primary one -- and the reason
    # wamid is UNIQUE. A referral with no wamid still gets recorded: an
    # unattributed duplicate beats a lost click.
    if wamid:
        client.table("ad_clicks").upsert(row, on_conflict="wamid").execute()
    else:
        client.table("ad_clicks").insert(row).execute()

    # whatsapp_contacts is keyed on a phone number, so an Instagram click has
    # no row to stamp here. instagram_threads carries its first touch instead,
    # written by record_instagram_message on the same webhook turn.
    if not phone:
        return True

    # Ensure the contact row exists before stamping it. Sending only `phone`
    # cannot clear a name already stored by upsert_contact().
    client.table("whatsapp_contacts").upsert(
        {"phone": phone}, on_conflict="phone"
    ).execute()

    # is_("first_ad_at", "null") makes this a no-op on every later click, so the
    # ad that actually won the customer keeps the credit -- and it does so in
    # one statement, with no read-then-write race against a second click.
    client.table("whatsapp_contacts").update({
        "first_ad_source_id": row["source_id"],
        "first_ctwa_clid":    row["ctwa_clid"],
        "first_ad_at":        datetime.now(timezone.utc).isoformat(),
    }).eq("phone", phone).is_("first_ad_at", "null").execute()

    return True


# ── Instagram Direct (SCHEMA v45) ────────────────────────────────────────────
# Instagram has no phone number, so it cannot use whatsapp_contacts or the
# conversation_log-based welcome guard. instagram_threads is the equivalent:
# one row per person per business account, carrying first-touch attribution,
# the welcome-once stamp and the needs_human flag the chat-audit digest reads.

def get_instagram_thread(igsid: str) -> dict | None:
    """The thread row for this IGSID, or None. Never raises."""
    if not igsid:
        return None
    try:
        rows = (_client().table("instagram_threads")
                .select("*").eq("igsid", igsid).limit(1).execute())
        return rows.data[0] if rows.data else None
    except Exception as exc:
        logger.warning("get_instagram_thread(%s) failed: %s", igsid, exc)
        return None


def touch_instagram_thread(igsid: str, *, username: str | None = None,
                           name: str | None = None,
                           inbound: bool = False, outbound: bool = False,
                           welcomed: bool = False,
                           needs_human: bool | None = None,
                           first_ad: dict | None = None) -> bool:
    """Create or update the thread row. Returns True when the write landed.

    Errors propagate as False rather than an exception -- a DM must still be
    answered when the bookkeeping fails -- but the caller reports it, because
    a thread that is never stamped `welcomed_at` gets the ad welcome again on
    the next message, forever.

    `first_ad` is applied ONLY when the row has no first_ad_at, so the ad that
    actually introduced the customer keeps the credit. That mirrors the
    is_("first_ad_at", "null") guard record_ad_click uses on the WhatsApp side.
    """
    if not igsid:
        return False
    now = datetime.now(timezone.utc).isoformat()
    row: dict = {"igsid": igsid, "updated_at": now}
    if username:
        row["username"] = username
    if name:
        row["name"] = name
    if inbound:
        row["last_inbound_at"] = now
    if outbound:
        row["last_outbound_at"] = now
    if welcomed:
        row["welcomed_at"] = now
    if needs_human is not None:
        row["needs_human"] = bool(needs_human)

    try:
        client = _client()
        client.table("instagram_threads").upsert(
            row, on_conflict="igsid").execute()
        if first_ad:
            client.table("instagram_threads").update({
                "first_ad_id":  first_ad.get("source_id"),
                "first_ad_ref": first_ad.get("source_url"),
                "first_ad_at":  now,
            }).eq("igsid", igsid).is_("first_ad_at", "null").execute()
        return True
    except Exception as exc:
        logger.error("touch_instagram_thread(%s) failed: %s", igsid, exc)
        return False


def instagram_waiting() -> dict:
    """Instagram threads sitting on a human, for the chat-audit digest.

    Returns {"waiting", "sample", "ok"}; `ok` False when the lookup failed, so
    the caller never reads a broken query as "nobody is waiting".
    """
    out = {"waiting": 0, "sample": [], "ok": False}
    try:
        rows = (_client().table("instagram_threads")
                .select("igsid,username,last_inbound_at")
                .eq("needs_human", True)
                .order("last_inbound_at", desc=True).limit(50).execute())
        data = rows.data or []
        out.update(waiting=len(data), ok=True,
                   sample=[(r.get("username") or r.get("igsid")) for r in data[:5]])
    except Exception as exc:
        logger.warning("instagram_waiting failed: %s", exc)
    return out


# The webhook logs the bot's auto-reply a few hundred ms BEFORE the inbound that
# triggered it (clock skew between Meta's inbound timestamp and the server's
# outbound send time). A strict "outbound after inbound" check therefore flags
# immediately-answered messages as breaches. Treat an outbound within this many
# seconds before the inbound (or any time after) as a reply.
SLA_REPLY_TOLERANCE_SECONDS = 120


def _compute_sla_breaches(rows, now, threshold_hours: int = 1,
                          reply_tolerance_seconds: int = SLA_REPLY_TOLERANCE_SECONDS) -> list[dict]:
    """Pure breach computation from conversation_log rows (order-independent).

    A breach = a phone whose newest inbound is older than `threshold_hours` and
    has no outbound reply within `reply_tolerance_seconds` before it (or any time
    after). `now` and parsed timestamps are timezone-aware UTC.
    """
    from datetime import datetime, timedelta

    def _parse(ts):
        try:
            return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except Exception:
            return None

    latest: dict[str, dict] = {}
    for r in rows:
        ph = r.get("phone")
        if not ph:
            continue
        dt = _parse(r.get("created_at"))
        if dt is None:
            continue
        slot = latest.setdefault(ph, {})
        d = r.get("direction")
        if d == "inbound":
            if "in" not in slot or dt > slot["in"]:
                slot["in"] = dt
        elif d == "outbound":
            if "out" not in slot or dt > slot["out"]:
                slot["out"] = dt

    threshold = now - timedelta(hours=threshold_hours)
    tol = timedelta(seconds=reply_tolerance_seconds)
    breaches: list[dict] = []
    for ph, slot in latest.items():
        last_in = slot.get("in")
        if last_in is None:
            continue
        last_out = slot.get("out")
        if last_out is not None and last_out > last_in - tol:
            continue                       # replied (allowing for the logging artifact)
        if last_in > threshold:
            continue                       # not yet older than threshold_hours
        breaches.append({"phone": ph, "last_inbound_at": last_in.isoformat()})
    return breaches


#: Row ceiling for the fallback path only. The RPC has no equivalent, which is
#: the point of it — see _sla_breaches_clientside.
SLA_FALLBACK_ROW_CAP = 2000


def _sla_breaches_rpc(client, threshold_hours, lookback_hours) -> list[dict] | None:
    """Ask Postgres to compute the breaches (SCHEMA_v44).

    Returns the breach list — possibly empty, which is a real answer — or None
    when the RPC could not be used at all, so the caller can fall back.
    """
    try:
        resp = client.rpc("sla_breaches", {
            "threshold_hours":   float(threshold_hours),
            "tolerance_seconds": float(SLA_REPLY_TOLERANCE_SECONDS),
            "lookback_hours":    float(lookback_hours),
        }).execute()
    except Exception as exc:
        # Most likely the migration has not been applied yet: the API deploys
        # from a push to main, the SQL does not, so there is a window where the
        # function does not exist. Named loudly because the fallback is capped
        # and this should not be the steady state.
        logger.warning(
            "sla_breaches RPC unavailable (%s) — falling back to the capped "
            "client-side sweep. Apply api/migrations/SCHEMA_v44_sla_breaches_rpc.sql.",
            exc,
        )
        _note_degraded(
            "SLA sweep is on the capped fallback — a waiting customer can go "
            "unreported. Apply SCHEMA_v44_sla_breaches_rpc.sql."
        )
        return None
    return [
        {"phone": r.get("phone"), "last_inbound_at": r.get("last_inbound_at")}
        for r in (resp.data or [])
        if r.get("phone")
    ]


def _sla_breaches_clientside(client, threshold_hours, lookback_hours) -> list[dict]:
    """The original sweep: pull rows, reduce them here. Fallback only.

    This is capped at SLA_FALLBACK_ROW_CAP newest rows, and the cap is lossy: a
    busy window pushes an older unanswered message off the end and its customer
    is never alerted. That is why the RPC exists. Kept so a deploy that lands
    before the migration still reports something rather than nothing.
    """
    from datetime import datetime, timezone, timedelta

    cutoff_iso = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).isoformat()
    rows = (
        client.table("conversation_log")
        .select("phone,direction,created_at")
        .gte("created_at", cutoff_iso)
        # WhatsApp only, matching v45's sla_breaches(). An Instagram row puts
        # an IGSID in `phone`, and the cooldown that stops this repeating
        # itself lives in whatsapp_contacts, which an IGSID never matches.
        .eq("channel", "whatsapp")
        .order("created_at", desc=True)
        .limit(SLA_FALLBACK_ROW_CAP)
        .execute()
        .data
        or []
    )
    if len(rows) >= SLA_FALLBACK_ROW_CAP:
        logger.warning(
            "SLA fallback hit its %d-row cap — breaches older than the newest "
            "%d messages cannot be seen on this path. Apply SCHEMA_v44.",
            SLA_FALLBACK_ROW_CAP, SLA_FALLBACK_ROW_CAP,
        )
    return _compute_sla_breaches(rows, datetime.now(timezone.utc), threshold_hours)


def find_sla_breaches(threshold_hours: int = 1,
                      alert_cooldown_hours: int = 6,
                      lookback_hours: int = 48) -> list[dict]:
    """Return customers whose newest inbound > threshold_hours has no later reply.

    Returns a list of {"phone", "last_inbound_at"} dicts, excluding any phone
    that was already alerted within `alert_cooldown_hours` (cooldown to avoid
    repeating the same nag).

    Postgres does the aggregation (SCHEMA_v44); the client-side sweep this
    replaced remains as a fallback for a deploy that lands before the migration.
    The two are held to identical output by tests/test_sla_breaches_sql.py.
    """
    from datetime import datetime, timezone, timedelta
    try:
        client = _client()
        breaches = _sla_breaches_rpc(client, threshold_hours, lookback_hours)
        if breaches is None:
            breaches = _sla_breaches_clientside(client, threshold_hours, lookback_hours)

        if not breaches or alert_cooldown_hours <= 0:
            return breaches

        cooldown_iso = (datetime.now(timezone.utc)
                        - timedelta(hours=alert_cooldown_hours)).isoformat()
        contacts = (
            client.table("whatsapp_contacts")
            .select("phone,last_sla_alert_at")
            .in_("phone", [b["phone"] for b in breaches])
            .execute()
            .data
            or []
        )
        recently_alerted = {
            c["phone"] for c in contacts
            if c.get("last_sla_alert_at") and c["last_sla_alert_at"] > cooldown_iso
        }
        return [b for b in breaches if b["phone"] not in recently_alerted]
    except Exception as exc:
        logger.error("find_sla_breaches error: %s", exc)
        return []


def mark_sla_alerted(phone: str) -> None:
    """Stamp last_sla_alert_at=now on a contact; silent on error."""
    try:
        _client().table("whatsapp_contacts").upsert(
            {"phone": phone,
             "last_sla_alert_at": datetime.now(timezone.utc).isoformat()},
            on_conflict="phone",
        ).execute()
    except Exception as exc:
        logger.warning("mark_sla_alerted error for %s: %s", phone, exc)


_HANDOFF_ACK_MARKERS = (
    "alerted the team",          # _handle_help_request ack
    "passed this to our team",   # _handle_vendor_message ack
    "a team member will reply",  # generic staff_hold ack
)


def _is_handoff_ack(body: str) -> bool:
    """True if an outbound message is one of the bot's automated handoff acks.
    An ack is NOT a human reply, so a chat whose last message is only an ack is
    still waiting on a person."""
    b = (body or "").lower()
    return any(m in b for m in _HANDOFF_ACK_MARKERS)


#: Row ceiling for the fallback path only. The RPC has no equivalent — it
#: returns one row per phone by construction. See _latest_messages_clientside.
LATEST_MESSAGES_FALLBACK_ROW_CAP = 4000

#: Lookups that ran on a lossy fallback during this invocation.
#:
#: A log line is not an alert (docs/FAIL_LOUD.md), and a migration that never
#: gets applied would otherwise leave these sweeps quietly lossy forever. This
#: is read by chat_audit_snapshot and printed in the twice-daily digest a human
#: actually reads.
#:
#: Why not ops_watchdog.report() here: its repeat-suppression lives in SQLite,
#: and on Vercel _db_path() resolves to None (the store's Windows path is
#: rejected on POSIX), so state is in-memory and dies with the container. Each
#: cold start would look like a first failure and alert again — measured at up
#: to 48/day for the 30-minute SLA cron, against metered outbound messages.
#: The digest is bounded to twice a day and reaches the same person.
_degraded: list[str] = []


def _note_degraded(what: str) -> None:
    if what not in _degraded:
        _degraded.append(what)


def take_degraded() -> list[str]:
    """Drain the degradations recorded so far, for the caller to report."""
    out = list(_degraded)
    _degraded.clear()
    return out


def _latest_messages_rpc(client, phones, lookback_hours) -> dict | None:
    """Newest conversation_log row per phone, from Postgres (SCHEMA_v46).

    Returns {phone: row} — possibly empty, which is a real answer — or None
    when the RPC could not be used at all, so the caller can fall back.
    """
    try:
        resp = client.rpc("latest_messages", {
            "phones":         list(phones),
            "lookback_hours": float(lookback_hours),
        }).execute()
    except Exception as exc:
        logger.warning(
            "latest_messages RPC unavailable (%s) — falling back to the capped "
            "log scan. Apply api/migrations/SCHEMA_v46_latest_messages_rpc.sql.",
            exc,
        )
        _note_degraded(
            "chat-audit last-message lookup is on the capped fallback — "
            "an already-answered chat can show as still waiting. "
            "Apply SCHEMA_v46_latest_messages_rpc.sql."
        )
        return None
    return {r["phone"]: r for r in (resp.data or []) if r.get("phone")}


def _latest_messages_clientside(client, phones, lookback_hours) -> dict:
    """The original scan: pull the log and keep the first row seen per phone.

    Fallback only, and lossy. It reads every phone's messages to answer about a
    handful, and its cap drops a flagged phone whose newest message falls
    outside the newest LATEST_MESSAGES_FALLBACK_ROW_CAP rows — which reads as
    "no reply yet" and reports an already-handled chat as still waiting.

    The phone filter is new here: the old query had none, so this is strictly
    less lossy than what it replaced even before the RPC exists.
    """
    from datetime import timedelta

    wanted = [p for p in phones if p]
    if not wanted:
        return {}

    cutoff = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).isoformat()
    log_rows = (
        client.table("conversation_log")
        .select("phone,direction,body,created_at")
        .in_("phone", wanted)
        .gte("created_at", cutoff)
        # WhatsApp only, matching the RPC and SCHEMA_v45's reasoning: Instagram
        # rows carry an IGSID in the phone column, and this digest is keyed on a
        # number staff can open in the Conversations tab.
        .eq("channel", "whatsapp")
        .order("created_at", desc=True)
        .limit(LATEST_MESSAGES_FALLBACK_ROW_CAP)
        .execute()
        .data
        or []
    )
    if len(log_rows) >= LATEST_MESSAGES_FALLBACK_ROW_CAP:
        logger.warning(
            "chat-audit fallback hit its %d-row cap — a flagged chat may be "
            "reported as waiting when it was already answered. Apply SCHEMA_v46.",
            LATEST_MESSAGES_FALLBACK_ROW_CAP,
        )

    out: dict = {}
    for lr in log_rows:                   # desc order → first seen is newest
        out.setdefault(lr.get("phone"), lr)
    return out


def _latest_messages(client, phones, lookback_hours) -> dict:
    """Newest message per phone, server-side where available.

    Never raises: the chat audit is a digest, and one missing lookup must not
    cost the whole snapshot. An empty result is indistinguishable from "no
    messages", which is the same answer the row scan gave on failure.
    """
    wanted = [p for p in phones if p]
    if not wanted:
        return {}
    try:
        found = _latest_messages_rpc(client, wanted, lookback_hours)
        if found is None:
            found = _latest_messages_clientside(client, wanted, lookback_hours)
        return found
    except Exception as exc:
        logger.error("chat_audit_snapshot last-message error: %s", exc)
        return {}


def chat_audit_snapshot(unanswered_threshold_hours: int = 1,
                        lookback_hours: int = 336) -> dict:
    """Read-only snapshot for the twice-daily chat audit (AM/PM).

    Returns a dict:
      open_handoffs: needs_human chats STILL waiting on a person — newest message
        is inbound, an ack, or absent. Oldest first. Each
        {phone, step, age_hours, since, last_dir}.
      handled_stale: needs_human chats where a human already sent a real reply
        (newest outbound is not an ack) → the flag is stale. The cron clears
        these; the digest does NOT escalate them.
      unanswered:    newest inbound > threshold with no reply (race-tolerant).
      counts:        {inbound, jobs, hours} from activity_counts(24h).
      pinned:        chats staff pinned for manual follow-up (list_pinned_contacts).
    """
    def _parse(ts):
        # last_help_request_at is timestamptz (aware); updated_at is TEXT and
        # often naive ("2026-06-13 06:37:10"). Force UTC so the subtraction from
        # now(UTC) never mixes naive/aware datetimes.
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None

    out = {"open_handoffs": [], "handled_stale": [], "unanswered": [],
           "counts": {}, "pinned": [], "degraded": []}
    now = datetime.now(timezone.utc)

    try:
        rows = (
            _client().table("bot_sessions")
            .select("phone,step,needs_human,last_help_request_at,updated_at")
            .eq("needs_human", True)
            .execute()
            .data
            or []
        )

        # Newest message per flagged phone → tells "still waiting" from
        # "already replied (stale flag)". WhatsApp only: the Instagram queue is
        # counted separately (instagram_threads.needs_human) because this
        # digest's list is keyed on a phone number staff can open in the
        # Conversations tab, and an IGSID is not one (SCHEMA_v45).
        last_by_phone = _latest_messages(
            _client(), [r.get("phone") for r in rows], lookback_hours
        )

        waiting, handled = [], []
        for r in rows:
            phone = r.get("phone")
            since = _parse(r.get("last_help_request_at")) or _parse(r.get("updated_at"))
            age_h = round((now - since).total_seconds() / 3600.0, 1) if since else None
            last = last_by_phone.get(phone)
            last_dir = (last or {}).get("direction")
            # Handled only when a human's real reply is the last word.
            is_handled = bool(
                last and last_dir == "outbound"
                and not _is_handoff_ack(last.get("body"))
            )
            entry = {
                "phone": phone,
                "step": r.get("step"),
                "age_hours": age_h,
                "since": since.isoformat() if since else None,
                "last_dir": last_dir,
            }
            (handled if is_handled else waiting).append(entry)

        waiting.sort(
            key=lambda x: (x["age_hours"] is not None, x["age_hours"] or 0.0),
            reverse=True,
        )
        out["open_handoffs"] = waiting
        out["handled_stale"] = handled
    except Exception as exc:
        logger.error("chat_audit_snapshot handoffs error: %s", exc)

    try:
        out["unanswered"] = find_sla_breaches(
            threshold_hours=unanswered_threshold_hours, alert_cooldown_hours=0
        )
    except Exception as exc:
        logger.error("chat_audit_snapshot unanswered error: %s", exc)

    try:
        out["counts"] = activity_counts(hours=24)
    except Exception as exc:
        logger.error("chat_audit_snapshot counts error: %s", exc)

    try:
        out["pinned"] = list_pinned_contacts()
    except Exception as exc:
        logger.error("chat_audit_snapshot pinned error: %s", exc)

    # Anything that ran on a lossy fallback goes in the digest a human reads,
    # rather than only into a log nobody opens (docs/FAIL_LOUD.md).
    out["degraded"] = take_degraded()

    return out


def clear_needs_human(phone: str) -> bool:
    """Clear the needs_human flag for a phone (best-effort). Used by the chat
    audit to self-heal stale flags where a human has already replied."""
    try:
        _client().table("bot_sessions").update(
            {"needs_human": False}
        ).eq("phone", phone).execute()
        return True
    except Exception as exc:
        logger.warning("clear_needs_human(%s) failed: %s", phone, exc)
        return False


def activity_counts(hours: int = 24) -> dict:
    """Count recent activity for the daily liveness check.

    Returns {"inbound": N, "jobs": M, "hours": hours}. `inbound` is the number
    of inbound rows in conversation_log within the window — the strongest
    "is the WhatsApp webhook alive?" signal, since a live shop never goes a
    full day with zero inbound messages even if no print jobs are created.
    `jobs` is best-effort (jobs.received_at is naive IST text, so it's compared
    lexically against an IST wall-clock cutoff). On error each count is -1 so
    the caller can tell "query failed" apart from a genuine zero.
    """
    from datetime import datetime, timezone, timedelta

    out = {"inbound": -1, "jobs": -1, "hours": hours}
    client = _client()

    try:
        cutoff_iso = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        r = (
            client.table("conversation_log")
            .select("phone", count="exact")
            .eq("direction", "inbound")
            .gte("created_at", cutoff_iso)
            .limit(1)
            .execute()
        )
        cnt = getattr(r, "count", None)
        out["inbound"] = cnt if cnt is not None else len(r.data or [])
    except Exception as exc:
        logger.warning("activity_counts inbound error: %s", exc)

    try:
        # jobs.received_at is naive IST wall-clock text "YYYY-MM-DD HH:MM:SS".
        ist_cutoff = (
            datetime.now(timezone.utc) + timedelta(hours=5, minutes=30) - timedelta(hours=hours)
        ).strftime("%Y-%m-%d %H:%M:%S")
        r = (
            client.table("jobs")
            .select("job_id", count="exact")
            .gte("received_at", ist_cutoff)
            .limit(1)
            .execute()
        )
        cnt = getattr(r, "count", None)
        out["jobs"] = cnt if cnt is not None else len(r.data or [])
    except Exception as exc:
        logger.warning("activity_counts jobs error: %s", exc)

    return out


def is_new_contact(phone: str) -> bool:
    """True if there is no prior conversation history for this phone.

    Used to greet genuinely new customers exactly once. The webhook logs the
    current inbound message *after* routing, so a first-ever message sees zero
    rows here. On any error we return False — better silent than spamming.
    """
    try:
        result = (
            _client().table("conversation_log")
            .select("phone", count="exact")
            .eq("phone", phone)
            .limit(1)
            .execute()
        )
        count = getattr(result, "count", None)
        if count is not None:
            return count == 0
        return not (result.data or [])
    except Exception as e:
        logger.error(f"is_new_contact error for {phone}: {e}")
        return False


# ── WhatsApp contacts ─────────────────────────────────────────────────────────

def get_media_url(path: str) -> str:
    """Return a short-lived signed download URL for a stored file.

    Was a permanent public URL; now signed, so it keeps working once the
    buckets are private. Accepts a bare object key or an already-stored
    public URL — see ``storage_ref``.
    """
    return signed_url(path)


# ── Project Builder orders ────────────────────────────────────────────────────

PB_ORDERS_PREFIX = "project-builder/orders"
_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def upload_pb_doc(order_id: str, docx_bytes: bytes) -> str:
    """Upload a generated project builder DOCX to Supabase Storage.

    Stored under incoming-files/project-builder/orders/{order_id}.docx.
    Returns a signed URL for immediate delivery to the customer. The durable
    reference is the path, which callers persist separately (``storage_path``
    on ``project_builder_orders``); re-sign it with ``signed_url`` when the
    link is handed out again.
    """
    path = f"{PB_ORDERS_PREFIX}/{order_id}.docx"
    try:
        _client().storage.from_(INCOMING_BUCKET).upload(
            path=path,
            file=docx_bytes,
            file_options={"content-type": _DOCX_MIME, "upsert": "true"},
        )
        return signed_url(path)
    except Exception as e:
        logger.error(f"upload_pb_doc error for {order_id}: {e}")
        return ""


def save_pb_order(order_id: str, tier: str, university: str,
                  whatsapp_phone: str, student_name: str,
                  razorpay_order_id: str, razorpay_payment_id: str,
                  amount_inr: int, storage_path: str, download_url: str) -> bool:
    """Insert a project builder order into project_builder_orders table."""
    try:
        _client().table("project_builder_orders").insert({
            "id":                  order_id,
            "tier":                tier,
            "university":          university,
            "whatsapp_phone":      whatsapp_phone,
            "student_name":        student_name,
            "razorpay_order_id":   razorpay_order_id,
            "razorpay_payment_id": razorpay_payment_id,
            "amount_inr":          amount_inr,
            "storage_path":        storage_path,
            "download_url":        download_url,
            "status":              "delivered",
        }).execute()
        return True
    except Exception as e:
        logger.error(f"save_pb_order error for {order_id}: {e}")
        return False


def get_pb_order(order_id: str, whatsapp_phone: str | None = None) -> dict | None:
    """Fetch a project builder order by ID, optionally verifying the phone number."""
    try:
        q = _client().table("project_builder_orders").select("*").eq("id", order_id)
        if whatsapp_phone:
            digits = "".join(c for c in whatsapp_phone if c.isdigit())
            if len(digits) == 10:
                digits = "91" + digits
            q = q.eq("whatsapp_phone", digits)
        res = q.limit(1).execute()
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"get_pb_order error: {e}")
        return None


def list_pb_orders(limit: int = 100) -> list:
    """List all project builder orders newest-first (admin use)."""
    try:
        res = (
            _client().table("project_builder_orders")
            .select("id,tier,university,whatsapp_phone,student_name,amount_inr,status,created_at,download_url")
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        return res.data or []
    except Exception as e:
        logger.error(f"list_pb_orders error: {e}")
        return []


# ---------------------------------------------------------------------------
# Project Builder operator queue (P0 Day 2.5)
# ---------------------------------------------------------------------------
# Failed-AI orders land here. An operator picks the row up from the admin
# dashboard, finishes the DOCX manually, uploads, and the customer is
# WhatsApped the download link. SLA = 6h from created_at.
# Table schema: api/migrations/SCHEMA_v18_pb_operator_queue.sql

PB_OPERATOR_QUEUE_PREFIX = "project-builder/operator-delivered"


def enqueue_operator_job(
    *,
    pb_order_id: str | None,
    customer_phone: str,
    student_name: str,
    university: str,
    tier: str,
    input_text: str,
    sonnet_partial: dict | None = None,
    opus_partial: dict | None = None,
    last_model_used: str = "",
    validation_errors: list[str] | None = None,
) -> str | None:
    """Insert a failed-AI order into pb_operator_queue. Returns the new
    queue row's UUID on success, None on failure (logged).
    """
    try:
        ai_attempts: list[dict] = []
        if sonnet_partial is not None:
            ai_attempts.append({"model": "sonnet", "structure": sonnet_partial})
        if opus_partial is not None:
            ai_attempts.append({"model": "opus",   "structure": opus_partial})
        if validation_errors:
            ai_attempts.append({
                "model":  last_model_used or "unknown",
                "errors": list(validation_errors),
            })

        row = {
            "pb_order_id":              pb_order_id,
            "customer_phone":           customer_phone,
            "student_name":             student_name,
            "university":               university,
            "tier":                     tier,
            "input_text":               input_text,
            "input_size_bytes":         len(input_text.encode("utf-8")) if input_text else 0,
            "ai_attempts":              ai_attempts,
            "sonnet_partial_structure": sonnet_partial,
            "opus_partial_structure":   opus_partial,
            "last_model_used":          last_model_used,
            # status, deadline_ts default to 'pending' + now+6h via DEFAULTs
        }
        res = _client().table("pb_operator_queue").insert(row).execute()
        if res.data:
            return res.data[0].get("id")
        return None
    except Exception as e:
        logger.error(f"enqueue_operator_job error: {e}")
        return None


def list_operator_queue(
    *,
    status: str | None = "pending",
    limit: int = 100,
) -> list:
    """List operator queue rows by deadline (most urgent first). Pass
    status=None to get every row regardless of state.
    """
    try:
        q = (
            _client().table("pb_operator_queue")
            .select("id,pb_order_id,customer_phone,student_name,university,tier,"
                     "input_size_bytes,last_model_used,status,assigned_to,"
                     "claimed_at,deadline_ts,delivered_at,created_at,"
                     "delivered_download_url")
            .order("deadline_ts", desc=False)
            .limit(limit)
        )
        if status is not None:
            q = q.eq("status", status)
        res = q.execute()
        return res.data or []
    except Exception as e:
        logger.error(f"list_operator_queue error: {e}")
        return []


def get_operator_job(queue_id: str) -> dict | None:
    """Fetch a single operator queue row including input_text and partials."""
    try:
        res = (
            _client().table("pb_operator_queue")
            .select("*")
            .eq("id", queue_id)
            .limit(1)
            .execute()
        )
        return res.data[0] if res.data else None
    except Exception as e:
        logger.error(f"get_operator_job error: {e}")
        return None


def claim_operator_job(queue_id: str, operator: str) -> bool:
    """Mark an operator queue row as claimed. Optimistic — only succeeds
    if the row is currently 'pending'. Refuses to re-claim.
    """
    from datetime import datetime, timezone
    try:
        res = (
            _client().table("pb_operator_queue")
            .update({
                "status":      "claimed",
                "assigned_to": operator,
                "claimed_at":  datetime.now(timezone.utc).isoformat(),
            })
            .eq("id", queue_id)
            .eq("status", "pending")
            .execute()
        )
        return bool(res.data)
    except Exception as e:
        logger.error(f"claim_operator_job error: {e}")
        return False


def deliver_operator_job(queue_id: str, docx_bytes: bytes) -> tuple[bool, str]:
    """Upload the operator-finished DOCX, mark the row delivered, return
    (success, public_url). The caller handles WhatsApp delivery
    notification — keeps this layer DB-only.
    """
    from datetime import datetime, timezone
    try:
        path = f"{PB_OPERATOR_QUEUE_PREFIX}/{queue_id}.docx"
        _client().storage.from_(INCOMING_BUCKET).upload(
            path=path,
            file=docx_bytes,
            file_options={"content-type": _DOCX_MIME, "upsert": "true"},
        )
        # `delivered_download_url` keeps the durable public-form reference so
        # it can be re-signed later (`delivered_docx_path` holds the key too);
        # the caller gets a signed link for immediate WhatsApp delivery.
        reference = _client().storage.from_(INCOMING_BUCKET).get_public_url(path)
        url = signed_url(path)

        _client().table("pb_operator_queue").update({
            "status":                 "delivered",
            "delivered_at":           datetime.now(timezone.utc).isoformat(),
            "delivered_docx_path":    path,
            "delivered_download_url": reference,
        }).eq("id", queue_id).execute()
        return True, url
    except Exception as e:
        logger.error(f"deliver_operator_job error: {e}")
        return False, ""


def get_operator_queue_depth() -> dict:
    """Return the current backlog size by status. Used by the admin
    dashboard SLA gauge and Premium-tier auto-pause logic.
    """
    from datetime import datetime, timezone
    try:
        res = (
            _client().table("pb_operator_queue")
            .select("status,deadline_ts,tier")
            .in_("status", ["pending", "claimed"])
            .execute()
        )
        rows = res.data or []
        now = datetime.now(timezone.utc)
        pending = sum(1 for r in rows if r.get("status") == "pending")
        claimed = sum(1 for r in rows if r.get("status") == "claimed")
        over_sla = 0
        for r in rows:
            try:
                dl = r.get("deadline_ts")
                if dl and datetime.fromisoformat(dl.replace("Z", "+00:00")) < now:
                    over_sla += 1
            except Exception:
                pass
        premium_in_q = sum(1 for r in rows
                            if r.get("tier") in ("premium", "luxury"))
        return {
            "pending":      pending,
            "claimed":      claimed,
            "total_open":   pending + claimed,
            "over_sla":     over_sla,
            "premium_in_q": premium_in_q,
        }
    except Exception as e:
        logger.error(f"get_operator_queue_depth error: {e}")
        return {"pending": 0, "claimed": 0, "total_open": 0,
                "over_sla": 0, "premium_in_q": 0, "_error": str(e)}


def upsert_contact(phone: str, name: str | None = None) -> None:
    """Insert or update a WhatsApp contact. Name only written when provided."""
    data: dict = {"phone": phone}
    if name:
        data["name"] = name
    try:
        _client().table("whatsapp_contacts").upsert(
            data, on_conflict="phone"
        ).execute()
    except Exception as exc:
        logger.warning("upsert_contact failed: %s", exc)


def mark_contact_seen(phone: str) -> None:
    """Set last_seen_at = now() for a contact (called when staff opens the thread).

    Uses upsert so a contact row is created if it doesn't exist yet.
    """
    try:
        from datetime import datetime, timezone
        _client().table("whatsapp_contacts").upsert(
            {"phone": phone, "last_seen_at": datetime.now(timezone.utc).isoformat()},
            on_conflict="phone",
        ).execute()
    except Exception as exc:
        logger.warning("mark_contact_seen failed: %s", exc)


# ── Chat triage: pin + follow-up notes (SCHEMA v30) ───────────────────────────
# Staff pin a chat and attach timestamped notes from the admin Conversations
# tab so a promised "I'll sort this out later" isn't forgotten. All functions
# are best-effort and tolerate the pre-v30 schema (missing column / table) by
# returning a neutral value rather than raising, so the inbox keeps working
# before the migration is applied.

def set_contact_pin(phone: str, pinned: bool) -> bool:
    """Pin or unpin a contact's chat. Pinned chats sort to the top of the admin
    inbox and surface in the twice-daily chat-audit digest. Upserts the row so a
    contact with no prior row can still be pinned. Returns False on error."""
    try:
        data = {
            "phone": phone,
            "pinned": bool(pinned),
            "pinned_at": datetime.now(timezone.utc).isoformat() if pinned else None,
        }
        _client().table("whatsapp_contacts").upsert(data, on_conflict="phone").execute()
        return True
    except Exception as exc:
        logger.warning("set_contact_pin(%s) failed: %s", phone, exc)
        return False


def add_contact_note(phone: str, note: str, created_by: str | None = None) -> dict:
    """Append a timestamped follow-up note to a contact (append-only — notes are
    never overwritten). Returns the inserted row, or {} on empty note / error."""
    note = (note or "").strip()
    if not note:
        return {}
    try:
        row = {"phone": phone, "note": note[:2000]}
        if created_by:
            row["created_by"] = str(created_by)[:60]
        res = _client().table("contact_notes").insert(row).execute()
        return (res.data or [{}])[0]
    except Exception as exc:
        logger.warning("add_contact_note(%s) failed: %s", phone, exc)
        return {}


def list_contact_notes(phone: str, limit: int = 50) -> list:
    """Return a contact's follow-up notes, newest first. [] on error/missing table."""
    try:
        return (
            _client().table("contact_notes")
            .select("id,note,created_by,created_at")
            .eq("phone", phone)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
            .data
            or []
        )
    except Exception as exc:
        logger.warning("list_contact_notes(%s) failed: %s", phone, exc)
        return []


def delete_contact_note(note_id) -> bool:
    """Delete one note by id (lets staff remove a mistaken entry). Best-effort."""
    try:
        _client().table("contact_notes").delete().eq("id", note_id).execute()
        return True
    except Exception as exc:
        logger.warning("delete_contact_note(%s) failed: %s", note_id, exc)
        return False


def contact_note_counts() -> dict:
    """{phone: count} of follow-up notes, for the inbox note badge. {} on error."""
    try:
        rows = (
            _client().table("contact_notes")
            .select("phone")
            .limit(5000)              # safety ceiling on the hot inbox-poll path
            .execute()
            .data
            or []
        )
    except Exception as exc:
        logger.warning("contact_note_counts failed: %s", exc)
        return {}
    counts: dict = {}
    for r in rows:
        p = r.get("phone")
        if p:
            counts[p] = counts.get(p, 0) + 1
    return counts


def list_pinned_contacts() -> list:
    """Pinned chats for the chat-audit digest, oldest-pin first. Each is
    {phone, name, pinned_at, age_hours, last_note}. [] on error/missing column."""
    try:
        rows = (
            _client().table("whatsapp_contacts")
            .select("phone,name,pinned,pinned_at")
            .eq("pinned", True)
            .execute()
            .data
            or []
        )
    except Exception as exc:
        logger.warning("list_pinned_contacts failed: %s", exc)
        return []
    if not rows:
        return []

    pinned_phones = [r.get("phone") for r in rows if r.get("phone")]
    notes_by_phone: dict = {}
    try:
        nrows = (
            _client().table("contact_notes")
            .select("phone,note,created_at")
            .in_("phone", pinned_phones)     # only the pinned set, not the whole table
            .order("created_at", desc=True)
            .execute()
            .data
            or []
        )
        for nr in nrows:                       # desc order → first seen is newest
            notes_by_phone.setdefault(nr.get("phone"), nr.get("note"))
    except Exception as exc:
        logger.debug("list_pinned_contacts notes lookup skipped: %s", exc)

    now = datetime.now(timezone.utc)
    out = []
    for r in rows:
        pa = r.get("pinned_at")
        age_h = None
        if pa:
            try:
                dt = datetime.fromisoformat(str(pa).replace("Z", "+00:00"))
                if not dt.tzinfo:
                    dt = dt.replace(tzinfo=timezone.utc)
                age_h = round((now - dt).total_seconds() / 3600.0, 1)
            except Exception:
                age_h = None
        out.append({
            "phone": r.get("phone"),
            "name": r.get("name"),
            "pinned_at": pa,
            "age_hours": age_h,
            "last_note": notes_by_phone.get(r.get("phone")),
        })
    # Oldest pin first — the chats most at risk of being forgotten lead the digest.
    out.sort(
        key=lambda x: (x["age_hours"] is not None, x["age_hours"] or 0.0),
        reverse=True,
    )
    return out


def _inbox_preview(row: dict) -> str:
    """Short inbox preview for a conversation_log row — mirrors the formatting in
    _handle_admin_conversations so search results render identically."""
    mt = row.get("message_type") or "text"
    if mt.startswith("image"):
        return "Image"
    if mt.startswith("audio"):
        return "Voice note"
    if mt.startswith("video"):
        return "Video"
    if "pdf" in mt or mt.startswith("application"):
        return f"File: {row.get('filename') or 'file'}"
    return (row.get("body") or "")[:60]


def search_contacts(q: str, limit: int = 30) -> list:
    """Find contacts by name or phone substring (case-insensitive) across the
    FULL history — not just the recent inbox window — so staff can reach a chat
    that has scrolled off the list. Returns inbox-shaped rows (same keys as
    _handle_admin_conversations) newest-message first. [] on short query/error.
    """
    q = (q or "").strip()
    if len(q) < 2:
        return []
    client = _client()
    pat = f"%{q}%"

    contacts: dict = {}
    try:
        by_name = (
            client.table("whatsapp_contacts")
            .select("phone,name,pinned,pinned_at")
            .ilike("name", pat)
            .limit(limit)
            .execute()
            .data
            or []
        )
        by_phone = (
            client.table("whatsapp_contacts")
            .select("phone,name,pinned,pinned_at")
            .ilike("phone", pat)
            .limit(limit)
            .execute()
            .data
            or []
        )
        for c in by_name + by_phone:
            contacts.setdefault(c["phone"], c)
    except Exception as exc:
        logger.warning("search_contacts contacts query failed: %s", exc)

    # Catch phones that have messages but no whatsapp_contacts row (e.g. no
    # captured profile name) when the term looks like part of a number.
    digits = "".join(ch for ch in q if ch.isdigit())
    if len(digits) >= 3:
        try:
            log_hits = (
                client.table("conversation_log")
                .select("phone")
                .ilike("phone", f"%{digits}%")
                .limit(200)
                .execute()
                .data
                or []
            )
            for r in log_hits:
                if r.get("phone"):
                    contacts.setdefault(r["phone"], {"phone": r["phone"]})
        except Exception as exc:
            logger.debug("search_contacts log lookup skipped: %s", exc)

    if not contacts:
        return []

    phones = list(contacts.keys())[:limit]

    # Latest message per matched phone for the preview + sort timestamp.
    last_by_phone: dict = {}
    try:
        rows = (
            client.table("conversation_log")
            .select("phone,direction,message_type,body,filename,created_at")
            .in_("phone", phones)
            .order("created_at", desc=True)
            .limit(2000)
            .execute()
            .data
            or []
        )
        for r in rows:                          # desc → first seen is newest
            last_by_phone.setdefault(r["phone"], r)
    except Exception as exc:
        logger.debug("search_contacts last-message lookup skipped: %s", exc)

    note_counts = contact_note_counts()
    out = []
    for ph in phones:
        c = contacts[ph]
        last = last_by_phone.get(ph) or {}
        out.append({
            "phone":             ph,
            "name":              c.get("name") or ph,
            "last_message":      _inbox_preview(last) if last else "",
            "last_message_type": last.get("message_type") or "text",
            "unread_count":      0,
            "ts":                last.get("created_at"),
            "needs_human":       False,
            "pinned":            bool(c.get("pinned")),
            "pinned_at":         c.get("pinned_at"),
            "note_count":        note_counts.get(ph, 0),
        })
    out.sort(key=lambda x: (x.get("ts") or ""), reverse=True)
    return out


# ── book_orders (book campaign) ─────────────────────────────────────────

# Statuses considered "in progress" — a new enquiry resumes/uses these rather
# than starting a fresh order. confirmed/cancelled are terminal.
BOOK_ACTIVE_STATUSES = ("collecting", "awaiting_payment", "payment_review", "partially_paid")
BOOK_PROOF_PREFIX = "book-payments"


def get_active_book_order(phone: str) -> dict:
    """Return the most recent in-progress book order for this phone, or {}."""
    try:
        result = (
            _client().table("book_orders")
            .select("*")
            .eq("phone", phone)
            .in_("status", list(BOOK_ACTIVE_STATUSES))
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        return result.data[0] if result.data else {}
    except Exception as exc:
        logger.error("get_active_book_order error for %s: %s", phone, exc)
        return {}


def get_unpaid_book_order(phone: str) -> dict:
    """Most recent order from this phone that still owes money, or {}.

    get_active_book_order stops at 'partially_paid', which was fine while
    nothing shipped before it was paid. A teacher's order goes out on her word
    and is often dispatched — sometimes delivered — before the customer pays,
    and their payment screenshot then matched no order at all: it fell through
    to print-job intake, the money never reached book_payments, and the balance
    was still counted against Divya's commission at settlement.

    Only 'pending' orders qualify: if Divya or the shop already took the cash,
    a screenshot from the customer is not what settles it.
    """
    try:
        rows = (
            _client().table("book_orders")
            .select("*")
            .eq("phone", phone)
            .eq("payment_collected_by", "pending")
            .not_.in_("status", ["cancelled", "rejected", "collecting"])
            .order("created_at", desc=True)
            .limit(10)
            .execute()
        ).data or []
    except Exception as exc:
        logger.error("get_unpaid_book_order error for %s: %s", phone, exc)
        return {}
    if not rows:
        return {}
    try:
        paid = book_amounts_paid([r.get("order_code") for r in rows])
    except Exception as exc:
        # Can't tell what is paid. Take the newest pending order rather than
        # dropping the screenshot: every one is verified by hand anyway, so a
        # proof on an already-paid order is a wasted glance, while a proof on no
        # order at all is a payment nobody ever sees.
        logger.error("get_unpaid_book_order: paid lookup failed for %s: %s", phone, exc)
        return rows[0]
    for row in rows:                       # newest first
        owed = float(row.get("grand_total") or 0) - paid.get(row.get("order_code"), 0.0)
        if owed > 0.01:
            return row
    return {}


def get_dispatched_book_order(phone: str) -> dict:
    """Return the most recent dispatched/delivered book order for this phone, or {}.

    Used to re-share tracking info when a customer asks about an order that has
    already shipped (distinct from get_active_book_order, which is in-progress).
    """
    try:
        result = (
            _client().table("book_orders")
            .select("*")
            .eq("phone", phone)
            .in_("status", ["dispatched", "delivered"])
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        return result.data[0] if result.data else {}
    except Exception as exc:
        logger.error("get_dispatched_book_order error for %s: %s", phone, exc)
        return {}


def create_book_order(order_code: str, phone: str, name: str | None = None,
                      source: str = "whatsapp") -> dict:
    """Insert a new 'collecting' book order. Returns the created row, or {}.

    `source` records where the order originated so books can be distinguished
    from other channels later: 'whatsapp' (conversational book flow),
    'website' (checkout form pasted in), alongside 'walk_in' / 'divya' from the
    manual-entry path.
    """
    try:
        result = (
            _client().table("book_orders")
            .insert({
                "order_code": order_code,
                "phone":      phone,
                "name":       name,
                "status":     "collecting",
                "source":     source,
            })
            .execute()
        )
        return result.data[0] if result.data else {}
    except Exception as exc:
        logger.error("create_book_order error for %s: %s", phone, exc)
        return {}


def update_book_order(order_code: str, **fields) -> bool:
    """Update fields on a book order by order_code.

    Returns True on success, False on failure (failure is also logged).
    Callers that must guarantee a state change (e.g. confirm) should check the
    return value and/or re-read the row — never assume success.
    """
    if not fields:
        return False
    fields["updated_at"] = datetime.now(timezone.utc).isoformat()
    try:
        _client().table("book_orders").update(fields).eq("order_code", order_code).execute()
        return True
    except Exception as exc:
        logger.error("update_book_order error for %s: %s", order_code, exc)
        return False


def get_book_order(order_code: str) -> dict:
    """Fetch a single book order by code, or {}."""
    try:
        result = (
            _client().table("book_orders")
            .select("*")
            .eq("order_code", order_code)
            .limit(1)
            .execute()
        )
        return result.data[0] if result.data else {}
    except Exception as exc:
        logger.error("get_book_order error for %s: %s", order_code, exc)
        return {}


def list_book_orders(status: str | None = None, limit: int = 100,
                     source: str | None = None, strict: bool = False) -> list:
    """List book orders, newest first. Optionally filter by status and source.

    `strict` re-raises a failed read. Pass it wherever the result is shown to
    staff as a list: [] has to mean "no orders", not "the query failed".
    """
    try:
        q = _client().table("book_orders").select("*")
        if status:
            q = q.eq("status", status)
        if source:
            q = q.eq("source", source)
        result = q.order("created_at", desc=True).limit(limit).execute()
        return result.data or []
    except Exception as exc:
        logger.error("list_book_orders error: %s", exc)
        if strict:
            raise
        return []


def list_fulfillable_book_orders(limit: int = 200, strict: bool = False) -> list:
    """Orders cleared to pick, pack and ship, newest first.

    'confirmed' means paid, so it is the normal answer. The exception is the
    teacher stream: those ship on Divya's word before any money arrives (see
    DIVYA_TRUST_STATUSES), and leaving them out would mean the pick list, the
    courier slips and the manifest importer all quietly stopped seeing the
    orders that are supposed to go out fastest.

    One helper so the pick list, the slips and the importer cannot disagree
    about what is shippable.
    """
    orders = list_book_orders(status="confirmed", limit=limit, strict=strict)
    for status in DIVYA_TRUST_STATUSES:
        orders += [o for o in list_book_orders(status=status, limit=limit,
                                               source="divya", strict=strict)]
    orders.sort(key=lambda o: str(o.get("created_at") or ""), reverse=True)
    return orders


# PostgREST returns at most this many rows however many are asked for, and does
# not say it cut the list short, so anything that must be complete pages.
_PAGE = 1000


def _all_rows(build) -> list:
    """Every row of a query. `build()` returns a fresh ordered query."""
    rows: list = []
    while True:
        page = build().range(len(rows), len(rows) + _PAGE - 1).execute().data or []
        rows.extend(page)
        if len(page) < _PAGE:
            return rows


def book_board_orders(closed: tuple) -> list:
    """Every book order not in a `closed` status. Raises on failure."""
    return _all_rows(lambda: _client().table("book_orders").select("*")
                     .not_.in_("status", list(closed)).order("id"))


def pending_book_payments() -> dict:
    """{order_code: when its oldest undecided payment arrived}. Raises on failure."""
    rows = _all_rows(lambda: _client().table("book_payments")
                     .select("id,order_code,created_at").eq("status", "pending").order("id"))
    oldest: dict = {}
    for r in rows:
        oldest.setdefault(r.get("order_code"), r.get("created_at"))
    return oldest


def book_board_returns() -> list:
    """Every return/replacement. Raises on failure."""
    return _all_rows(lambda: _client().table("book_returns").select("*").order("id"))


def cancel_unpaid_book_order(order_code: str) -> bool:
    """Cancel an order no money has come in for. Raises on a failed read/write.

    Returns False, changing nothing, if the order has moved on. The status and
    amount are conditions of the UPDATE itself, so a payment that arrives
    between staff opening the board and tapping Cancel wins.
    """
    pending = (_client().table("book_payments").select("id")
               .eq("order_code", order_code).in_("status", ["pending", "verified"])
               .limit(1).execute().data)
    if pending:
        return False
    rows = (_client().table("book_orders")
            .update({"status": "cancelled",
                     "updated_at": datetime.now(timezone.utc).isoformat()})
            .eq("order_code", order_code)
            .in_("status", ["collecting", "awaiting_payment"])
            .eq("amount_paid", 0)
            .execute().data)
    return bool(rows)


def create_walk_in_order(order_code: str, name: str | None, phone: str | None,
                         address: str | None, items: dict,
                         books_total: float, courier: float, grand_total: float,
                         payment_mode: str, status: str,
                         commission: float = 0.0,
                         pradeep_commission: float = 0.0,
                         payment_collected_by: str = "oxygen",
                         delivery_method: str = "courier",
                         via_divya: bool = True,
                         source: str = "walk_in") -> dict:
    """Insert a manually-created book order (walk-in / in-store, or Divya-via-Anu).

    Returns the inserted row. `source` distinguishes 'walk_in' from 'divya'.
    `commission` is Divya's ₹50/Malayalam-book share; `pradeep_commission` is
    Pradeep sir's ₹50/Hindi-or-English-book share. `payment_collected_by` is
    'oxygen' | 'divya' | 'pending' and drives the settlement ledger.
    """
    # Hard rule (single source of truth: book_catalog.is_divya_phone): Divya's own
    # order is courier-free + commission-free — she pays the book cost alone and
    # earns no commission on herself. Every other order keeps courier + ₹50/book.
    from book_catalog import is_divya_phone
    if is_divya_phone(phone):
        courier = 0.0
        grand_total = books_total
        commission = 0.0
        pradeep_commission = 0.0
        via_divya = False
    now = datetime.now(timezone.utc).isoformat()
    row = {
        "order_code":   order_code,
        "phone":        phone or "",
        "name":         name,
        "items":        items,
        "books_total":  books_total,
        "courier":      courier,
        "grand_total":  grand_total,
        "address":      address,
        "contact_phone": phone,
        "status":       status,
        "payment_mode": payment_mode,
        "source":       source,
        "commission":          commission,
        "pradeep_commission":  pradeep_commission,
        "payment_collected_by": payment_collected_by,
        "delivery_method":      delivery_method,
        "via_divya":    via_divya,
        "confirmed_at": now,
    }
    if status == "delivered":
        row["delivered_at"] = now
    try:
        result = _client().table("book_orders").insert(row).execute()
        return result.data[0] if result.data else {}
    except Exception as exc:
        logger.error("create_walk_in_order error: %s", exc)
        return {}


# ── book returns / replacements (admin-only) ────────────────────────────────
# Statuses that keep a return in the active (not-yet-closed) working set.
RETURN_ACTIVE_STATUSES = ("requested", "item_received", "resolved")


def create_book_return(return_code: str, order_code: str, phone: str | None,
                       name: str | None, returned_items: dict,
                       reason: str | None, resolution: str = "replacement",
                       replacement_items: dict | None = None,
                       replacement_order_code: str | None = None,
                       price_delta: float = 0.0, inward_courier: float = 0.0,
                       outward_courier: float = 0.0,
                       settlement_direction: str = "none",
                       settlement_amount: float = 0.0,
                       settlement_mode: str | None = None,
                       settlement_note: str | None = None,
                       courier_borne_by: str = "customer",
                       condition: str | None = None, notes: str | None = None,
                       created_by: str | None = None) -> dict:
    """Insert a book_returns row. Returns the inserted row (or {} on failure).

    Money moves either way: `settlement_direction` is 'collect' (customer pays the
    store, e.g. pricier book + courier), 'refund' (store pays the customer), or
    'none'. `settlement_status` starts 'pending' when there is a non-zero amount to
    settle (staff still has to move the money over QR/UPI/Cash), else 'none'.
    `price_delta` / `inward_courier` / `outward_courier` keep the breakdown.
    """
    has_settlement = settlement_direction in ("collect", "refund") and float(settlement_amount or 0) > 0
    row = {
        "return_code":            return_code,
        "order_code":             order_code,
        "phone":                  phone or "",
        "name":                   name,
        "returned_items":         returned_items or {},
        "reason":                 reason,
        "condition":              condition,
        "resolution":             resolution,
        "replacement_items":      replacement_items,
        "replacement_order_code": replacement_order_code,
        "price_delta":            float(price_delta or 0.0),
        "inward_courier":         float(inward_courier or 0.0),
        "outward_courier":        float(outward_courier or 0.0),
        "settlement_direction":   settlement_direction if has_settlement else "none",
        "settlement_amount":      float(settlement_amount or 0.0) if has_settlement else 0.0,
        "settlement_mode":        settlement_mode if has_settlement else None,
        "settlement_status":      "pending" if has_settlement else "none",
        "settlement_note":        settlement_note,
        "courier_borne_by":       courier_borne_by,
        "status":                 "requested",
        "notes":                  notes,
        "created_by":             created_by,
    }
    try:
        result = _client().table("book_returns").insert(row).execute()
        return result.data[0] if result.data else {}
    except Exception as exc:
        logger.error("create_book_return error for %s: %s", return_code, exc)
        return {}


def get_book_return(return_code: str) -> dict:
    """Fetch a single return by code, or {}."""
    try:
        result = (
            _client().table("book_returns")
            .select("*")
            .eq("return_code", return_code)
            .limit(1)
            .execute()
        )
        return result.data[0] if result.data else {}
    except Exception as exc:
        logger.error("get_book_return error for %s: %s", return_code, exc)
        return {}


def list_book_returns(status: str | None = None, limit: int = 100) -> list:
    """List returns, newest first. Optionally filter by status."""
    try:
        q = _client().table("book_returns").select("*")
        if status:
            q = q.eq("status", status)
        return q.order("created_at", desc=True).limit(limit).execute().data or []
    except Exception as exc:
        logger.error("list_book_returns error: %s", exc)
        return []


def update_book_return(return_code: str, **fields) -> bool:
    """Patch fields on a return by code. Stamps updated_at."""
    if not fields:
        return False
    fields["updated_at"] = datetime.now(timezone.utc).isoformat()
    try:
        (_client().table("book_returns").update(fields)
         .eq("return_code", return_code).execute())
        return True
    except Exception as exc:
        logger.error("update_book_return error for %s: %s", return_code, exc)
        return False


def create_replacement_order(order_code: str, parent_order_code: str,
                             return_code: str, name: str | None,
                             phone: str | None, address: str | None, items: dict,
                             courier: float = 0.0, courier_borne_by: str = "store",
                             delivery_method: str = "courier") -> dict:
    """Insert a linked replacement (reship) book_orders row.

    A replacement is pure fulfilment — grand_total is always 0 and it carries no
    commission. Any money (pricier book, inward/outward courier) is settled on the
    book_returns row, not here. is_replacement=true keeps the reship out of the
    revenue + Divya commission ledgers while letting it ride the normal
    dispatch/deliver pipeline (status starts at 'confirmed'). `courier` is stored
    for the courier slip / reference only.
    """
    grand_total = 0.0
    now = datetime.now(timezone.utc).isoformat()
    row = {
        "order_code":           order_code,
        "phone":                phone or "",
        "name":                 name,
        "items":                items or {},
        "books_total":          0.0,
        "courier":              float(courier or 0.0),
        "grand_total":          grand_total,
        "address":              address,
        "contact_phone":        phone,
        "status":               "confirmed",
        "payment_mode":         "na",
        "source":               "replacement",
        "commission":           0.0,
        "pradeep_commission":   0.0,
        "payment_collected_by": "oxygen",
        "delivery_method":      delivery_method,
        "via_divya":            False,
        "is_replacement":       True,
        "parent_order_code":    parent_order_code,
        "return_code":          return_code,
        "confirmed_at":         now,
    }
    try:
        result = _client().table("book_orders").insert(row).execute()
        return result.data[0] if result.data else {}
    except Exception as exc:
        logger.error("create_replacement_order error for %s: %s", order_code, exc)
        return {}


# Statuses that count as a real (sold) order for the Divya commission ledger.
DIVYA_LEDGER_STATUSES = ("confirmed", "dispatched", "delivered")

# A teacher-forwarded order ships on the teacher's word, before any money is in,
# so it sits at 'awaiting_payment' while it is picked, packed and couriered.
# The books have left the shop, so it belongs on the settlement statement from
# the moment it is created — waiting for 'confirmed' would hide exactly the
# orders the statement exists to chase.
DIVYA_TRUST_STATUSES = ("awaiting_payment", "payment_review", "partially_paid")


def _referral_code_for(phone: str) -> str:
    """REF + last 4 of phone + 2 random uppercase letters.

    Mirrors review_manager._generate_referral_code so a code minted from the bot
    is indistinguishable from one minted after a 5-star review.
    tests/test_referral_on_demand.py asserts the two stay in step.
    """
    import random
    import string
    digits = "".join(c for c in phone if c.isdigit())
    tail = digits[-4:].zfill(4) if digits else "0000"
    return f"REF{tail}{''.join(random.choices(string.ascii_uppercase, k=2))}"


# The WhatsApp number a share link points at. api/index.py builds the same link
# for MY CREDITS, so it lives here once rather than in each caller.
REFERRAL_SHARE_NUMBER = "919495706405"


def referral_share_link(code: str) -> str:
    """The wa.me link a referrer sends to classmates. ref_CODE is what
    api/index._capture_referral_code() reads back off the greeting."""
    return f"https://wa.me/{REFERRAL_SHARE_NUMBER}?text=ref_{code}"


def get_referral_code(phone: str) -> str | None:
    """This phone's referral code, or None. Read-only -- never mints.

    Distinct from ensure_referral_code because callers need to tell a
    first-time arrival from a returning one, which ensure_ cannot report.
    """
    if not phone:
        return None
    rows = _client().table("referrers").select("code").eq("label", phone).execute()
    return rows.data[0]["code"] if rows.data else None


def recent_ad_click(phone: str, within_hours: int = 72) -> dict | None:
    """The most recent ad this phone arrived from, if it was recent.

    Meta attaches `referral` only to the FIRST message after the tap, so the
    second and third messages of an ad conversation carry nothing. Reading the
    row back is what lets the front door keep answering the ad rather than
    reverting to a generic menu on message two.
    """
    if not phone:
        return None
    since = (datetime.now(timezone.utc) - timedelta(hours=within_hours)).isoformat()
    rows = (_client().table("ad_clicks")
            .select("phone,source_id,headline,body,clicked_at")
            .eq("phone", phone).gte("clicked_at", since)
            .order("clicked_at", desc=True).limit(1).execute())
    return rows.data[0] if rows.data else None


def ad_welcome_already_sent(phone: str, since) -> bool:
    """Have we already answered this person since they tapped the ad?

    The ad welcome must fire on the FIRST message after a click and never
    again. Until now the guard was "do they hold a referral code", which only
    worked because the welcome minted one -- a welcome that mints nothing (the
    quote welcome) had no guard at all and would have re-sent itself on every
    unrecognised reply for 72 hours.

    This asks the question directly: an outbound row logged at or after the
    click means the welcome has been through here already. `record_ad_click`
    writes the click inside the same webhook turn that routes the message, and
    the reply is logged only on send, so on the first message there is nothing
    after the click and on every later one there is.

    Errs towards True -- a customer who is silently sent nothing is worse than
    one who misses a welcome and gets the ordinary menu instead, which is what
    they would have had anyway.
    """
    if not phone or not since:
        return True
    try:
        rows = (_client().table("conversation_log")
                .select("id")
                .eq("phone", phone).eq("direction", "outbound")
                .gte("created_at", str(since))
                .limit(1).execute())
        return bool(rows.data)
    except Exception as exc:
        logger.warning("ad welcome guard failed for %s: %s", phone, exc)
        return True


def ctwa_clid_for_phone(phone: str) -> dict | None:
    """The click id to credit a purchase by this customer to, or None.

    FIRST TOUCH, deliberately, matching _compute_ad_report: the ad that
    introduced someone earns the customer. Reads the denormalised columns
    v42 put on whatsapp_contacts so this is one indexed lookup on the
    payment path rather than a sort over ad_clicks.

    Returns {"ctwa_clid", "source_id", "first_ad_at"} or None when this
    customer never arrived from an ad -- which is most of them.
    """
    if not phone:
        return None
    rows = (_client().table("whatsapp_contacts")
            .select("first_ctwa_clid,first_ad_source_id,first_ad_at")
            .eq("phone", phone).limit(1).execute())
    data = getattr(rows, "data", None) or []
    if not data:
        return None
    clid = (data[0].get("first_ctwa_clid") or "").strip()
    if not clid:
        return None
    return {
        "ctwa_clid":   clid,
        "source_id":   data[0].get("first_ad_source_id") or "",
        "first_ad_at": data[0].get("first_ad_at"),
    }


def ad_conversion_exists(order_id: str) -> bool:
    """Has this order been SUCCESSFULLY reported to Meta? (SCHEMA v43)

    Razorpay fires the same payment.captured more than once, so the second
    delivery must not send a second event.

    Deliberately `ok = true` and not merely "a row exists": a failed attempt
    leaves a row too, and treating that as reported would let the first
    failure — a wrong dataset id, an expired token, Meta down for a minute —
    silently retire the conversion for good. The failed rows are a retry
    queue, so they must not be their own tombstone.
    """
    if not order_id:
        return False
    rows = (_client().table("ad_conversions")
            .select("id").eq("order_id", order_id).eq("ok", True)
            .limit(1).execute())
    return bool(getattr(rows, "data", None))


def record_ad_conversion(order_id: str, phone: str, ctwa_clid: str,
                         source_id: str = "", value_inr: float | None = None,
                         ok: bool = False, error: str = "",
                         fbtrace_id: str = "") -> None:
    """Record one Conversions API attempt -- including the ones that failed.

    The failures are the point. A boolean "sent" column would keep the
    successes and lose every conversion Meta never accepted, which is the same
    silence SCHEMA v42 exists to end. Raises on write failure so meta_capi can
    log it; it never lets that reach the customer's payment.
    """
    _client().table("ad_conversions").upsert({
        "order_id":   order_id,
        "phone":      phone,
        "ctwa_clid":  ctwa_clid,
        "source_id":  source_id or None,
        "value_inr":  value_inr,
        "ok":         bool(ok),
        "error":      error or None,
        "fbtrace_id": fbtrace_id or None,
    }, on_conflict="order_id").execute()


def ensure_referral_code(phone: str, platform: str = "whatsapp_selfserve") -> str | None:
    """This phone's referral code, minting one on the spot if they lack it.

    The "Print your Thesis for Rs.0" ad tells people to text MY CREDITS and get
    a share link "in 10 seconds". Until this existed the bot could only LOOK UP
    a code -- codes were created solely by the web account page and by
    review_manager after a 4-5 star review -- so everyone who followed the ad's
    instructions was told to go buy something first. That is why the referral
    tables held nothing but test rows while the campaign ran.

    Returns the code, or None if it could not be created (the caller alerts:
    a customer who asked for their link and silently got nothing is exactly the
    failure docs/FAIL_LOUD.md exists to stop).
    """
    if not phone:
        return None
    existing = get_referral_code(phone)
    if existing:
        return existing

    sb = _client()
    for _ in range(10):
        candidate = _referral_code_for(phone)
        if sb.table("referrers").select("code").eq("code", candidate).execute().data:
            continue          # collision on the 2-letter suffix; draw again
        sb.table("referrers").insert(
            {"code": candidate, "label": phone, "platform": platform}
        ).execute()
        logger.info("Minted referral code %s for %s (%s)", candidate, phone, platform)
        return candidate

    logger.error("Could not mint a unique referral code for %s after 10 attempts", phone)
    return None


# ── Ad attribution report (SCHEMA v42) ───────────────────────────────────────
# Statuses that mean a book order is real money, reused by the ad report.
AD_REPORT_SOLD_STATUSES = DIVYA_LEDGER_STATUSES


def _ad_parse(ts) -> "datetime | None":
    """Parse the three timestamp shapes this schema carries into aware UTC.

    ad_clicks.clicked_at and book_orders.created_at are timestamptz;
    jobs.received_at is an ISO string left over from SQLite and is sometimes
    naive. A naive value is read as UTC rather than dropped -- excluding a job
    would silently understate an ad, which is the error that matters here.
    """
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _compute_ad_report(clicks: list, jobs: list, book_orders: list,
                       referrers: list | None = None,
                       referral_credits: list | None = None) -> dict:
    """Aggregate ad clicks into per-ad revenue. Pure: no DB, no clock.

    ATTRIBUTION IS FIRST TOUCH, AND ONLY FORWARDS.
    A customer is credited to the FIRST ad they ever clicked, and only revenue
    dated at or after that click counts. Both halves matter:

      * First touch, because the ad that introduced someone earns the customer;
        crediting the most recent click would let a cheap remarketing ad harvest
        a customer an expensive prospecting ad actually won.
      * Only forwards, because a long-standing customer who happens to tap an ad
        would otherwise hand that ad their entire order history on day one and
        make a useless ad look like the best one we run.

    Revenue that predates the click is still returned as `pre_click_revenue`,
    per ad -- not added to any total, but visible, so a suspiciously quiet ad
    can be told apart from one whose audience were already customers.

    REFERRAL CHAIN, BECAUSE SOME ADS SELL A RECRUITER RATHER THAN A SALE
    The live campaign ("Print your Thesis for Rs.0") offers free printing in
    exchange for recruiting classmates. Its clicker is worth Rs.0 direct revenue
    BY DESIGN -- that is the offer -- and measuring only their own orders would
    score a perfectly working ad as a total failure. So when a clicker holds a
    referral code, the orders placed by people they referred are reported too,
    as `referred_orders` / `referred_revenue`, kept SEPARATE from direct revenue
    rather than blended: one is what the clicker spent, the other is what they
    brought in, and an ad can be good at one and useless at the other.
    """
    first: dict = {}          # phone -> (clicked_at, source_id)
    ads: dict = {}            # source_id -> accumulator

    for c in sorted(clicks, key=lambda r: str(r.get("clicked_at") or "")):
        phone = (c.get("phone") or "").strip()
        when = _ad_parse(c.get("clicked_at"))
        if not phone or when is None:
            continue
        sid = c.get("source_id") or "unknown"
        ad = ads.setdefault(sid, {
            "source_id": sid,
            "headline": c.get("headline"),
            "channel": c.get("channel") or "whatsapp",
            "clicks": 0, "customers": set(), "converted": set(),
            "print_jobs": 0, "print_revenue": 0.0,
            "book_orders": 0, "book_revenue": 0.0,
            "pre_click_revenue": 0.0,
            "referred_orders": 0, "referred_revenue": 0.0,
            "referral_credit_inr": 0.0, "direct_order_ids": set(),
            "first_click": None, "last_click": None,
        })
        ad["clicks"] += 1
        ad["customers"].add(phone)
        if ad["first_click"] is None:
            ad["first_click"] = when
        ad["last_click"] = when
        if phone not in first:
            first[phone] = (when, sid)

    def _credit(phone, when, amount, kind, order_id=""):
        """Add one order's money to whichever ad first brought `phone` in."""
        entry = first.get(phone)
        if entry is None or when is None or amount <= 0:
            return
        clicked_at, sid = entry
        ad = ads[sid]
        if when < clicked_at:
            ad["pre_click_revenue"] += amount
            return
        ad[f"{kind}_revenue"] += amount
        ad["print_jobs" if kind == "print" else "book_orders"] += 1
        ad["converted"].add(phone)
        if order_id:
            ad["direct_order_ids"].add(order_id)

    for j in jobs:
        _credit((j.get("sender") or "").strip(),
                _ad_parse(j.get("received_at")),
                float(j.get("amount_collected") or 0), "print",
                (j.get("job_id") or "").strip())

    for b in book_orders:
        if (b.get("status") or "") not in AD_REPORT_SOLD_STATUSES:
            continue
        _credit((b.get("phone") or "").strip(),
                _ad_parse(b.get("created_at")),
                float(b.get("grand_total") or 0), "book",
                (b.get("order_code") or "").strip())

    # ── referral chain ───────────────────────────────────────────────────────
    # referrers.label holds the owner's phone for a personal code (it also holds
    # a human label for manual campaign codes like "Haadi 10% Referral", which
    # simply never match a phone and are correctly ignored).
    code_owner: dict = {}
    for r in (referrers or []):
        label = (r.get("label") or "").strip()
        code = (r.get("code") or "").strip()
        if label and code and label in first:
            code_owner[code] = label

    # An order value keyed by the id referral_credits points at, so a referred
    # order counts for what it was worth and not for the Rs.20 credit we paid.
    order_value: dict = {}
    for j in jobs:
        jid = (j.get("job_id") or "").strip()
        if jid:
            order_value[jid] = float(j.get("amount_collected") or 0)
    for b in book_orders:
        oid = (b.get("order_code") or "").strip()
        if oid and (b.get("status") or "") in AD_REPORT_SOLD_STATUSES:
            order_value[oid] = float(b.get("grand_total") or 0)

    for rc in (referral_credits or []):
        owner = code_owner.get((rc.get("referrer_code") or "").strip())
        if not owner:
            continue
        ad = ads[first[owner][1]]
        oid = (rc.get("order_id") or "").strip()
        ad["referred_orders"] += 1
        ad["referral_credit_inr"] += float(rc.get("amount_inr") or 0)
        # If the referred customer clicked this same ad themselves, their order
        # is already in its direct revenue. Counting it again here would inflate
        # total_revenue for one order that was only ever paid once.
        if oid not in ad["direct_order_ids"]:
            ad["referred_revenue"] += order_value.get(oid, 0.0)

    out = []
    for ad in ads.values():
        revenue = round(ad["print_revenue"] + ad["book_revenue"], 2)
        customers = len(ad["customers"])
        out.append({
            "source_id": ad["source_id"],
            "headline": ad["headline"],
            "channel": ad["channel"],
            "clicks": ad["clicks"],
            "customers": customers,
            "converted": len(ad["converted"]),
            "print_jobs": ad["print_jobs"],
            "print_revenue": round(ad["print_revenue"], 2),
            "book_orders": ad["book_orders"],
            "book_revenue": round(ad["book_revenue"], 2),
            "revenue": revenue,
            "pre_click_revenue": round(ad["pre_click_revenue"], 2),
            # What one click has been worth so far. Compare against cost per
            # result in Ads Manager: Meta bills us, so spend is not in this DB
            # and this deliberately does not pretend to know it.
            "referred_orders": ad["referred_orders"],
            "referred_revenue": round(ad["referred_revenue"], 2),
            # What the Rs.20-per-classmate promise has cost against what it
            # brought in. Negative means the credits outran the orders.
            "referral_credit_inr": round(ad["referral_credit_inr"], 2),
            "total_revenue": round(revenue + ad["referred_revenue"], 2),
            "revenue_per_click": round(revenue / ad["clicks"], 2) if ad["clicks"] else 0.0,
            "first_click": ad["first_click"].isoformat() if ad["first_click"] else None,
            "last_click": ad["last_click"].isoformat() if ad["last_click"] else None,
        })
    out.sort(key=lambda a: (-a["revenue"], -a["clicks"], a["source_id"]))

    return {
        "ads": out,
        "totals": {
            "ads": len(out),
            "clicks": sum(a["clicks"] for a in out),
            "customers": len(first),
            "converted": sum(a["converted"] for a in out),
            "print_jobs": sum(a["print_jobs"] for a in out),
            "book_orders": sum(a["book_orders"] for a in out),
            "revenue": round(sum(a["revenue"] for a in out), 2),
            "referred_orders": sum(a["referred_orders"] for a in out),
            "referred_revenue": round(sum(a["referred_revenue"] for a in out), 2),
            "referral_credit_inr": round(sum(a["referral_credit_inr"] for a in out), 2),
            "total_revenue": round(sum(a["total_revenue"] for a in out), 2),
        },
    }


def _ad_conversion_summary(sb, since: str) -> dict:
    """What Meta was actually told in this window (SCHEMA v43).

    `failed` is the number that matters and the reason this is on the report at
    all: a conversion we could not send is revenue the campaign will never
    learn from, and it is invisible everywhere else. `last_error` saves the
    reader a trip to SQL to find out why.

    Degrades to zeroes rather than failing the whole report -- an ad report
    without the conversion line is still worth reading, and the table may not
    exist yet on a database that has not run the v43 migration.
    """
    summary = {"sent": 0, "failed": 0, "value_inr": 0.0,
               "last_error": None, "configured": False}
    try:
        from meta_capi import is_configured
        summary["configured"] = is_configured()
    except Exception as exc:
        # Leaves `configured` False, which reads on the console as "not set up"
        # — the safe way round, but say why so it is not mistaken for one.
        logger.warning("meta_capi config unreadable for the ad report: %s", exc)
    try:
        rows = (sb.table("ad_conversions")
                  .select("ok,value_inr,error,sent_at")
                  .gte("sent_at", since)
                  .order("sent_at", desc=True).execute().data or [])
    except Exception as exc:
        logger.warning("ad conversion summary unavailable: %s", exc)
        return summary

    for r in rows:
        if r.get("ok"):
            summary["sent"] += 1
            summary["value_inr"] += float(r.get("value_inr") or 0)
        else:
            summary["failed"] += 1
            if summary["last_error"] is None:
                summary["last_error"] = r.get("error")
    summary["value_inr"] = round(summary["value_inr"], 2)
    return summary


def ad_report(days: int = 90) -> dict:
    """Per-ad clicks and attributed revenue for the last `days` of ad clicks.

    Spend is NOT here: Meta bills us and never sends it to this database, so
    cost per order is a division the reader does against Ads Manager. Returning
    a made-up spend would be worse than returning none.
    """
    empty = {"ads": [], "totals": {"ads": 0, "clicks": 0, "customers": 0,
                                   "converted": 0, "print_jobs": 0,
                                   "book_orders": 0, "revenue": 0.0,
                                   "referred_orders": 0, "referred_revenue": 0.0,
                                   "referral_credit_inr": 0.0,
                                   "total_revenue": 0.0},
             # Same key on every path, so a console reading report["conversions"]
             # never has to guess whether it is missing or zero.
             "conversions": {"sent": 0, "failed": 0, "value_inr": 0.0,
                             "last_error": None, "configured": False},
             "window_days": days, "generated_at": None}
    try:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        sb = _client()
        clicks = (sb.table("ad_clicks")
                    .select("phone,channel,source_id,headline,clicked_at")
                    .gte("clicked_at", since)
                    .order("clicked_at").execute().data or [])
        if not clicks:
            return {**empty, "generated_at": datetime.now(timezone.utc).isoformat()}

        # Only the clickers' own rows: the customer set is tiny next to the
        # jobs table, so filter server-side rather than pulling every job.
        phones = sorted({(c.get("phone") or "").strip() for c in clicks if c.get("phone")})
        # in_() with an empty list builds `sender=in.()`, which PostgREST rejects.
        # Clicks with no phone are unattributable anyway, so there is nothing to
        # look up -- go straight to the aggregation with no orders.
        jobs, books, referrers, credits = [], [], [], []
        if phones:
            # job_id / order_code come along because the referral chain values a
            # referred order by what it was worth, not by the credit paid on it.
            jobs = (sb.table("jobs")
                      .select("job_id,sender,amount_collected,received_at")
                      .in_("sender", phones).execute().data or [])
            books = (sb.table("book_orders")
                       .select("order_code,phone,grand_total,status,created_at")
                       .in_("phone", phones).execute().data or [])

            # Referral codes owned by the people who clicked, then the credits
            # earned on those codes -- the "recruit your classmates" half of the
            # funnel, which is the entire point of the current campaign.
            referrers = (sb.table("referrers")
                           .select("code,label")
                           .in_("label", phones).execute().data or [])
            codes = [r["code"] for r in referrers if r.get("code")]
            if codes:
                credits = (sb.table("referral_credits")
                             .select("referrer_code,customer_phone,order_id,amount_inr")
                             .in_("referrer_code", codes).execute().data or [])

                # A referred order belongs to someone who never clicked the ad,
                # so its row is not in `jobs`/`books` above. Fetch those by id.
                order_ids = sorted({(c.get("order_id") or "").strip()
                                    for c in credits if c.get("order_id")})
                if order_ids:
                    jobs += (sb.table("jobs")
                               .select("job_id,sender,amount_collected,received_at")
                               .in_("job_id", order_ids).execute().data or [])
                    books += (sb.table("book_orders")
                                .select("order_code,phone,grand_total,status,created_at")
                                .in_("order_code", order_ids).execute().data or [])

        report = _compute_ad_report(clicks, jobs, books, referrers, credits)
        report["conversions"] = _ad_conversion_summary(sb, since)
        report["window_days"] = days
        report["generated_at"] = datetime.now(timezone.utc).isoformat()
        return report
    except Exception as exc:
        logger.error("ad_report error: %s", exc)
        return {**empty, "_error": str(exc)}


def divya_ledger(include_settled: bool = False,
                 date_from: str | None = None,
                 date_to: str | None = None) -> dict:
    """Aggregate the Divya teacher commission ledger.

    Counts only sold orders (status in DIVYA_LEDGER_STATUSES) attributed to
    Divya, optionally restricted to created_at in [date_from, date_to)
    (ISO-8601 strings — used for daily/weekly/monthly summaries). Returns
    headline totals, the full `orders` list for the period (for CSV/PDF export),
    and the `unsettled` subset tagged with who owes whom:
        * payment_collected_by == 'oxygen'  -> Oxygen owes Divya the commission.
        * payment_collected_by == 'divya'   -> Divya owes Oxygen
          (grand_total - commission).
        * payment_collected_by == 'pending' -> the customer was asked to pay and
          has not, or not in full. The books shipped on Divya's word, so the
          shortfall is recovered from her commission: her entry is
          `commission - outstanding`, and flips to "she owes" once the
          shortfall passes what she earned on it.
    `net` > 0 means Divya pays Oxygen; < 0 means Oxygen pays Divya.
    """
    empty = {"total_orders": 0, "total_books": 0, "total_commission": 0.0,
             "oxygen_owes_divya": 0.0, "divya_owes_oxygen": 0.0, "net": 0.0,
             "books_taken": 0, "books_cost": 0.0,
             "total_billed": 0.0, "total_paid": 0.0, "total_outstanding": 0.0,
             "recovered_from_commission": 0.0, "unpaid_orders": 0,
             "orders": [], "unsettled": []}
    from book_catalog import is_divya_phone
    try:
        q = (
            _client().table("book_orders")
            .select("order_code,name,phone,items,grand_total,commission,"
                    "payment_collected_by,delivery_method,divya_settled,status,"
                    "created_at,via_divya,is_replacement,source")
            .in_("status", list(DIVYA_LEDGER_STATUSES) + list(DIVYA_TRUST_STATUSES))
        )
        if date_from:
            q = q.gte("created_at", date_from)
        if date_to:
            q = q.lt("created_at", date_to)
        rows = q.order("created_at", desc=True).execute().data or []
    except Exception as exc:
        logger.error("divya_ledger error: %s", exc)
        return empty

    # A trust status only belongs here for a teacher-forwarded order. Every
    # other stream sits at 'awaiting_payment' before it has sold anything, and
    # counting those would add carts to the teacher's book count.
    rows = [r for r in rows
            if (r.get("status") or "") not in DIVYA_TRUST_STATUSES
            or (r.get("source") or "") == "divya"]

    # What has actually arrived against each order. Raises rather than
    # defaulting to zero: see book_amounts_paid.
    paid_by_code = book_amounts_paid([r.get("order_code") for r in rows])

    total_books = total_commission = 0
    oxygen_owes = divya_owes = 0.0
    books_taken = 0
    books_cost = 0.0
    total_orders = 0
    total_billed = total_paid = total_outstanding = 0.0
    recovered = 0.0
    unpaid_orders = 0
    orders, unsettled = [], []
    for r in rows:
        # Free/goodwill reships carry no revenue or commission — never a ledger entry.
        if r.get("is_replacement"):
            continue
        gt = float(r.get("grand_total") or 0)
        items = r.get("items") or {}
        books = sum(int(v) for k, v in items.items()
                    if k in ("aksharathelicham", "malayalam", "hindi", "english") and v)
        settled = bool(r.get("divya_settled"))

        # Divya's own order (via_divya forced False by the self-order exemption
        # — courier-free, commission-free): she took the physical books herself
        # and owes Oxygen their cost. Kept as its own settle-able entry (S10-10)
        # rather than folded into the commission totals below, which would
        # otherwise silently omit what she owes for her own copies.
        if not r.get("via_divya", True) and is_divya_phone(r.get("phone")):
            books_taken += books
            books_cost += gt
            entry = {
                "order_code":   r.get("order_code"),
                "name":         r.get("name"),
                "books":        books,
                "grand_total":  gt,
                "commission":   0.0,
                "collected_by": "divya_own_use",
                "direction":    "divya_owes_oxygen",
                "amount":       gt,
                "settled":      settled,
                "created_at":   r.get("created_at"),
            }
            orders.append(entry)
            if settled and not include_settled:
                continue
            divya_owes += gt
            unsettled.append(entry)
            continue

        comm = float(r.get("commission") or 0)
        total_orders += 1
        total_books += books
        total_commission += comm
        collected = r.get("payment_collected_by") or "oxygen"
        amount_paid = float(paid_by_code.get(r.get("order_code"), 0.0))
        outstanding = 0.0
        total_billed += gt
        if collected == "divya":
            # She holds the customer's cash: she owes it less her commission.
            amount, direction = gt - comm, "divya_owes_oxygen"
            total_paid += gt
        elif collected == "pending":
            # Nobody has collected. The books went out on her word, so the
            # shortfall comes off what she earned; a shortfall larger than her
            # commission leaves her owing the difference.
            outstanding = max(0.0, gt - amount_paid)
            total_paid += amount_paid
            total_outstanding += outstanding
            if outstanding:
                unpaid_orders += 1
            recovered += min(comm, outstanding)
            net_amount = comm - outstanding
            if net_amount >= 0:
                amount, direction = net_amount, "oxygen_owes_divya"
            else:
                amount, direction = -net_amount, "divya_owes_oxygen"
        else:  # 'oxygen' — the shop took the money
            amount, direction = comm, "oxygen_owes_divya"
            total_paid += gt
        entry = {
            "order_code":   r.get("order_code"),
            "name":         r.get("name"),
            "books":        books,
            "grand_total":  gt,
            "commission":   comm,
            "paid":         amount_paid if collected == "pending" else gt,
            "outstanding":  outstanding,
            "collected_by": collected,
            "direction":    direction,
            "amount":       amount,
            "settled":      settled,
            "created_at":   r.get("created_at"),
        }
        orders.append(entry)
        if settled and not include_settled:
            continue
        if direction == "divya_owes_oxygen":
            divya_owes += amount
        else:
            oxygen_owes += amount
        unsettled.append(entry)
    return {
        "total_orders":      total_orders,
        "total_books":       total_books,
        "total_commission":  float(total_commission),
        "oxygen_owes_divya": oxygen_owes,
        "divya_owes_oxygen": divya_owes,
        "net":               divya_owes - oxygen_owes,
        "books_taken":       books_taken,
        "books_cost":        float(books_cost),
        # The money side of the same orders, so the statement can show how the
        # commission figure was arrived at instead of just asserting it.
        "total_billed":       round(total_billed, 2),
        "total_paid":         round(total_paid, 2),
        "total_outstanding":  round(total_outstanding, 2),
        "recovered_from_commission": round(recovered, 2),
        "unpaid_orders":      unpaid_orders,
        "orders":            orders,
        "unsettled":         unsettled,
    }


def pradeep_ledger(date_from: str | None = None,
                   date_to: str | None = None) -> dict:
    """Aggregate Pradeep sir's commission ledger (₹50 per Hindi/English book sold).

    Mirrors divya_ledger structure. `commission` here means pradeep_commission.
    Settlement direction: payment_collected_by='divya' → Divya owes Pradeep;
    'oxygen'/'pending' → Oxygen owes Pradeep.
    """
    empty = {"total_orders": 0, "total_books": 0, "total_commission": 0.0,
             "oxygen_owes_pradeep": 0.0, "divya_owes_pradeep": 0.0, "net": 0.0,
             "orders": []}
    try:
        q = (
            _client().table("book_orders")
            .select("order_code,name,items,grand_total,pradeep_commission,"
                    "payment_collected_by,status,created_at")
            .eq("via_divya", True)
            .in_("status", list(DIVYA_LEDGER_STATUSES))
            .gt("pradeep_commission", 0)
        )
        if date_from:
            q = q.gte("created_at", date_from)
        if date_to:
            q = q.lt("created_at", date_to)
        rows = q.order("created_at", desc=True).execute().data or []
    except Exception as exc:
        logger.error("pradeep_ledger error: %s", exc)
        return empty

    total_books = total_commission = 0
    oxygen_owes = divya_owes = 0.0
    orders = []
    for r in rows:
        comm = float(r.get("pradeep_commission") or 0)
        gt = float(r.get("grand_total") or 0)
        items = r.get("items") or {}
        books = int(items.get("hindi") or 0) + int(items.get("english") or 0)
        total_books += books
        total_commission += comm
        collected = r.get("payment_collected_by") or "oxygen"
        if collected == "divya":
            amount, direction = comm, "divya_owes_pradeep"
            divya_owes += amount
        else:
            amount, direction = comm, "oxygen_owes_pradeep"
            oxygen_owes += amount
        orders.append({
            "order_code":   r.get("order_code"),
            "name":         r.get("name"),
            "books":        books,
            "grand_total":  gt,
            "commission":   comm,
            "collected_by": collected,
            "direction":    direction,
            "amount":       amount,
            "created_at":   r.get("created_at"),
        })
    return {
        "total_orders":        len(rows),
        "total_books":         total_books,
        "total_commission":    float(total_commission),
        "oxygen_owes_pradeep": oxygen_owes,
        "divya_owes_pradeep":  divya_owes,
        "net":                 divya_owes - oxygen_owes,
        "orders":              orders,
    }


def mark_divya_settled(order_code: str, settled: bool = True) -> None:
    """Mark (or unmark) a Divya order's commission as reconciled. Silent on error."""
    now = datetime.now(timezone.utc).isoformat()
    fields = {
        "divya_settled":    settled,
        "divya_settled_at": now if settled else None,
        "updated_at":       now,
    }
    try:
        _client().table("book_orders").update(fields).eq("order_code", order_code).execute()
    except Exception as exc:
        logger.error("mark_divya_settled error for %s: %s", order_code, exc)


def log_llm_cost(engine: str, model: str, input_tokens: int, output_tokens: int,
                 cost_usd: float, cost_inr: float, elapsed_ms: int | None = None,
                 error: str | None = None) -> None:
    """Record one Claude API call's cost into pb_api_calls telemetry. Best-effort.

    Reuses the existing pb_api_calls table so spend is queryable, e.g.:
        select count(*), sum(cost_inr) from pb_api_calls where engine = 'anu_parser';
    """
    import uuid
    try:
        _client().table("pb_api_calls").insert({
            "job_token":     str(uuid.uuid4()),
            "engine":        engine,
            "model":         model,
            "input_tokens":  int(input_tokens or 0),
            "output_tokens": int(output_tokens or 0),
            "cost_usd":      round(float(cost_usd or 0), 6),
            "cost_inr":      round(float(cost_inr or 0), 4),
            "elapsed_ms":    elapsed_ms,
            "error":         error,
        }).execute()
    except Exception as exc:
        logger.warning("log_llm_cost failed (best-effort): %s", exc)


def find_abandoned_book_carts(idle_hours: int = 2, window_hours: int = 24,
                              limit: int = 100) -> list:
    """Return open book carts that have gone quiet but are still messageable.

    A cart qualifies when its status is still open (collecting / awaiting_payment),
    it hasn't been touched for `idle_hours`, its last activity is within
    `window_hours` (so a free-form WhatsApp message is still allowed by Meta's
    24-hour rule), and it hasn't already been reminded.
    """
    try:
        now        = datetime.now(timezone.utc)
        idle_cut   = (now - timedelta(hours=idle_hours)).isoformat()
        window_cut = (now - timedelta(hours=window_hours)).isoformat()
        rows = (
            _client().table("book_orders")
            .select("order_code,phone,name,items,status,updated_at,source")
            .in_("status", ["collecting", "awaiting_payment"])
            .is_("abandoned_reminder_at", "null")
            .lt("updated_at", idle_cut)
            .gt("updated_at", window_cut)
            .order("updated_at", desc=True)
            .limit(limit)
            .execute()
            .data
            or []
        )
        return [r for r in rows if r.get("source") != "website"]
    except Exception as exc:
        logger.error("find_abandoned_book_carts error: %s", exc)
        return []


def find_stale_payment_reviews(idle_minutes: int = 30, cooldown_hours: int = 3,
                               limit: int = 100) -> list:
    """Return payment_review orders Anu hasn't actioned that are due a reminder.

    Qualifies when status='payment_review', the order has been idle at least
    `idle_minutes` (giving the original prompt time to be tapped), and it was
    either never reminded or last reminded over `cooldown_hours` ago. Unlike
    find_abandoned_book_carts this is NOT window-guarded on the order's age — the
    recipient is Anu (the verifier), whose 24h window is independent of the
    order; she re-engages daily, so a reminder that can't send simply retries
    next sweep.
    """
    try:
        now          = datetime.now(timezone.utc)
        idle_cut     = (now - timedelta(minutes=idle_minutes)).isoformat()
        cooldown_cut = (now - timedelta(hours=cooldown_hours)).isoformat()
        rows = (
            _client().table("book_orders")
            .select("order_code,phone,name,address,items,status,"
                    "payment_proof_url,verifier_reminder_at,updated_at,source")
            .eq("status", "payment_review")
            .lt("updated_at", idle_cut)
            .or_(f"verifier_reminder_at.is.null,verifier_reminder_at.lt.{cooldown_cut}")
            .order("updated_at", desc=False)
            .limit(limit)
            .execute()
            .data
            or []
        )
        # Web orders are checked in admin; the WhatsApp "Full" tap would be wrong.
        return [r for r in rows if r.get("source") != "website"]
    except Exception as exc:
        logger.error("find_stale_payment_reviews error: %s", exc)
        return []


def mark_verifier_reminded(order_code: str) -> None:
    """Stamp verifier_reminder_at=now (without bumping updated_at). Silent on error."""
    try:
        _client().table("book_orders").update(
            {"verifier_reminder_at": datetime.now(timezone.utc).isoformat()}
        ).eq("order_code", order_code).execute()
    except Exception as exc:
        logger.error("mark_verifier_reminded error for %s: %s", order_code, exc)


def find_dispatched_by_tracking(ref: str) -> dict:
    """A dispatched order whose tracking_no matches the DTDC reference `ref`, or {}."""
    if not ref:
        return {}
    try:
        rows = (
            _client().table("book_orders").select("*")
            .eq("status", "dispatched").eq("tracking_no", ref)
            .limit(1).execute().data or []
        )
        return rows[0] if rows else {}
    except Exception as exc:
        logger.error("find_dispatched_by_tracking error for %s: %s", ref, exc)
        return {}


def mark_book_delivered(order_code: str) -> bool:
    """Flip an order to delivered + stamp delivered_at. Returns True on success."""
    return update_book_order(
        order_code, status="delivered",
        delivered_at=datetime.now(timezone.utc).isoformat())


def latest_delivered_order(phone: str) -> dict:
    """Most-recently delivered order for a phone (matched on last 10 digits), or {}."""
    digits = "".join(c for c in (phone or "") if c.isdigit())
    if not digits:
        return {}
    try:
        rows = (
            _client().table("book_orders").select("*")
            .eq("status", "delivered")
            .order("delivered_at", desc=True).limit(20).execute().data or []
        )
        for r in rows:
            rp = "".join(c for c in (r.get("phone") or "") if c.isdigit())
            if rp[-10:] == digits[-10:]:
                return r
        return {}
    except Exception as exc:
        logger.error("latest_delivered_order error for %s: %s", phone, exc)
        return {}


def save_book_feedback(order_code: str, phone: str,
                       rating: int | None = None, comment: str | None = None) -> dict:
    """Upsert one book_feedback row per order_code (rating first, comment may follow)."""
    try:
        existing = (
            _client().table("book_feedback").select("order_code")
            .eq("order_code", order_code).limit(1).execute().data or []
        )
        fields: dict = {"order_code": order_code, "phone": phone}
        if rating is not None:
            fields["rating"] = rating
        if comment is not None:
            fields["comment"] = comment
        if existing:
            _client().table("book_feedback").update(fields).eq("order_code", order_code).execute()
        else:
            _client().table("book_feedback").insert(fields).execute()
        return fields
    except Exception as exc:
        logger.error("save_book_feedback error for %s: %s", order_code, exc)
        return {}


def mark_abandoned_reminded(order_code: str) -> None:
    """Stamp abandoned_reminder_at=now (without bumping updated_at). Silent on error."""
    try:
        _client().table("book_orders").update(
            {"abandoned_reminder_at": datetime.now(timezone.utc).isoformat()}
        ).eq("order_code", order_code).execute()
    except Exception as exc:
        logger.warning("mark_abandoned_reminded error for %s: %s", order_code, exc)


def upload_book_payment_proof(order_code: str, content: bytes, mime_type: str) -> str:
    """Upload a payment screenshot to storage. Returns its public URL, or ''."""
    ext = ".jpg"
    if "png" in (mime_type or ""):
        ext = ".png"
    ts   = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    path = f"{BOOK_PROOF_PREFIX}/{order_code}_{ts}{ext}"
    try:
        _client().storage.from_(INCOMING_BUCKET).upload(
            path=path,
            file=content,
            file_options={"content-type": mime_type or "image/jpeg", "upsert": "true"},
        )
        return _client().storage.from_(INCOMING_BUCKET).get_public_url(path)
    except Exception as exc:
        logger.error("upload_book_payment_proof error for %s: %s", order_code, exc)
        return ""


# ── book part-payment ledger (book_payments) ──────────────────────────────────

def add_book_payment(order_code: str, proof_url: str | None) -> dict:
    """Insert a pending payment row (one screenshot). Returns the row, or {}."""
    try:
        result = (
            _client().table("book_payments")
            .insert({"order_code": order_code, "proof_url": proof_url,
                     "status": "pending"})
            .execute()
        )
        return result.data[0] if result.data else {}
    except Exception as exc:
        logger.error("add_book_payment error for %s: %s", order_code, exc)
        return {}


def get_book_payment(payment_id) -> dict:
    """Fetch a single payment row by id, or {}."""
    try:
        result = (
            _client().table("book_payments").select("*")
            .eq("id", payment_id).limit(1).execute()
        )
        return result.data[0] if result.data else {}
    except Exception as exc:
        logger.error("get_book_payment error for %s: %s", payment_id, exc)
        return {}


def get_book_payments(order_code: str) -> list:
    """All payment rows for an order, oldest first."""
    try:
        result = (
            _client().table("book_payments").select("*")
            .eq("order_code", order_code).order("created_at").execute()
        )
        return result.data or []
    except Exception as exc:
        logger.error("get_book_payments error for %s: %s", order_code, exc)
        return []


def verify_book_payment(payment_id, amount: float) -> dict:
    """Mark a payment verified with the given amount. Returns the updated row."""
    from datetime import datetime, timezone
    try:
        _client().table("book_payments").update({
            "status": "verified", "amount": amount,
            "verified_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", payment_id).execute()
        return get_book_payment(payment_id)
    except Exception as exc:
        logger.error("verify_book_payment error for %s: %s", payment_id, exc)
        return {}


def reject_book_payment(payment_id) -> bool:
    """Mark a payment rejected (screenshot not a valid/received payment)."""
    from datetime import datetime, timezone
    try:
        _client().table("book_payments").update({
            "status": "rejected",
            "verified_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", payment_id).execute()
        return True
    except Exception as exc:
        logger.error("reject_book_payment error for %s: %s", payment_id, exc)
        return False


def book_amount_paid(order_code: str) -> float:
    """Sum of VERIFIED payments for an order (the running paid total)."""
    try:
        result = (
            _client().table("book_payments").select("amount")
            .eq("order_code", order_code).eq("status", "verified").execute()
        )
        return float(sum((row.get("amount") or 0) for row in (result.data or [])))
    except Exception as exc:
        logger.error("book_amount_paid error for %s: %s", order_code, exc)
        return 0.0


def book_amounts_paid(order_codes) -> dict:
    """{order_code: verified total} for many orders in one query.

    The settlement statement needs the paid total for every order in a period.
    One call per order turned a 60-order month into 60 round trips, which on a
    Vercel cold start is slower than the function is allowed to live.

    Raises on a failed read. A statement is money: a zero that really means
    "the query failed" would dock the teacher for payments that did arrive.
    """
    codes = [c for c in (order_codes or []) if c]
    if not codes:
        return {}
    paid: dict[str, float] = {c: 0.0 for c in codes}
    # PostgREST caps the rows it returns and does not say it truncated, so page.
    for start in range(0, len(codes), 200):
        chunk = codes[start:start + 200]
        rows = _all_rows(lambda: (
            _client().table("book_payments").select("order_code,amount")
            .in_("order_code", chunk).eq("status", "verified")
            .order("id")          # unique: a non-unique sort can skip a page
        ))
        for row in rows:
            code = row.get("order_code")
            if code in paid:
                paid[code] += float(row.get("amount") or 0)
    return paid


# ── payment_captures: what was read from screenshots and messages ─────────────
# Schema: SCHEMA_v47_payment_captures.sql

def add_payment_capture(row: dict) -> dict:
    """Insert one capture. Returns the row, or {} on error."""
    try:
        res = _client().table("payment_captures").insert(row).execute()
        return res.data[0] if res.data else {}
    except Exception as exc:
        logger.error("add_payment_capture error: %s", exc)
        return {}


def update_payment_capture(capture_id, **fields) -> bool:
    try:
        _client().table("payment_captures").update(fields).eq("id", capture_id).execute()
        return True
    except Exception as exc:
        logger.error("update_payment_capture error for %s: %s", capture_id, exc)
        return False


def claim_payment_capture(capture_id, from_states: tuple, to_state: str) -> bool:
    """Move a capture on, only if it is still in one of `from_states`. False means
    somebody already dealt with it (or the write failed), so do nothing more."""
    try:
        res = (_client().table("payment_captures").update({"state": to_state})
               .eq("id", capture_id).in_("state", list(from_states)).execute())
        return bool(res.data)
    except Exception as exc:
        logger.error("claim_payment_capture error for %s: %s", capture_id, exc)
        return False


def get_payment_capture(capture_id) -> dict:
    try:
        res = (_client().table("payment_captures").select("*")
               .eq("id", capture_id).limit(1).execute())
        return res.data[0] if res.data else {}
    except Exception as exc:
        logger.error("get_payment_capture error for %s: %s", capture_id, exc)
        return {}


def find_captures_by_txn(txns: list[str]) -> list:
    """Captures carrying any of these transaction numbers, oldest first. Raises on
    a failed read: [] has to mean "not used before", not "could not check"."""
    vals = ",".join(re.sub(r"[^A-Za-z0-9]", "", t) for t in txns)
    res = (_client().table("payment_captures").select("*")
           .or_(f"utr.in.({vals}),app_txn_id.in.({vals})")
           .neq("state", "dismissed").order("id").execute())
    return res.data or []


def captures_for_payments(payment_ids: list) -> dict:
    """{book_payments.id: [captures]}. Raises on a failed read."""
    if not payment_ids:
        return {}
    res = (_client().table("payment_captures").select("*")
           .in_("payment_id", payment_ids).order("id").execute())
    out: dict = {}
    for c in res.data or []:
        out.setdefault(c["payment_id"], []).append(c)
    return out


def unmatched_payment_captures(limit: int = 100) -> list:
    """Payments no order has been found for, newest first. Raises on a failed read."""
    res = (_client().table("payment_captures").select("*")
           .eq("state", "unmatched").order("id", desc=True).limit(limit).execute())
    return res.data or []


def payable_book_orders(limit: int = 100) -> list:
    """Orders with money still owed, newest first. Raises on a failed read.

    Includes teacher-forwarded orders that have already shipped and still owe:
    those go out on Divya's word before payment (DIVYA_TRUST_STATUSES), so a
    customer paying late is paying against a dispatched or delivered parcel. Left
    out, their payment matches no order, and the balance is recovered from her
    commission for money that did arrive.
    """
    res = (_client().table("book_orders").select("*")
           .in_("status", ["awaiting_payment", "payment_review", "partially_paid"])
           .order("created_at", desc=True).limit(limit).execute())
    orders = res.data or []
    shipped = (_client().table("book_orders").select("*")
               .eq("source", "divya").in_("status", ["dispatched", "delivered"])
               .order("created_at", desc=True).limit(limit).execute()).data or []
    paid = book_amounts_paid([o.get("order_code") for o in shipped])
    orders += [o for o in shipped
               if float(o.get("grand_total") or 0) - paid.get(o.get("order_code"), 0.0) > 0.01]
    orders.sort(key=lambda o: str(o.get("created_at") or ""), reverse=True)
    return orders[:limit]


def book_orders_by_phone_tail(tail: str) -> list:
    """Orders whose WhatsApp or contact number ends in these 10 digits."""
    if not re.fullmatch(r"\d{10}", tail or ""):
        return []
    res = (_client().table("book_orders").select("*")
           .or_(f"phone.like.*{tail},contact_phone.like.*{tail}")
           .order("created_at", desc=True).limit(20).execute())
    return res.data or []


# ── notes marketplace ─────────────────────────────────────────────────────────
# Schema: SCHEMA_v28_notes_marketplace.sql
# Storage: private "notes" bucket (PDFs) + public INCOMING_BUCKET notes-preview/ (PNGs)

NOTES_BUCKET: str = "notes"

# Pricing constants — use these everywhere; never hardcode the values.
NOTE_PRINT_PRICE_PAISE: int = 100    # ₹1.00 per page = 100 paise
NOTE_CREDIT_PAISE_PER_PAGE: int = 10  # 10% of ₹1 = ₹0.10 = 10 paise per page printed


def create_note(
    note_code: str,
    title: str,
    category: str,
    subject: str,
    page_count: int,
    uploader_phone: str | None = None,
    uploader_email: str | None = None,
    storage_path: str | None = None,
    attests: bool = True,
) -> dict:
    """Insert a new note row with status='pending'. Returns inserted dict or {}.

    Either uploader_phone (WhatsApp auth) or uploader_email (Google/email auth)
    must be provided — the DB CHECK constraint enforces this.
    """
    row: dict = {
        "note_code": note_code,
        "title": title,
        "category": category,
        "subject": subject,
        "page_count": page_count,
        "storage_path": storage_path,
        "uploader_attests": attests,
        "status": "pending",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if uploader_phone:
        row["uploader_phone"] = uploader_phone
    if uploader_email:
        row["uploader_email"] = uploader_email
    try:
        _client().table("notes").insert(row).execute()
        return row
    except Exception as exc:
        logger.error("create_note error %s: %s", note_code, exc)
        return {}


def get_note(note_code: str) -> dict:
    """Fetch a single note row by code. Returns {} if not found."""
    try:
        result = _client().table("notes").select("*").eq("note_code", note_code).execute()
        return result.data[0] if result.data else {}
    except Exception as exc:
        logger.error("get_note error %s: %s", note_code, exc)
        return {}


def list_notes(
    category: str | None = None,
    status: str = "approved",
    limit: int = 50,
) -> list:
    """List notes ordered by print_count desc. Optionally filter by category."""
    try:
        q = _client().table("notes").select("*").eq("status", status)
        if category:
            q = q.eq("category", category)
        result = q.order("print_count", desc=True).limit(limit).execute()
        return result.data or []
    except Exception as exc:
        logger.error("list_notes error: %s", exc)
        return []


def update_note(note_code: str, **fields) -> bool:
    """Update arbitrary fields on a note row."""
    fields["updated_at"] = datetime.now(timezone.utc).isoformat()
    try:
        _client().table("notes").update(fields).eq("note_code", note_code).execute()
        return True
    except Exception as exc:
        logger.error("update_note error %s: %s", note_code, exc)
        return False


def publish_note(note_code: str) -> bool:
    """Approve a note (admin action)."""
    return update_note(note_code, status="approved")


def reject_note(note_code: str, reason: str) -> bool:
    """Reject a note with a reason (admin action)."""
    return update_note(note_code, status="rejected", reject_reason=reason)


def upload_note_pdf(note_code: str, content: bytes) -> str:
    """Upload PDF to the private notes bucket. Returns storage path (not a URL)."""
    path = f"notes/{note_code}.pdf"
    try:
        _client().storage.from_(NOTES_BUCKET).upload(
            path=path,
            file=content,
            file_options={"content-type": "application/pdf", "upsert": "true"},
        )
        return path
    except Exception as exc:
        logger.error("upload_note_pdf error %s: %s", note_code, exc)
        return ""


def note_signed_url(storage_path: str, ttl: int = 3600) -> str:
    """Return a short-lived signed download URL for a private notes PDF."""
    try:
        result = _client().storage.from_(NOTES_BUCKET).create_signed_url(storage_path, ttl)
        return result.get("signedURL") or result.get("signed_url") or ""
    except Exception as exc:
        logger.error("note_signed_url error %s: %s", storage_path, exc)
        return ""


def pending_notes_queue(limit: int = 50) -> list:
    """All pending notes ordered by submission time — for admin moderation."""
    try:
        result = (
            _client().table("notes")
            .select("*")
            .eq("status", "pending")
            .order("created_at")
            .limit(limit)
            .execute()
        )
        return result.data or []
    except Exception as exc:
        logger.error("pending_notes_queue error: %s", exc)
        return []


# ── credit wallet ─────────────────────────────────────────────────────────────

def wallet_balance(phone: str) -> int:
    """Return wallet balance in paise. Returns 0 if no wallet row exists."""
    try:
        result = (
            _client().table("credit_wallet")
            .select("balance_paise")
            .eq("phone", phone)
            .execute()
        )
        return result.data[0]["balance_paise"] if result.data else 0
    except Exception as exc:
        logger.error("wallet_balance error %s: %s", phone, exc)
        return 0


def wallet_add_credit(
    note_code: str,
    uploader_phone: str,
    print_job_id: str,
    pages: int,
    credit_paise: int,
) -> bool:
    """Credit the uploader's wallet after a notes print payment is confirmed.

    The caller (payment webhook) must gate this with _mark_webhook_processed
    to ensure it fires exactly once per payment event.
    """
    try:
        _client().table("note_credits").insert({
            "note_code": note_code,
            "uploader_phone": uploader_phone,
            "print_job_id": print_job_id,
            "pages_printed": pages,
            "credit_paise": credit_paise,
            "note": "print_commission",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
        existing = wallet_balance(uploader_phone)
        _client().table("credit_wallet").upsert(
            {
                "phone": uploader_phone,
                "balance_paise": existing + credit_paise,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            on_conflict="phone",
        ).execute()
        return True
    except Exception as exc:
        logger.error("wallet_add_credit error %s: %s", uploader_phone, exc)
        return False


def wallet_redeem(phone: str, paise: int) -> bool:
    """Deduct `paise` from wallet. Returns False if insufficient balance.

    Uses an optimistic-lock conditional update to prevent double-spend.
    DB-level CHECK (balance_paise >= 0) is the final backstop.
    """
    try:
        result = (
            _client().table("credit_wallet")
            .select("balance_paise")
            .eq("phone", phone)
            .execute()
        )
        if not result.data:
            return False
        current = result.data[0]["balance_paise"]
        if current < paise:
            return False
        update_result = (
            _client().table("credit_wallet")
            .update({
                "balance_paise": current - paise,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            })
            .eq("phone", phone)
            .eq("balance_paise", current)   # optimistic lock
            .execute()
        )
        if not update_result.data:
            logger.warning("wallet_redeem race condition for %s — caller should retry", phone)
            return False
        _client().table("note_credits").insert({
            "note_code": None,
            "uploader_phone": phone,
            "print_job_id": None,
            "pages_printed": 0,
            "credit_paise": -paise,
            "note": "redemption",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
        return True
    except Exception as exc:
        logger.error("wallet_redeem error %s: %s", phone, exc)
        return False


# ── WhatsApp OTP sessions ─────────────────────────────────────────────────────

def create_otp_session(phone: str, request_token: str) -> bool:
    """Create a pending OTP session. Returns True on success."""
    try:
        _client().table("otp_sessions").insert({
            "phone": phone,
            "request_token": request_token,
            "status": "pending",
        }).execute()
        return True
    except Exception as exc:
        logger.error("create_otp_session error %s: %s", phone, exc)
        return False


def get_otp_session(request_token: str) -> dict:
    """Look up an OTP session by request_token."""
    try:
        result = (
            _client().table("otp_sessions")
            .select("*")
            .eq("request_token", request_token)
            .execute()
        )
        return result.data[0] if result.data else {}
    except Exception as exc:
        logger.error("get_otp_session error %s: %s", request_token, exc)
        return {}


def set_otp_code(request_token: str, otp_code: str) -> bool:
    """Set the OTP code on a pending session (called by bot after user messages)."""
    try:
        _client().table("otp_sessions").update({
            "otp_code": otp_code,
            "status": "sent",
        }).eq("request_token", request_token).eq("status", "pending").execute()
        return True
    except Exception as exc:
        logger.error("set_otp_code error %s: %s", request_token, exc)
        return False


def verify_otp_session(request_token: str, otp_code: str) -> dict:
    """Verify OTP. On success: marks verified, sets web_token, returns session dict."""
    import secrets as _secrets
    try:
        result = (
            _client().table("otp_sessions")
            .select("*")
            .eq("request_token", request_token)
            .eq("otp_code", otp_code)
            .eq("status", "sent")
            .execute()
        )
        if not result.data:
            return {}
        session = result.data[0]
        expires_at_str = session.get("expires_at", "")
        if expires_at_str:
            try:
                exp = datetime.fromisoformat(expires_at_str.replace("Z", "+00:00"))
                if datetime.now(timezone.utc) > exp:
                    _client().table("otp_sessions").update(
                        {"status": "expired"}
                    ).eq("id", session["id"]).execute()
                    return {}
            except Exception:
                pass
        web_token = _secrets.token_urlsafe(32)
        _client().table("otp_sessions").update({
            "status": "verified",
            "web_token": web_token,
            "verified_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", session["id"]).execute()
        session["web_token"] = web_token
        return session
    except Exception as exc:
        logger.error("verify_otp_session error %s: %s", request_token, exc)
        return {}


def get_otp_session_by_web_token(web_token: str) -> dict:
    """Look up a verified OTP session by its web_token (used for API auth)."""
    try:
        result = (
            _client().table("otp_sessions")
            .select("*")
            .eq("web_token", web_token)
            .eq("status", "verified")
            .execute()
        )
        return result.data[0] if result.data else {}
    except Exception as exc:
        logger.error("get_otp_session_by_web_token error: %s", exc)
        return {}


def note_subscription_status(phone: str) -> dict:
    """Return the active subscription row for a phone, or {} if not subscribed."""
    try:
        result = (
            _client().table("note_subscriptions")
            .select("*")
            .eq("phone", phone)
            .eq("status", "active")
            .execute()
        )
        return result.data[0] if result.data else {}
    except Exception as exc:
        logger.error("note_subscription_status error %s: %s", phone, exc)
        return {}


# ── Account identity linking (phone is the canonical customer id) ─────────────

def link_account_email(email: str, phone: str, name: str | None = None) -> bool:
    """Link a Supabase (Google/email) login to a canonical WhatsApp phone.

    Upsert on email so re-linking just updates the phone. Phone is what the
    wallet, credits, print jobs and subscriptions are all keyed on.
    """
    try:
        row: dict = {"email": (email or "").lower().strip(), "phone": phone}
        if name:
            row["name"] = name
        _client().table("account_links").upsert(row, on_conflict="email").execute()
        return True
    except Exception as exc:
        logger.error("link_account_email error %s: %s", email, exc)
        return False


def get_linked_phone(email: str) -> str | None:
    """Return the canonical phone linked to an email account, or None."""
    try:
        result = (
            _client().table("account_links")
            .select("phone")
            .eq("email", (email or "").lower().strip())
            .execute()
        )
        return result.data[0]["phone"] if result.data else None
    except Exception as exc:
        logger.error("get_linked_phone error %s: %s", email, exc)
        return None


def list_notes_by_uploader(phone: str) -> list:
    """All notes uploaded by a phone, any status, newest first.

    Unlike list_notes() (public catalogue, approved only), this returns the
    uploader's own notes including pending/rejected so they can see status.
    """
    try:
        result = (
            _client().table("notes")
            .select("*")
            .eq("uploader_phone", phone)
            .order("created_at", desc=True)
            .execute()
        )
        return result.data or []
    except Exception as exc:
        logger.error("list_notes_by_uploader error %s: %s", phone, exc)
        return []


def find_book_order_by_payment_ref(payment_ref: str) -> str:
    """Order code already carrying this UPI reference, or "" (also on error)."""
    try:
        result = (_client().table("book_orders").select("order_code")
                  .eq("payment_ref", payment_ref).limit(1).execute())
        return result.data[0]["order_code"] if result.data else ""
    except Exception as exc:
        logger.error("find_book_order_by_payment_ref error: %s", exc)
        return ""
