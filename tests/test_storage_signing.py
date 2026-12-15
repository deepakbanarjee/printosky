"""Signed-URL plumbing for the move off public storage buckets.

`storage_ref` is the load-bearing piece: every reader turns whatever a row
happens to hold — a stored public URL, an already-signed URL, or a bare object
key — into a (bucket, key) pair before signing. Getting that wrong does not
fail loudly; it silently signs the wrong object or none at all, which is how
`tools/storage_cleanup.py` once deleted 49 live files.
"""

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import db_cloud  # noqa: E402

BASE = "https://mlhuwlnwwwxdnqafelko.supabase.co"


@pytest.mark.parametrize("ref,expected", [
    # the common stored form
    (f"{BASE}/storage/v1/object/public/incoming-files/a/b.pdf",
     ("incoming-files", "a/b.pdf")),
    # roughly a third of jobs.file_url rows carry a trailing '?'
    (f"{BASE}/storage/v1/object/public/incoming-files/a/b.pdf?",
     ("incoming-files", "a/b.pdf")),
    # percent-encoded spaces must decode, or the signed key will not match
    (f"{BASE}/storage/v1/object/public/manuscripts/My%20File.pdf",
     ("manuscripts", "My File.pdf")),
    # re-signing an already-signed URL has to find the same key
    (f"{BASE}/storage/v1/object/sign/incoming-files/x.docx?token=abc",
     ("incoming-files", "x.docx")),
    (f"{BASE}/storage/v1/object/public/academic-outputs/o.docx",
     ("academic-outputs", "o.docx")),
    # the authenticated (non-public, non-sign) form
    (f"{BASE}/storage/v1/object/incoming-files/legacy.pdf",
     ("incoming-files", "legacy.pdf")),
    # bare keys: bucket-prefixed and not
    ("manuscripts/foo.pdf", ("manuscripts", "foo.pdf")),
    ("project-builder/orders/X.docx",
     ("incoming-files", "project-builder/orders/X.docx")),
    # a key whose first segment merely looks like a folder, not a bucket
    ("project-builder/previews-v4/tok.docx",
     ("incoming-files", "project-builder/previews-v4/tok.docx")),
])
def test_storage_ref_resolves_every_stored_form(ref, expected):
    assert db_cloud.storage_ref(ref) == expected


@pytest.mark.parametrize("ref", ["", None])
def test_storage_ref_empty_yields_no_key(ref):
    bucket, key = db_cloud.storage_ref(ref)
    assert key == ""
    assert bucket == db_cloud.INCOMING_BUCKET


def test_storage_ref_honours_explicit_bucket_for_bare_key():
    assert db_cloud.storage_ref("foo.pdf", bucket="manuscripts") == (
        "manuscripts", "foo.pdf")


def test_storage_ref_url_bucket_beats_the_default():
    """A bucket named in the URL wins over the caller's default."""
    ref = f"{BASE}/storage/v1/object/public/manuscripts/x.pdf"
    assert db_cloud.storage_ref(ref, bucket="incoming-files") == (
        "manuscripts", "x.pdf")


class _FakeStorage:
    def __init__(self, result, record):
        self._result = result
        self._record = record

    def create_signed_url(self, key, ttl):
        self._record.append((key, ttl))
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class _FakeClient:
    def __init__(self, result, record):
        self._result = result
        self._record = record

    def storage_from(self, bucket):
        self._record.append(bucket)
        return _FakeStorage(self._result, self._record)


def _patch_client(monkeypatch, result, record):
    client = types.SimpleNamespace(
        storage=types.SimpleNamespace(
            from_=lambda bucket: (record.append(bucket)
                                  or _FakeStorage(result, record)),
        )
    )
    monkeypatch.setattr(db_cloud, "_client", lambda: client)


def test_signed_url_signs_the_key_not_the_whole_url(monkeypatch):
    record = []
    _patch_client(monkeypatch, {"signedURL": f"{BASE}/storage/v1/object/sign/x"}, record)
    out = db_cloud.signed_url(
        f"{BASE}/storage/v1/object/public/incoming-files/a/b.pdf?")
    assert out == f"{BASE}/storage/v1/object/sign/x"
    assert record[0] == "incoming-files"
    assert ("a/b.pdf", db_cloud.SIGNED_URL_TTL) in record


def test_signed_url_accepts_snake_case_response(monkeypatch):
    """supabase-py has returned both spellings across versions."""
    record = []
    _patch_client(monkeypatch, {"signed_url": "https://signed"}, record)
    assert db_cloud.signed_url("a.pdf") == "https://signed"


def test_signed_url_falls_back_to_the_stored_url_and_alerts(monkeypatch):
    """Fail-soft while the buckets are still public — but never silently."""
    record = []
    _patch_client(monkeypatch, RuntimeError("boom"), record)
    alerts = []
    monkeypatch.setattr(db_cloud, "_report_storage",
                        lambda check, ok, detail: alerts.append((check, ok)))
    stored = f"{BASE}/storage/v1/object/public/incoming-files/a.pdf"
    assert db_cloud.signed_url(stored) == stored
    assert ("storage.sign", False) in alerts


def test_signed_url_treats_an_empty_response_as_failure(monkeypatch):
    record = []
    _patch_client(monkeypatch, {}, record)
    alerts = []
    monkeypatch.setattr(db_cloud, "_report_storage",
                        lambda check, ok, detail: alerts.append((check, ok)))
    assert db_cloud.signed_url("a.pdf") == "a.pdf"
    assert ("storage.sign", False) in alerts


def test_signed_url_with_no_resolvable_key_does_not_call_supabase(monkeypatch):
    record = []
    _patch_client(monkeypatch, {"signedURL": "https://nope"}, record)
    assert db_cloud.signed_url("") == ""
    assert record == []


# ── the print path ───────────────────────────────────────────────────────────
#
# store_puller.download_url() is the one that matters: it fetches
# jobs.file_url with a plain unauthenticated GET, and 173 live jobs held a
# /object/public/ URL when the buckets were still public. If it stops signing,
# printing breaks the moment the bucket is flipped.

def test_download_url_signs_before_fetching(monkeypatch, tmp_path):
    import store_puller

    monkeypatch.setattr(store_puller, "_sign", lambda url: url + "&signed=1")

    captured = {}

    class _Resp:
        content = b"%PDF-1.4 fake"
        def raise_for_status(self):
            pass

    fake_requests = types.ModuleType("requests")
    def _get(url, timeout=None):
        captured["url"] = url
        return _Resp()
    fake_requests.get = _get
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    dest = tmp_path / "out.pdf"
    n = store_puller.download_url("https://x/object/public/incoming-files/a.pdf", str(dest))

    assert captured["url"].endswith("&signed=1"), "download must use the signed URL"
    assert n == len(b"%PDF-1.4 fake")
    assert dest.read_bytes() == b"%PDF-1.4 fake"


def test_sign_falls_back_to_the_stored_url_when_db_cloud_is_unavailable(monkeypatch):
    """A store PC that cannot import db_cloud still prints while buckets are public."""
    import store_puller

    monkeypatch.setitem(sys.modules, "db_cloud", None)  # import succeeds, attr access fails
    stored = "https://x/storage/v1/object/public/incoming-files/a.pdf"
    assert store_puller._sign(stored) == stored
