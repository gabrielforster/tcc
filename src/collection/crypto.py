"""Keys derived from the one secret, so that two uses never share a key."""

import hashlib
import hmac

from collection.config import settings


def derive_key(*purpose: str) -> bytes:
    """A key that belongs to `purpose` alone, under the configured salt."""
    framed = b"".join(len(part.encode()).to_bytes(4, "big") + part.encode() for part in purpose)
    return hmac.new(settings.anonymization_salt.encode(), framed, hashlib.sha256).digest()
