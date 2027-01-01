"""Encryption for ad network tokens."""

from cryptography.fernet import Fernet, MultiFernet

from adbandit.config import get_settings


def _box() -> MultiFernet:
    keys = [k.strip() for k in get_settings().token_keys.split(",") if k.strip()]
    if not keys:
        raise RuntimeError("ADBANDIT_TOKEN_KEYS is not set")
    return MultiFernet([Fernet(k) for k in keys])


def encrypt(secret: str) -> bytes:
    return _box().encrypt(secret.encode())


def decrypt(token: bytes, max_age: int | None = None) -> str:
    """Raises cryptography.fernet.InvalidToken if changed, or older than max_age seconds."""
    return _box().decrypt(token, ttl=max_age).decode()
