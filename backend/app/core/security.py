from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import UTC, datetime

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

# OWASP-aligned Argon2id defaults balanced for CPU-only 8 GB environments.
_password_hasher = PasswordHasher(
    time_cost=2,
    memory_cost=65536,  # 64 MiB
    parallelism=1,
    hash_len=32,
    salt_len=16,
)

# Precomputed dummy hash to equalize login timing when an email is unknown.
_DUMMY_PASSWORD_HASH = _password_hasher.hash(secrets.token_urlsafe(32))

_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
_SLUG_INVALID_RE = re.compile(r"[^a-z0-9]+")


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _password_hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    """Verify a plaintext password against an Argon2id hash."""
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def verify_dummy_password(password: str) -> None:
    """Perform a dummy Argon2id check to reduce user-enumeration timing signals."""
    verify_password(_DUMMY_PASSWORD_HASH, password)


def password_needs_rehash(password_hash: str) -> bool:
    try:
        return _password_hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


def generate_opaque_token(num_bytes: int = 32) -> str:
    """Generate a cryptographically strong URL-safe opaque token."""
    return secrets.token_urlsafe(num_bytes)


def hash_token(raw_token: str) -> str:
    """Return the SHA-256 hex digest of an opaque token for database storage."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def constant_time_equals(expected_hash: str, raw_candidate: str) -> bool:
    """Compare a stored SHA-256 hex digest with a candidate token in constant time."""
    candidate_hash = hash_token(raw_candidate)
    return hmac.compare_digest(expected_hash, candidate_hash)


def normalize_email(email: str) -> str:
    normalized = email.strip().lower()
    if len(normalized) > 320 or not _EMAIL_RE.match(normalized):
        raise ValueError("Please provide a valid email address.")
    return normalized


def slugify(name: str, *, suffix: str | None = None) -> str:
    base = _SLUG_INVALID_RE.sub("-", name.strip().lower()).strip("-")
    if not base:
        base = "workspace"
    if suffix:
        max_base = max(1, 120 - len(suffix) - 1)
        base = base[:max_base].rstrip("-") or "workspace"
        return f"{base}-{suffix}"
    return base[:120].rstrip("-") or "workspace"


def utcnow() -> datetime:
    return datetime.now(UTC)
