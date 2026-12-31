"""
The DTP console must be able to say it is not authenticated.

Until 2026-12-31 `ensureAuth()` in website/dtp.html returned true down every
path: it POSTed `password: token || storeId || "OSP"` (a store id, or the
literal "OSP", as a password), accepted `d.ok !== false` so a malformed body
passed, accepted `ok: true` with a null supabase_jwt, and then returned true
anyway if any of that failed. Both of its call sites already handled false —
one renders "click Setup", the other stops loading — so neither had ever run.

The page therefore fell back to the anon key in its own source, and the RLS
policy on manuscript_transcripts had to stay `to public using (true)` to serve
it: anyone who loaded /dtp got a working console over every customer
transcript, delete included.

This is the ratchet. It is deliberately about shape, not behaviour — the
behavioural proof is a browser run, which needs Playwright and a server; these
assertions run anywhere, including CI.
"""

import re
from pathlib import Path

import pytest

DTP = Path(__file__).resolve().parent.parent / "website" / "dtp.html"


def _strip_comments(js: str) -> str:
    """Drop // and /* */ comments.

    Without this the assertions below match the comments *inside* ensureAuth(),
    which quote the old bad code verbatim to explain it — the first run of this
    file failed exactly that way.
    """
    js = re.sub(r"/\*.*?\*/", " ", js, flags=re.S)
    return re.sub(r"//[^\n]*", " ", js)


def _ensure_auth_body() -> str:
    """The code of ensureAuth(), by brace matching, so reformatting is fine."""
    src = DTP.read_text()
    start = src.find("async function ensureAuth()")
    assert start != -1, "ensureAuth() is gone from dtp.html — did it get renamed?"
    open_brace = src.index("{", start)
    depth, i = 0, open_brace
    while i < len(src):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return _strip_comments(src[open_brace:i + 1])
        i += 1
    raise AssertionError("unbalanced braces in ensureAuth()")


@pytest.fixture(scope="module")
def body():
    return _ensure_auth_body()


def test_it_can_fail(body):
    """A function that cannot return false cannot gate anything."""
    assert re.search(r"\breturn false\b", body), (
        "ensureAuth() has no `return false` path, so the console can never "
        "show its unauthenticated state and falls back to the anon key"
    )


def test_it_does_not_invent_a_password(body):
    """`password: token || storeId || "OSP"` fails the hash check every time."""
    password_line = re.search(r"password:\s*([^,}\n]+)", body)
    assert password_line, "ensureAuth() no longer sends a password — check this test"
    expr = password_line.group(1)
    assert "storeId" not in expr, (
        f"ensureAuth() sends the store id as a password: {expr.strip()}"
    )
    assert not re.search(r'"[A-Z]{2,}"', expr), (
        f"ensureAuth() sends a hardcoded literal as a password: {expr.strip()}"
    )


def test_it_requires_a_jwt_not_just_an_ok(body):
    """`ok: true` with a null supabase_jwt means the Supabase sign-in failed."""
    assert "d.ok !== false" not in body, (
        "ensureAuth() still accepts `d.ok !== false`, which lets a malformed "
        "response through as success"
    )
    stores = re.search(r"sessionStorage\.setItem\(\s*[\"']supabase_jwt[\"']", body)
    assert stores, "ensureAuth() no longer stores a JWT — check this test"
    guard = body[:stores.start()]
    assert "supabase_jwt" in guard and re.search(r"d\.ok\s*===\s*true", guard), (
        "the JWT is stored without first checking `d.ok === true` and that a "
        "supabase_jwt is actually present"
    )


def test_the_call_sites_still_handle_false():
    """The gate is worthless if the callers ignore it."""
    src = _strip_comments(DTP.read_text())
    calls = re.findall(r"const ok = await ensureAuth\(\);", src)
    assert len(calls) >= 2, f"expected both ensureAuth() call sites, found {len(calls)}"
    assert re.search(r"if\s*\(\s*ok\s*\)", src), "no call site acts on a true result"
    assert re.search(r"if\s*\(\s*!ok\s*\)", src), "no call site acts on a false result"
