from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from app.config import settings

_PREFIX = "fernet$"


@lru_cache
def _fernet():
    key = (settings.smtp_encryption_key or "").strip()
    if not key:
        raise RuntimeError(
            "SMTP_ENCRYPTION_KEY is missing. Please configure a persistent Fernet key, "
            "before an SMTP password is stored or decrypted through the API."
        )
    try:
        return Fernet(key.encode("ascii"))
    except Exception as exc:
        raise RuntimeError("SMTP_ENCRYPTION_KEY is not a valid Fernet key.") from exc


def encrypt_secret(value: str | None) -> str | None:
    if value is None or value == "":
        return value
    if value.startswith(_PREFIX):
        return value
    return _PREFIX + _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_secret(value: str | None) -> str | None:
    if value is None or value == "":
        return value
    if not value.startswith(_PREFIX):
        return value
    try:
        return _fernet().decrypt(value[len(_PREFIX):].encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise RuntimeError(
            "SMTP password could not be decrypted. Check SMTP_ENCRYPTION_KEY."
        ) from exc
