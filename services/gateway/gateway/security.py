"""
Webhook cryptographic verification and payload hashing utilities.
"""

from __future__ import annotations

import hashlib
import hmac

_SIGNATURE_PREFIX = "sha256="


def verify_github_signature(
    payload_body: bytes,
    signature_header: str | None,
    secret: str,
) -> bool:
    """
    Verify the ``X-Hub-Signature-256`` header sent by GitHub webhooks.

    Uses ``hmac.compare_digest`` for constant-time comparison to prevent
    timing side-channel attacks.
    """
    if not signature_header or not signature_header.startswith(_SIGNATURE_PREFIX):
        return False

    expected_digest = hmac.new(
        key=secret.encode("utf-8"),
        msg=payload_body,
        digestmod=hashlib.sha256,
    ).hexdigest()
    expected_header = f"{_SIGNATURE_PREFIX}{expected_digest}"

    return hmac.compare_digest(expected_header, signature_header)


def compute_payload_hash(payload_body: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of the raw webhook payload."""
    return hashlib.sha256(payload_body).hexdigest()
