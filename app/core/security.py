import hashlib
import hmac
import json
import random
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from urllib.parse import parse_qsl

import bcrypt
from jose import JWTError, jwt
from app.core.config import settings

ALGORITHM = "HS256"


def get_password_hash(password: str) -> str:
    """Parolni xavfsiz bcrypt xeshga aylantiradi."""
    pwd_bytes = password.encode("utf-8")
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(pwd_bytes, salt).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Kiritilgan parolni bazadagi xesh bilan solishtiradi."""
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"),
            hashed_password.encode("utf-8"),
        )
    except Exception:
        return False


def create_access_token(data: Dict[str, Any], expires_delta: Optional[timedelta] = None) -> str:
    """Web va Mini App sessiyasi uchun JWT token yaratadi."""
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str) -> Optional[Dict[str, Any]]:
    """JWT tokenni o'qiydi va tekshiradi."""
    try:
        return jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        return None


def verify_telegram_webapp_data(init_data: str) -> Optional[Dict[str, Any]]:
    """
    Telegram Mini App'dan kelgan initData haqiqiyligini (HMAC-SHA256) tekshiradi.
    Agar to'g'ri bo'lsa, foydalanuvchi ma'lumotlarini (id, first_name, username) qaytaradi.
    """
    if not init_data or not settings.BOT_TOKEN:
        return None
    try:
        parsed_data = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed_data.pop("hash", None)
        if not received_hash:
            return None

        data_check_string = "\n".join(
            f"{k}={v}" for k, v in sorted(parsed_data.items())
        )
        secret_key = hmac.new(
            b"WebAppData", settings.BOT_TOKEN.encode("utf-8"), hashlib.sha256
        ).digest()
        calculated_hash = hmac.new(
            secret_key, data_check_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        user_raw = parsed_data.get("user")
        return json.loads(user_raw) if user_raw else None
    except Exception:
        return None


def generate_student_pin() -> str:
    """O'quvchi uchun takrorlanmas 5 xonali raqamli PIN-kod yaratadi (masalan: '48291')."""
    return str(random.randint(10000, 99999))