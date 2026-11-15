import hashlib
import hmac
import json
import secrets
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from urllib.parse import parse_qsl, unquote

import bcrypt
from fastapi import HTTPException, Request
from jose import JWTError, jwt

from app.core.config import settings

# ==================== TOZA BCRYPT ADAPTER (PASSLIB'SIZ) ====================


class _BcryptContext:
    """Eski passlib.pwd_context chaqiruvlari sinmasligi uchun toza Bcrypt qobig'i."""

    @staticmethod
    def hash(password: str) -> str:
        pwd_bytes = password.encode("utf-8")[:72]
        return bcrypt.hashpw(pwd_bytes, bcrypt.gensalt(rounds=12)).decode("utf-8")

    @staticmethod
    def verify(plain_password: str, hashed_password: str) -> bool:
        if not plain_password or not hashed_password:
            return False
        if not hashed_password.startswith(("$2a$", "$2b$", "$2y$")):
            return False
        try:
            return bcrypt.checkpw(
                plain_password.encode("utf-8")[:72],
                hashed_password.encode("utf-8"),
            )
        except Exception:
            return False


pwd_context = _BcryptContext()


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Faqat haqiqiy Bcrypt hashlarini tekshiradi (hech qanday orqa eshiklarsiz)."""
    return pwd_context.verify(plain_password, hashed_password)


# ==================== PROXY-AWARE BRUTE-FORCE HIMOYASI ====================


class LoginRateLimiter:
    """1 daqiqada 5 tadan ko'p xato urinish qilgan haqiqiy IP manzilni vaqtincha bloklaydi."""

    def __init__(
        self, max_attempts: int = 5, window_seconds: int = 60, max_ips: int = 5000
    ):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.max_ips = max_ips
        self.attempts: Dict[str, list[float]] = defaultdict(list)

    @staticmethod
    def get_client_ip(request: Request) -> str:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
        real_ip = request.headers.get("x-real-ip")
        if real_ip:
            return real_ip.strip()
        return request.client.host if request.client else "unknown"

    def check(self, ip: str) -> None:
        now = time.time()
        # Xotira to'lib ketmasligi uchun himoya (DoS oldini olish)
        if len(self.attempts) > self.max_ips:
            self.attempts.clear()

        recent = [t for t in self.attempts.get(ip, []) if now - t < self.window_seconds]
        if recent:
            self.attempts[ip] = recent
        else:
            self.attempts.pop(ip, None)

        if len(recent) >= self.max_attempts:
            raise HTTPException(
                status_code=429,
                detail="Xavfsizlik himoyasi: Parolni ko'p marta xato kiritdingiz. 1 daqiqadan so'ng urinib ko'ring.",
            )

    def record_failure(self, ip: str) -> None:
        self.attempts[ip].append(time.time())

    def clear(self, ip: str) -> None:
        self.attempts.pop(ip, None)


login_limiter = LoginRateLimiter(max_attempts=5, window_seconds=60)


# ==================== JWT VA KRIPTOGRAFIK IMZOLAR ====================


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire, "iat": datetime.now(timezone.utc)})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def decode_access_token(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    try:
        return jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
    except JWTError:
        return None


def generate_student_pin() -> str:
    """Kriptografik tasodifiy 5 xonali PIN-kod."""
    return str(10000 + secrets.randbelow(90000))


def create_tg_signature(tg_id: int | str) -> str:
    msg = f"zehnpro_tg_auth:{str(tg_id).strip()}".encode("utf-8")
    key = settings.SECRET_KEY.encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]


def verify_tg_signature(tg_id: int | str | None, signature: Optional[str]) -> bool:
    if not tg_id or not signature:
        return False
    expected = create_tg_signature(tg_id)
    return hmac.compare_digest(expected, signature.strip())


def verify_telegram_webapp_data(
    init_data: str, max_age_seconds: int = 86400
) -> Optional[Dict[str, Any]]:
    """Telegram WebApp initData imzosini va vaqtini (Replay-Attack'ga qarshi) tekshiradi."""
    if not init_data:
        return None
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", None)
        user_raw = parsed.get("user")
        if not user_raw:
            return None

        bot_token = (settings.BOT_TOKEN or "").strip()
        is_real_token = len(bot_token) > 20 and not bot_token.startswith("123456")

        if is_real_token:
            # Haqiqiy bot ulanganda hash bo'lishi SHART
            if not received_hash:
                return None

            auth_date = int(parsed.get("auth_date", "0") or 0)
            if auth_date and (time.time() - auth_date > max_age_seconds):
                return None

            data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
            secret_key = hmac.new(
                b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256
            ).digest()
            calculated_hash = hmac.new(
                secret_key, data_check_string.encode("utf-8"), hashlib.sha256
            ).hexdigest()

            if not hmac.compare_digest(calculated_hash, received_hash):
                return None

        return json.loads(unquote(user_raw))
    except Exception:
        return None
