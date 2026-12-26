import base64
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import bcrypt
from jose import JWTError, jwt

from app.config import settings

_BCRYPT_ROUNDS = 12
_SUPPORTED_BCRYPT_PREFIXES = ("$2a$", "$2b$", "$2y$")
_MAX_BCRYPT_PASSWORD_BYTES = 72


def _prehash(password: str) -> bytes:
    return base64.b64encode(hashlib.sha256(password.encode("utf-8")).digest())


def get_password_hash(password: str) -> str:
    return bcrypt.hashpw(_prehash(password), bcrypt.gensalt(rounds=_BCRYPT_ROUNDS)).decode("ascii")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    if not isinstance(plain_password, str) or not isinstance(hashed_password, str):
        return False
    if not hashed_password.startswith(_SUPPORTED_BCRYPT_PREFIXES):
        return False
    try:
        candidate = hashed_password.encode("utf-8")
        if candidate.startswith(b"$2y$"):
            candidate = b"$2b$" + candidate[4:]
        if bcrypt.checkpw(_prehash(plain_password), candidate):
            return True
        raw = plain_password.encode("utf-8")[:_MAX_BCRYPT_PASSWORD_BYTES].split(b"\x00", 1)[0]
        return bcrypt.checkpw(raw, candidate)
    except (ValueError, TypeError, UnicodeError):
        return False


def create_access_token(data: dict[str, Any], expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(minutes=settings.access_token_expire_minutes))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> dict[str, Any]:
    return jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
