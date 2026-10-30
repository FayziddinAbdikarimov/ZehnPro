from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import unquote
import json

from fastapi import Cookie, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import decode_access_token, get_password_hash
from app.models.center import Center


def _extract_tg_user_from_request(request: Request) -> tuple[Optional[int], Optional[str]]:
    """Header yoki Query'dan Telegram ID va ismni ajratib oladi."""
    # 1. To'g'ridan-to'g'ri Header yoki Query orqali
    raw_id = request.headers.get("X-Telegram-Id") or request.query_params.get("tg_id")
    raw_name = request.headers.get("X-Telegram-Name") or request.query_params.get("tg_name")
    if raw_id and str(raw_id).isdigit():
        return int(raw_id), raw_name

    # 2. Telegram WebApp initData satri orqali
    init_data = request.headers.get("X-Telegram-Init-Data") or request.query_params.get("initData")
    if init_data:
        for part in init_data.split("&"):
            if part.startswith("user="):
                try:
                    user_obj = json.loads(unquote(part[5:]))
                    tg_id = user_obj.get("id")
                    first_name = user_obj.get("first_name", "")
                    last_name = user_obj.get("last_name", "")
                    full_name = f"{first_name} {last_name}".strip()
                    if tg_id:
                        return int(tg_id), full_name
                except Exception:
                    pass
    return None, None


async def get_current_center(
    request: Request,
    access_token: Optional[str] = Cookie(default=None),
    db: AsyncSession = Depends(get_db),
) -> Optional[Center]:
    """JWT token yoki Telegram ID orqali ustozning shaxsiy markazini aniqlaydi."""
    # 1-usul: JWT Token (Cookie yoki Authorization Bearer)
    token = access_token
    if not token:
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ")[1]

    if token:
        payload = decode_access_token(token)
        if payload and payload.get("center_id"):
            result = await db.execute(
                select(Center).where(Center.id == int(payload["center_id"]))
            )
            center = result.scalar_one_or_none()
            if center:
                return center

    # 2-usul: Telegram ID orqali izolyatsiya (Har bir ustozga alohida kabinet)
    tg_id, tg_name = _extract_tg_user_from_request(request)
    if tg_id:
        result = await db.execute(
            select(Center).where(Center.owner_telegram_id == tg_id)
        )
        center = result.scalar_one_or_none()
        if center:
            return center

        # Agar bu Telegram ID bazada hali yo'q bo'lsa, yangi shaxsiy Center ochamiz
        login_str = f"tg_{tg_id}"
        existing_login = await db.execute(
            select(Center).where(Center.login == login_str)
        )
        center = existing_login.scalar_one_or_none()
        if not center:
            center_title = f"{tg_name} kabineti" if tg_name else f"Ustoz #{tg_id}"
            center = Center(
                name=center_title,
                login=login_str,
                password_hash=get_password_hash(str(tg_id)),
                owner_telegram_id=tg_id,
                plan_type="pro",
                is_active=True,
                subscription_until=datetime.utcnow() + timedelta(days=365),
            )
            db.add(center)
            await db.commit()
            await db.refresh(center)
        return center

    # 3-usul: Faqat Telegram ID yo'q bo'lganda (kompyuter brauzerida) demo rejim
    if settings.DEBUG and request.headers.get("X-Demo-Mode") == "true":
        result = await db.execute(select(Center).where(Center.login == "demo"))
        return result.scalar_one_or_none()

    return None


async def require_active_center(
    center: Optional[Center] = Depends(get_current_center),
) -> Center:
    """Faol obunaga ega o'quv markaz yoki repetitorni talab qiladi."""
    if not center:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Avtorizatsiya talab qilinadi. Bot orqali qayta kiring.",
        )
    if not center.has_valid_subscription:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Obuna muddati tugagan! SuperAdminga murojaat qiling.",
        )
    return center


async def require_superadmin(
    request: Request,
    admin_token: Optional[str] = Cookie(default=None),
) -> dict:
    """Desktop SuperAdmin paneli uchun himoya."""
    token = admin_token
    if not token:
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ")[1]

    if not token:
        raise HTTPException(status_code=401, detail="SuperAdmin tizimga kirmagan")

    payload = decode_access_token(token)
    if not payload or payload.get("role") != "superadmin":
        raise HTTPException(status_code=403, detail="Ruxsat yo'q (Faqat SuperAdmin)")
    return payload