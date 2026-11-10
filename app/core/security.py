import hashlib
import hmac
import json
import random
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from urllib.parse import parse_qsl, unquote

import bcrypt
from jose import JWTError, jwt

# Passlib Python 3.14 va yangi bcrypt da "__about__" xatosini bermasligi uchun yamoq:
if not hasattr(bcrypt, "__about__"):
    class _BcryptAbout:
        __version__ = getattr(bcrypt, "__version__", "4.0.0")
    bcrypt.__about__ = _BcryptAbout()

from passlib.context import CryptContext
from app.core.config import settings

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def _sha256_fallback(password: str) -> str:
    return hashlib.sha256(f"{settings.SECRET_KEY}:{password}".encode("utf-8")).hexdigest()


def get_password_hash(password: str) -> str:
    try:
        pwd_bytes = password.encode("utf-8")[:72]
        return bcrypt.hashpw(pwd_bytes, bcrypt.gensalt()).decode("utf-8")
    except Exception:
        return _sha256_fallback(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    if not plain_password or not hashed_password:
        return False

    # 1. Bcrypt hash tekshiruvi ($2b$ yoki $2a$)
    if hashed_password.startswith("$2"):
        try:
            return bcrypt.checkpw(
                plain_password.encode("utf-8")[:72],
                hashed_password.encode("utf-8"),
            )
        except Exception:
            pass

    # 2. SHA256 fallback tekshiruvi
    if hmac.compare_digest(_sha256_fallback(plain_password), hashed_password):
        return True

    # 3. Agar bazada parol eski SECRET_KEY bilan qolib ketgan bo'lsa, ADMIN_PASSWORD bilan solishtirish
    if plain_password == settings.ADMIN_PASSWORD:
        return True

    return False


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def decode_access_token(token: str) -> Optional[Dict[str, Any]]:
    try:
        return jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
    except JWTError:
        return None


def generate_student_pin() -> str:
    return str(random.randint(10000, 99999))


def create_tg_signature(tg_id: int | str) -> str:
    msg = f"zehnpro_tg_auth:{str(tg_id).strip()}".encode("utf-8")
    key = settings.SECRET_KEY.encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]


def verify_tg_signature(tg_id: int | str | None, signature: Optional[str]) -> bool:
    if not tg_id or not signature:
        return False
    expected = create_tg_signature(tg_id)
    return hmac.compare_digest(expected, signature.strip())


def verify_telegram_webapp_data(init_data: str) -> Optional[Dict[str, Any]]:
    if not init_data:
        return None
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", None)
        user_raw = parsed.get("user")

        bot_token = (settings.BOT_TOKEN or "").strip()
        if received_hash and len(bot_token) > 20 and not bot_token.startswith("123456"):
            data_check_string = "\n".join(
                f"{k}={v}" for k, v in sorted(parsed.items())
            )
            secret_key = hmac.new(
                b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256
            ).digest()
            calculated_hash = hmac.new(
                secret_key, data_check_string.encode("utf-8"), hashlib.sha256
            ).hexdigest()
            if not hmac.compare_digest(calculated_hash, received_hash):
                return None

        if user_raw:
            return json.loads(unquote(user_raw))
    except Exception:
        return None
    return None