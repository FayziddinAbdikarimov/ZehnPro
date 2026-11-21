import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from urllib.parse import parse_qsl, quote, unquote

import bcrypt
from fastapi import HTTPException, Request
from jose import JWTError, jwt

from app.core.config import settings

# ==================== TOZA BCRYPT ADAPTER (ASYNC + SYNC) ====================


class _BcryptContext:
    """Toza Bcrypt qobig'i (passlib'siz, Python 3.12+ to'liq mos)."""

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
    return pwd_context.verify(plain_password, hashed_password)


async def hash_password_async(password: str) -> str:
    """Event-loop'ni bloklamasdan parolni alohida oqimda xeshlaydi."""
    return await asyncio.to_thread(pwd_context.hash, password)


async def verify_password_async(plain_password: str, hashed_password: str) -> bool:
    """Event-loop'ni bloklamasdan parolni alohida oqimda tekshiradi."""
    return await asyncio.to_thread(pwd_context.verify, plain_password, hashed_password)


def generate_random_password(length: int = 32) -> str:
    """Telegram orqali avto-ochilgan kabinetlar uchun buzib bo'lmas tasodifiy parol."""
    return secrets.token_urlsafe(length)


# ==================== PROXY-AWARE RATE LIMITER ====================


class RateLimiter:
    """Brute-force va spam hujumlaridan himoya qiluvchi umumiy cheklovchi."""

    def __init__(
        self,
        max_attempts: int = 5,
        window_seconds: int = 60,
        max_keys: int = 10000,
        error_detail: str = "Juda ko'p urinish. 1 daqiqadan so'ng qayta urinib ko'ring.",
    ):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self.error_detail = error_detail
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

    def _prune(self, key: str, now: float) -> list[float]:
        if len(self.attempts) > self.max_keys:
            self.attempts.clear()
        recent = [
            t for t in self.attempts.get(key, []) if now - t < self.window_seconds
        ]
        if recent:
            self.attempts[key] = recent
        else:
            self.attempts.pop(key, None)
        return recent

    def check(self, key: str) -> None:
        now = time.time()
        recent = self._prune(key, now)
        if len(recent) >= self.max_attempts:
            raise HTTPException(status_code=429, detail=self.error_detail)

    def hit(self, key: str) -> None:
        """Har bir so'rovni darhol hisobga oladi (public PIN va register uchun)."""
        now = time.time()
        recent = self._prune(key, now)
        if len(recent) >= self.max_attempts:
            raise HTTPException(status_code=429, detail=self.error_detail)
        self.attempts[key].append(now)

    def record_failure(self, key: str) -> None:
        self.attempts[key].append(time.time())

    def clear(self, key: str) -> None:
        self.attempts.pop(key, None)


# Eski nomlar bilan moslik uchun alias
LoginRateLimiter = RateLimiter

login_limiter = RateLimiter(
    max_attempts=5,
    window_seconds=60,
    error_detail="Xavfsizlik himoyasi: Login/parolni ko'p marta xato kiritdingiz. 1 daqiqadan so'ng urinib ko'ring.",
)

register_limiter = RateLimiter(
    max_attempts=5,
    window_seconds=300,
    error_detail="Juda ko'p ro'yxatdan o'tish so'rovi. 5 daqiqadan so'ng urinib ko'ring.",
)

pin_limiter = RateLimiter(
    max_attempts=15,
    window_seconds=60,
    error_detail="Juda ko'p PIN tekshiruvi. 1 daqiqadan so'ng qayta urinib ko'ring.",
)


# ==================== JWT VA KRIPTOGRAFIK IMZOLAR ====================


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    now = datetime.now(timezone.utc)
    expire = now + (
        expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire, "iat": now})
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
    """
    Telegram WebApp initData imzosini (HMAC-SHA256) va auth_date vaqtini qat'iy tekshiradi.
    BOT_TOKEN bo'lmaganda hech qachon imzosiz ma'lumotni qabul qilmaydi!
    """
    if not init_data:
        return None
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", None)
        user_raw = parsed.get("user")
        if not user_raw:
            return None

        bot_token = (settings.BOT_TOKEN or "").strip()
        is_real_token = (
            len(bot_token) > 20
            and ":" in bot_token
            and not bot_token.startswith("123456")
        )

        # Faqat unit-test rejimida botsiz ishlashga ruxsat beriladi
        if not is_real_token:
            if os.getenv("TESTING") == "1":
                return json.loads(unquote(user_raw))
            return None

        if not received_hash:
            return None

        auth_date_raw = parsed.get("auth_date", "")
        if not auth_date_raw or not str(auth_date_raw).isdigit():
            return None

        auth_date = int(auth_date_raw)
        now_ts = time.time()
        # Kelajakdagi soxta vaqt yoki eskirgan sessiya (Replay-Attack himoyasi)
        if (now_ts - auth_date > max_age_seconds) or (auth_date - now_ts > 300):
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


# ==================== XAVFSIZ HTTP FAYL NOMI (KIRILL / O'ZBEKCHA) ====================


def build_content_disposition(prefix: str, raw_name: str, ext: str = "pdf") -> str:
    """
    Kirill va maxsus belgili ismlarda UnicodeEncodeError va Header Injection bermaydigan
    RFC 5987 standartidagi Content-Disposition sarlavhasi.
    """
    clean_utf8 = (
        re.sub(r'[\r\n"\\/]+', "_", str(raw_name or "hisobot")).strip() or "hisobot"
    )
    ascii_fallback = re.sub(r"[^A-Za-z0-9_-]+", "_", clean_utf8).strip("_") or "hisobot"
    full_utf8 = f"{prefix}_{clean_utf8}.{ext}"
    full_ascii = f"{prefix}_{ascii_fallback}.{ext}"
    return f"inline; filename=\"{full_ascii}\"; filename*=UTF-8''{quote(full_utf8)}"
