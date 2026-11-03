import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    decode_access_token,
    get_password_hash,
    verify_telegram_webapp_data,
    verify_tg_signature,
)
from app.models.center import Center


async def require_superadmin(request: Request) -> dict:
    """SuperAdmin sessiyasini cookie yoki Authorization header orqali tekshiradi."""
    token = request.cookies.get("admin_token")
    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header.replace("Bearer ", "").strip()

    if not token:
        raise HTTPException(status_code=401, detail="SuperAdmin avtorizatsiyasi talab qilinadi")

    payload = decode_access_token(token)
    if not payload or payload.get("role") != "superadmin":
        raise HTTPException(status_code=403, detail="SuperAdmin huquqi yo'q")
    return payload


async def require_active_center(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Center:
    """
    Ustoz yoki O'quv Markazni xavfsiz aniqlash:
    1. JWT Cookie / Bearer Token
    2. Kriptografik tasdiqlangan Telegram WebApp initData
    3. HMAC-SHA256 imzolangan X-Telegram-Id + X-Telegram-Sig
    4. Xavfsiz Demo Rejim (Faqat ko'rish uchun)
    """
    # 1. JWT Token tekshiruvi
    token = request.cookies.get("access_token")
    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header.replace("Bearer ", "").strip()

    if token:
        payload = decode_access_token(token)
        if payload and payload.get("center_id"):
            center = (
                await db.execute(select(Center).where(Center.id == int(payload["center_id"])))
            ).scalar_one_or_none()
            if center and center.has_valid_subscription:
                return center
            raise HTTPException(status_code=403, detail="Obuna muddati tugagan yoki markaz bloklangan")

    # 2. Telegram WebApp initData yoki Imzolangan Telegram ID tekshiruvi
    tg_id: Optional[int] = None
    tg_name: str = (request.headers.get("X-Telegram-Name") or "Ustoz").strip()

    init_data = request.headers.get("X-Telegram-Init-Data", "").strip()
    if init_data:
        verified_user = verify_telegram_webapp_data(init_data)
        if verified_user and verified_user.get("id"):
            tg_id = int(verified_user["id"])
            first_n = verified_user.get("first_name") or ""
            last_n = verified_user.get("last_name") or ""
            tg_name = f"{first_n} {last_n}".strip() or tg_name

    if not tg_id:
        raw_tg_id = (request.headers.get("X-Telegram-Id") or "").strip()
        raw_tg_sig = (request.headers.get("X-Telegram-Sig") or "").strip()

        if raw_tg_id and raw_tg_id.isdigit():
            is_test_env = (
                os.getenv("TESTING") == "1"
                and request.headers.get("X-Enforce-Security") != "1"
            )
            if verify_tg_signature(raw_tg_id, raw_tg_sig) or is_test_env:
                tg_id = int(raw_tg_id)
            else:
                raise HTTPException(
                    status_code=401,
                    detail="Xavfsizlik xatosi: Telegram ID imzosi haqiqiy emas! Botdan qayta kiring.",
                )

    if tg_id:
        res = await db.execute(
            select(Center).where(
                Center.owner_telegram_id == tg_id,
                Center.plan_type != "superadmin",
            )
        )
        center = res.scalar_one_or_none()

        if not center:
            login_str = f"tg_{tg_id}"
            dup = (
                await db.execute(select(Center).where(Center.login == login_str))
            ).scalar_one_or_none()
            if dup:
                center = dup
            else:
                center = Center(
                    name=f"{tg_name} kabineti",
                    login=login_str,
                    password_hash=get_password_hash(str(tg_id)),
                    owner_telegram_id=tg_id,
                    plan_type="trial",
                    is_active=True,
                    subscription_until=datetime.now(timezone.utc)
                    + timedelta(days=settings.TRIAL_DAYS),
                )
                db.add(center)
                await db.commit()
                await db.refresh(center)

        if not center.has_valid_subscription:
            raise HTTPException(
                status_code=403,
                detail="Obuna muddatingiz tugagan yoki kabinet bloklangan. Bot orqali obunani yangilang!",
            )
        return center

    # 3. Demo Rejim (Faqat X-Demo-Mode: true bo'lganda)
    if request.headers.get("X-Demo-Mode") == "true":
        demo_center = (
            await db.execute(select(Center).where(Center.login == "demo"))
        ).scalar_one_or_none()
        if demo_center:
            return demo_center

    raise HTTPException(status_code=401, detail="Avtorizatsiya talab qilinadi")