"""Encrypting secrets we must store (e.g. a CRM API key) so a database dump alone doesn't reveal them.

Fernet (AES + HMAC). The key comes from the SECRETS_ENCRYPTION_KEY setting when set, else it is derived from
SECRET_KEY. Changing either makes stored secrets unreadable: the user is then asked to enter the key again
(decrypt_secret raises SecretUnreadable, callers turn that into "reconnect").
"""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings


class SecretUnreadable(Exception):
    """A stored secret can't be decrypted (the encryption key changed)."""


def _fernet() -> Fernet:
    configured = getattr(settings, "SECRETS_ENCRYPTION_KEY", "") or ""
    if configured:
        return Fernet(configured.encode() if isinstance(configured, str) else configured)
    digest = hashlib.sha256(f"sparktext-secrets:{settings.SECRET_KEY}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(plain: str) -> str:
    return _fernet().encrypt((plain or "").encode()).decode()


def decrypt_secret(token: str) -> str:
    try:
        return _fernet().decrypt((token or "").encode()).decode()
    except (InvalidToken, ValueError) as exc:
        raise SecretUnreadable("Stored secret can't be decrypted; it must be entered again.") from exc
