# -*- coding: utf-8 -*-
"""Read a book order out of a screenshot of a WhatsApp chat.

Orders reach the shop three ways, and only one of them lands in a system by
itself. A customer messages the Printosky WhatsApp and the bot records it; but
an order phoned in, or forwarded to a teacher's personal number, exists only as
a conversation someone has to retype. Retyping is where addresses get mangled
and copies get lost.

So: staff screenshot the chat, this reads it, and staff correct what it got
wrong before anything is saved. That last part is the point. Vision extraction
of a handwritten-ish Malayalam address is good, not perfect, and an address
nobody checked is a parcel that comes back. Nothing here writes an order --
it returns a DRAFT for a human to confirm.

Cost: one Haiku call per screenshot, a fraction of a rupee. Logged to
llm_costs like the other parsers.
"""
import base64
import json
import logging
import os
import re
import time

import book_catalog as bc

logger = logging.getLogger(__name__)

MODEL = "claude-haiku-4-5"
MAX_TOKENS = 1024

# Haiku 4.5 list price, USD per 1M tokens. Telemetry only; the bill is on the
# Anthropic dashboard.
HAIKU_INPUT_USD_PER_1M = 1.0
HAIKU_OUTPUT_USD_PER_1M = 5.0
USD_INR = 83.0

_MIME = {"image/jpeg", "image/png", "image/webp", "image/gif"}

_TOOL = {
    "name": "record_order",
    "description": "Record the book order details visible in this chat screenshot.",
    "input_schema": {
        "type": "object",
        "properties": {
            "name":     {"type": "string",
                         "description": "Customer's name, exactly as written. Empty if not visible."},
            "phone":    {"type": "string",
                         "description": "Indian mobile number, digits only, no country code. "
                                        "Empty if not visible."},
            "address":  {"type": "string",
                         "description": "Full delivery address as written, newlines kept. "
                                        "Keep Malayalam in Malayalam; do not translate or "
                                        "transliterate. Empty if not visible."},
            "pincode":  {"type": "string",
                         "description": "Six-digit PIN code. Empty if not visible."},
            "copies":   {"type": "integer",
                         "description": "How many copies of the book are being ordered. "
                                        "Use 0 if the chat does not say."},
            "payment_mentioned": {
                "type": "boolean",
                "description": "True only if the chat shows the customer claiming they have "
                               "already paid, or shows a payment confirmation."},
            "notes":    {"type": "string",
                         "description": "Anything else staff would need: a delivery "
                                        "instruction, an alternate number, a request. Empty "
                                        "if there is nothing."},
            "unclear":  {"type": "array", "items": {"type": "string"},
                         "description": "Field names you could not read confidently, or had "
                                        "to guess at. Be generous: a human is about to check "
                                        "this, and flagging a doubt costs nothing."},
        },
        "required": ["name", "phone", "address", "pincode", "copies",
                     "payment_mentioned", "notes", "unclear"],
    },
}

_SYSTEM = (
    "You read screenshots of WhatsApp conversations for a Malayalam bookshop in "
    "Thrissur, Kerala, and extract the book order in them.\n\n"
    "Rules:\n"
    "- Transcribe, do not interpret. Copy the address exactly as written, in its "
    "original script. Malayalam stays Malayalam.\n"
    "- Never invent a value. If something is not in the image, leave it empty "
    "(or 0 for copies) and say so in `unclear`.\n"
    "- A phone number in the chat header is usually the customer's. A number "
    "inside the message body may be an alternate contact: prefer the one "
    "presented as theirs, and list \"phone\" in `unclear` if both appear.\n"
    "- Copies: only what the customer asked for. If they say 'one book' that is "
    "1; if they never say, use 0 and flag it.\n"
    "- `payment_mentioned` is about a CLAIM of payment, not proof. Staff verify "
    "separately.\n"
    "- A human checks every field before anything is saved, so flagging doubt in "
    "`unclear` is always better than guessing well."
)


class ChatCaptureError(RuntimeError):
    """The screenshot could not be read into a draft."""


def _client():
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not key:
        # Store PCs keep the key in .env; on Vercel it is in the environment.
        try:
            from dotenv import dotenv_values
            key = (dotenv_values(".env") or {}).get("ANTHROPIC_API_KEY", "") or ""
        except Exception as exc:
            # Not fatal on its own — the environment may still carry the key —
            # but a .env that cannot be read is worth saying out loud, because
            # the error it eventually causes names neither .env nor this.
            logger.warning("chat_capture: could not read .env for the API key: %s", exc)
    if not key:
        raise ChatCaptureError("ANTHROPIC_API_KEY is not set, so chat screenshots "
                               "cannot be read. Enter the order by hand.")
    from anthropic import Anthropic
    return Anthropic(api_key=key)


def _record_cost(msg, elapsed_ms: int) -> None:
    """Log and persist what one extraction cost. Never raises."""
    try:
        in_tok = int(getattr(msg.usage, "input_tokens", 0) or 0)
        out_tok = int(getattr(msg.usage, "output_tokens", 0) or 0)
        usd = (in_tok * HAIKU_INPUT_USD_PER_1M
               + out_tok * HAIKU_OUTPUT_USD_PER_1M) / 1_000_000
        logger.info("chat_capture cost: in=%d out=%d -> $%.5f (~Rs%.3f) in %dms",
                    in_tok, out_tok, usd, usd * USD_INR, elapsed_ms)
        import db_cloud
        db_cloud.log_llm_cost("chat_capture", MODEL, in_tok, out_tok,
                              usd, usd * USD_INR, elapsed_ms)
    except Exception as exc:
        logger.warning("chat_capture cost logging failed: %s", exc)


def _clean(draft: dict) -> dict:
    """Normalise the model's answer into what the admin form expects.

    Everything here narrows: a phone that is not a phone becomes empty and
    lands in `unclear`, rather than pre-filling the form with something that
    looks plausible and is not.
    """
    unclear = [str(u) for u in (draft.get("unclear") or []) if u]

    # Flag on what the MODEL offered, not on what survived stripping. "not a
    # number" strips to nothing; treating that as "the chat didn't say" would
    # leave a blank field that looks finished instead of one staff must fill.
    raw_phone = str(draft.get("phone") or "").strip()
    phone = re.sub(r"\D", "", raw_phone)
    if phone.startswith("91") and len(phone) == 12:
        phone = phone[2:]            # drop the country code, as the form expects
    if len(phone) != 10:
        if raw_phone and "phone" not in unclear:
            unclear.append("phone")
        phone = ""

    raw_pin = str(draft.get("pincode") or "").strip()
    pincode = re.sub(r"\D", "", raw_pin)
    if len(pincode) != 6:
        if raw_pin and "pincode" not in unclear:
            unclear.append("pincode")
        pincode = ""

    try:
        copies = int(draft.get("copies") or 0)
    except (TypeError, ValueError):
        copies = 0
    # An order for no copies is not an order. Leave it at 0 and flag it rather
    # than assuming 1, which would quietly book a copy nobody asked for.
    if copies < 1 and "copies" not in unclear:
        unclear.append("copies")
    copies = max(0, min(copies, 50))

    return {
        "name":    str(draft.get("name") or "").strip(),
        "phone":   phone,
        "address": str(draft.get("address") or "").strip(),
        "pincode": pincode,
        "copies":  copies,
        "payment_mentioned": bool(draft.get("payment_mentioned")),
        "notes":   str(draft.get("notes") or "").strip(),
        "unclear": unclear,
    }


def read_chat_screenshot(content: bytes, mime_type: str) -> dict:
    """One screenshot → a draft order for staff to check.

    Returns the cleaned draft, plus `title` and `quote` so the console can show
    what the order would cost. Raises ChatCaptureError when nothing usable came
    back — the caller tells staff to type it in, which is what they did before.
    """
    if not content:
        raise ChatCaptureError("The screenshot was empty.")
    mime = (mime_type or "").strip().lower()
    if mime not in _MIME:
        raise ChatCaptureError(f"{mime or 'that file'} is not an image we can read. "
                               "Send a JPG or PNG screenshot.")

    t0 = time.time()
    msg = _client().messages.create(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=[{"type": "text", "text": _SYSTEM,
                 "cache_control": {"type": "ephemeral"}}],
        tools=[_TOOL],
        tool_choice={"type": "tool", "name": "record_order"},
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": mime,
                                         "data": base64.standard_b64encode(content).decode("ascii")}},
            {"type": "text", "text": "Extract the book order from this chat. "
                                     "Return the tool call."},
        ]}],
    )
    _record_cost(msg, int((time.time() - t0) * 1000))

    raw = next((b.input for b in msg.content
                if getattr(b, "type", "") == "tool_use"), None)
    if not isinstance(raw, dict):
        raise ChatCaptureError("Could not read an order from that screenshot. "
                               "Enter it by hand.")

    draft = _clean(raw)
    draft["title"] = bc.BOOK_KEYS[0]
    if draft["copies"]:
        draft["quote"] = bc.compute_totals({draft["title"]: draft["copies"]})
    return draft
