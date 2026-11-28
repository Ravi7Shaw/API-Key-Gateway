"""Key format, secret generation and digests.

A key looks like ``qk_<key_id>.<secret>``. The key id is 12 characters of lowercase
Crockford base32 and is not secret. The secret is 32 random bytes in base64url (43 characters).
Only ``HMAC-SHA256(pepper, secret)`` is stored, never the secret itself (design D-07, 13.1).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass

KEY_ID_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"  # Crockford base32, lowercase
KEY_ID_LENGTH = 12
_KEY_RE = re.compile(r"^qk_([0-9a-hjkmnp-tv-z]{12})\.([A-Za-z0-9_-]{43})$")


@dataclass(frozen=True)
class NewKey:
    key_id: str
    secret: str

    @property
    def raw(self) -> str:
        return f"qk_{self.key_id}.{self.secret}"

    @property
    def last4(self) -> str:
        return self.secret[-4:]


@dataclass(frozen=True)
class ParsedKey:
    key_id: str
    secret: str


def generate_key() -> NewKey:
    key_id = "".join(secrets.choice(KEY_ID_ALPHABET) for _ in range(KEY_ID_LENGTH))
    secret = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    return NewKey(key_id=key_id, secret=secret)


def parse_key(raw: str | None) -> ParsedKey | None:
    """Return the parts of a well-formed key, or None. Malformed input never reaches a store."""
    if raw is None:
        return None
    match = _KEY_RE.match(raw.strip())
    if match is None:
        return None
    return ParsedKey(key_id=match.group(1), secret=match.group(2))


def digest(pepper: bytes, secret: str) -> str:
    return hmac.new(pepper, secret.encode("ascii"), hashlib.sha256).hexdigest()


def digests_for_all_peppers(peppers: dict[int, bytes], secret: str) -> dict[int, str]:
    return {version: digest(pepper, secret) for version, pepper in peppers.items()}


def digests_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("ascii"), right.encode("ascii"))
