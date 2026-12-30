"""The transcript Word export must refuse callers without a staff login."""
from unittest.mock import MagicMock, patch

import api.index  # first: handlers_admin imports from it
import api.handlers_admin


def _run(staff, jwt):
    handler = MagicMock()
    with patch.object(api.index, "_acad_auth_staff", return_value=staff), \
         patch.object(api.handlers_admin, "_auth_console_jwt", return_value=jwt), \
         patch.object(api.index, "_json_response") as reply:
        api.index._handle_transcripts_export_docx(handler, "/api/transcripts/export-docx")
    return reply.call_args.args[1]


def test_rejects_anonymous():
    assert _run(False, False) == 403


def test_staff_pin_or_console_session_gets_through():
    # 400 = past the login check, stopped by the missing filename.
    assert _run(True, False) == 400
    assert _run(False, True) == 400
