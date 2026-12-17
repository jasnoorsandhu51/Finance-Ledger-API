"""Opaque keyset cursors: base64url of the last id on the page.

Opaque means clients pass back what we gave them and never build one. We accept
only the exact form we produce, so the format can change later without guessing.
"""

import base64
import re

from ledger.errors import InvalidCursorError

_MAX_ID = 2**63 - 1  # Postgres BIGINT
_ID_RE = re.compile(r"[1-9][0-9]{0,18}")


def encode_cursor(last_id: int) -> str:
    return base64.urlsafe_b64encode(str(last_id).encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> int:
    if len(cursor) > 32:
        raise InvalidCursorError()
    try:
        text = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("ascii")
    except ValueError as exc:  # binascii.Error and UnicodeDecodeError are ValueErrors
        raise InvalidCursorError() from exc
    if not _ID_RE.fullmatch(text) or int(text) > _MAX_ID:
        raise InvalidCursorError()
    # b64decode skips characters outside the alphabet; a round trip rejects them.
    if encode_cursor(int(text)) != cursor:
        raise InvalidCursorError()
    return int(text)
