"""Key format, digests and parsing. No services needed (design 6.2, 13.1)."""

import re

from quotes_api.keys import (
    KEY_ID_ALPHABET,
    digest,
    digests_equal,
    digests_for_all_peppers,
    generate_key,
    parse_key,
)


def test_generated_keys_match_the_documented_format() -> None:
    key = generate_key()
    assert re.fullmatch(r"qk_[0-9a-hjkmnp-tv-z]{12}\.[A-Za-z0-9_-]{43}", key.raw)
    assert all(c in KEY_ID_ALPHABET for c in key.key_id)
    assert key.last4 == key.secret[-4:]


def test_generated_keys_are_unique() -> None:
    seen = {generate_key().raw for _ in range(2000)}
    assert len(seen) == 2000


def test_parse_accepts_a_good_key_and_rejects_malformed_input() -> None:
    key = generate_key()
    parsed = parse_key(key.raw)
    assert parsed is not None and parsed.key_id == key.key_id and parsed.secret == key.secret
    for bad in (None, "", "qk_short.abc", "Bearer nothing", key.raw + "x", key.raw.replace("qk_", "xx_")):
        assert parse_key(bad) is None


def test_digest_depends_on_pepper_and_secret() -> None:
    secret = generate_key().secret
    assert digest(b"one", secret) != digest(b"two", secret)
    assert digest(b"one", secret) == digest(b"one", secret)
    candidates = digests_for_all_peppers({1: b"one", 2: b"two"}, secret)
    assert set(candidates) == {1, 2}
    assert digests_equal(candidates[1], digest(b"one", secret))


def test_a_stored_digest_cannot_be_used_as_a_secret() -> None:
    key = generate_key()
    stored = digest(b"pepper", key.secret)
    assert parse_key(f"qk_{key.key_id}.{stored}") is None  # 64 hex characters is not a 43-character secret
