# -*- coding: utf-8 -*-
"""The endpoints added for payment capture, and that they are actually routed.

A handler can be perfect and still 404 in production if the path never reaches
it, and everything else stays green while it does. The routing tests read
api/index.py's dispatch so a typo in a path is caught here rather than by a
customer whose screenshot goes nowhere.
"""
import base64
import json
from unittest.mock import MagicMock

import pytest


def _h(headers=None):
    h = MagicMock()
    h.headers = headers or {}
    return h


# ── routing ───────────────────────────────────────────────────────────────────

@pytest.mark.unit
@pytest.mark.parametrize("path,handler", [
    ("/order/book/proof",            "_handle_web_book_proof"),
    ("/admin/book-orders/from-chat", "_handle_admin_book_order_from_chat"),
    ("/cron/waba-window",            "_handle_cron_waba_window"),
])
def test_the_new_paths_are_dispatched(path, handler):
    src = open("api/index.py", encoding="utf-8").read()
    assert f'"{path}"' in src, f"{path} is never matched in the router"
    at = src.index(f'"{path}"')
    # The handler has to be called within the branch that matched the path.
    assert handler in src[at:at + 400], f"{path} does not reach {handler}"


@pytest.mark.unit
def test_the_proof_path_is_not_shadowed_by_the_payment_path():
    """/order/book/payment and /order/book/proof share a prefix; an equality
    match on the shorter one first would be fine, a startswith would not."""
    src = open("api/index.py", encoding="utf-8").read()
    for path in ("/order/book", "/order/book/payment"):
        at = src.index(f'if self.path == "{path}":')
        assert "startswith" not in src[at:at + 120]


# ── the customer screenshot endpoint ──────────────────────────────────────────

CODE = "XTR-20270101-ABCD1234"
PNG = b"\x89PNG\r\n\x1a\n" + b"fake"


@pytest.fixture
def web(monkeypatch):
    import api.handlers_webbook as hw
    out = {}
    monkeypatch.setattr("api.index._json_response",
                        lambda h, s, d: out.update(status=s, data=d))
    monkeypatch.setattr(hw, "_rate_limited", lambda ip: False)
    monkeypatch.setattr(hw, "report", lambda *a, **k: None)
    monkeypatch.setattr(hw, "note_outcome", lambda *a, **k: None)
    monkeypatch.setattr(hw, "_alert_staff", lambda *a, **k: None)

    import db_cloud
    monkeypatch.setattr(db_cloud, "get_book_order",
                        lambda c: {"order_code": c, "source": "website",
                                   "name": "Test", "items": {"aksharathelicham": 2}})
    monkeypatch.setattr(db_cloud, "upload_book_payment_proof",
                        lambda c, b, m: f"https://store/{c}.jpg")
    monkeypatch.setattr(db_cloud, "add_book_payment", lambda c, u: {"id": 1})
    monkeypatch.setattr(db_cloud, "update_book_order", lambda c, **k: out.update(updated=k) or True)
    out["mod"] = hw
    return out


def _post_proof(web, **over):
    body = {"order_code": CODE, "mime_type": "image/png",
            "image_b64": base64.b64encode(PNG).decode()}
    body.update(over)
    web["mod"]._handle_web_book_proof(_h(), json.dumps(body).encode())
    return web


@pytest.mark.unit
def test_a_screenshot_puts_the_order_into_payment_review(web):
    _post_proof(web)
    assert web["status"] == 200 and web["data"]["ok"] is True
    assert web["updated"]["status"] == "payment_review"
    assert web["updated"]["payment_proof_url"].startswith("https://store/")


@pytest.mark.unit
def test_a_data_uri_prefix_is_accepted(web):
    """Browsers hand back the whole data: URI; rejecting it would fail for a
    customer who did nothing wrong."""
    _post_proof(web, image_b64="data:image/png;base64," + base64.b64encode(PNG).decode())
    assert web["status"] == 200


@pytest.mark.unit
@pytest.mark.parametrize("mime", ["application/pdf", "text/html", "", "image/svg+xml"])
def test_a_non_image_is_refused(web, mime):
    _post_proof(web, mime_type=mime)
    assert web["status"] == 400


@pytest.mark.unit
def test_an_oversized_image_is_refused_before_upload(web):
    """Past the function's body limit the platform would fail the request with
    something the customer cannot act on."""
    big = base64.b64encode(b"x" * (4 * 1024 * 1024)).decode()
    _post_proof(web, image_b64=big)
    assert web["status"] == 413


@pytest.mark.unit
@pytest.mark.parametrize("bad", ["", "not-base64!!", "   "])
def test_unreadable_image_data_is_refused(web, bad):
    _post_proof(web, image_b64=bad)
    assert web["status"] == 400


@pytest.mark.unit
@pytest.mark.parametrize("code", ["XTR-2027-ABC", "OSP-20270101-0001", "", "../../etc"])
def test_a_malformed_order_code_is_refused(web, code):
    _post_proof(web, order_code=code)
    assert web["status"] == 400


@pytest.mark.unit
def test_an_order_from_another_channel_is_refused(web, monkeypatch):
    """This endpoint is unauthenticated, so it must only ever touch the website
    orders whose codes it can already validate."""
    import db_cloud
    monkeypatch.setattr(db_cloud, "get_book_order",
                        lambda c: {"order_code": c, "source": "whatsapp"})
    _post_proof(web)
    assert web["status"] == 404


@pytest.mark.unit
def test_a_failed_upload_tells_the_customer_where_to_send_it(web, monkeypatch):
    """The money may already be sent. Silence here leaves them waiting for a
    confirmation nobody can make."""
    import db_cloud
    monkeypatch.setattr(db_cloud, "upload_book_payment_proof", lambda c, b, m: "")
    _post_proof(web)
    assert web["status"] == 500
    assert "WhatsApp" in web["data"]["error"]


# ── the staff capture endpoint ────────────────────────────────────────────────

@pytest.fixture
def adm(monkeypatch):
    import api.handlers_admin as ha
    out = {}
    monkeypatch.setattr(ha, "_json_response",
                        lambda h, s, d: out.update(status=s, data=d))
    monkeypatch.setattr(ha, "_auth_admin_pw", lambda pw: pw == "good")
    # A MagicMock auto-creates any attribute, so the password has to come from
    # the fixture rather than off the fake handler.
    monkeypatch.setattr(ha, "_admin_pw_from_request", lambda h: "good")
    out["mod"] = ha
    return out


def _post_chat(adm, **over):
    body = {"mime_type": "image/png", "image_b64": base64.b64encode(PNG).decode()}
    body.update(over)
    adm["mod"]._handle_admin_book_order_from_chat(_h(), json.dumps(body).encode())
    return adm


@pytest.mark.unit
def test_capture_returns_a_draft_and_saves_nothing(adm, monkeypatch):
    import chat_capture
    monkeypatch.setattr(chat_capture, "read_chat_screenshot",
                        lambda c, m: {"name": "Divya", "copies": 2, "unclear": []})
    _post_chat(adm)
    assert adm["status"] == 200
    assert adm["data"]["draft"]["name"] == "Divya"
    # Nothing in the response implies an order exists yet.
    assert "order_code" not in adm["data"]


@pytest.mark.unit
def test_capture_requires_the_admin_password(adm, monkeypatch):
    monkeypatch.setattr(adm["mod"], "_admin_pw_from_request", lambda h: "wrong")
    adm["mod"]._handle_admin_book_order_from_chat(_h(), b"{}")
    assert adm["status"] == 403


@pytest.mark.unit
def test_a_capture_failure_says_what_to_do_instead(adm, monkeypatch):
    import chat_capture
    monkeypatch.setattr(chat_capture, "read_chat_screenshot",
                        lambda c, m: (_ for _ in ()).throw(
                            chat_capture.ChatCaptureError("no key; enter it by hand")))
    monkeypatch.setattr("ops_watchdog.report", lambda *a, **k: None)
    _post_chat(adm)
    assert adm["status"] == 502
    assert "by hand" in adm["data"]["error"]


@pytest.mark.unit
def test_an_oversized_chat_screenshot_is_refused(adm):
    _post_chat(adm, image_b64=base64.b64encode(b"x" * (4 * 1024 * 1024)).decode())
    assert adm["status"] == 413
