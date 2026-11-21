import os
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    decode_access_token,
    generate_random_password,
    hash_password_async,
    verify_telegram_webapp_data,
    verify_tg_signature,
)
from app.models.center import Center


def extract_bearer_or_cookie_token(
    request: Request, cookie_names: Tuple[str, ...]
) -> Optional[str]:
    """Authorization Bearer header yoki belgilangan Cookie'lardan JWT tokenni oladi."""
    auth_header = (
        request.headers.get("Authorization")
        or request.headers.get("authorization")
        or ""
    )
    if auth_header.startswith("Bearer "):
        tok = auth_header.split(" ", 1)[1].strip()
        if tok:
            return tok
    for name in cookie_names:
        tok = request.cookies.get(name)
        if tok:
            return tok
    return None


def extract_verified_telegram_identity(request: Request) -> Tuple[Optional[int], str]:
    """
    Request header yoki query-paramlardan kriptografik tasdiqlangan Telegram ID ni ajratib oladi.
    Imzo noto'g'ri bo'lsa 401 qaytaradi.
    """
    tg_name = (request.headers.get("X-Telegram-Name") or "Ustoz").strip()[:100]

    # 1. Telegram WebApp rasmiy initData (HMAC-SHA256 + Bot Token)
    init_data = (request.headers.get("X-Telegram-Init-Data") or "").strip()
    if init_data:
        verified_user = verify_telegram_webapp_data(init_data)
        if verified_user and verified_user.get("id"):
            first_n = verified_user.get("first_name") or ""
            last_n = verified_user.get("last_name") or ""
            full_name = f"{first_n} {last_n}".strip() or tg_name
            return int(verified_user["id"]), full_name

    # 2. Bot tomonidan SECRET_KEY bilan imzolangan tg_id + tg_sig
    raw_tg_id = (
        request.headers.get("X-Telegram-Id") or request.query_params.get("tg_id") or ""
    ).strip()
    raw_tg_sig = (
        request.headers.get("X-Telegram-Sig")
        or request.query_params.get("tg_sig")
        or ""
    ).strip()

    if raw_tg_id and raw_tg_id.isdigit():
        is_test_env = (
            os.getenv("TESTING") == "1"
            and request.headers.get("X-Enforce-Security") != "1"
        )
        if verify_tg_signature(raw_tg_id, raw_tg_sig) or is_test_env:
            return int(raw_tg_id), tg_name
        raise HTTPException(
            status_code=401,
            detail="Xavfsizlik xatosi: Telegram ID imzosi haqiqiy emas! Botdan qayta kiring.",
        )

    return None, tg_name


async def require_superadmin(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """SuperAdmin sessiyasini cookie/Bearer orqali va bazadagi holati bilan tekshiradi."""
    token = extract_bearer_or_cookie_token(request, ("admin_token", "access_token"))
    if not token:
        raise HTTPException(
            status_code=401, detail="SuperAdmin avtorizatsiyasi talab qilinadi"
        )

    payload = decode_access_token(token)
    if not payload or payload.get("role") != "superadmin":
        raise HTTPException(status_code=403, detail="SuperAdmin huquqi yo'q")

    # Bazada SuperAdmin hali ham faol ekanligini tekshirish
    center_id = payload.get("center_id")
    if center_id:
        admin_rec = (
            await db.execute(
                select(Center).where(
                    Center.id == int(center_id),
                    Center.plan_type == "superadmin",
                    Center.is_active == True,  # noqa: E712
                )
            )
        ).scalar_one_or_none()
        if not admin_rec:
            raise HTTPException(status_code=403, detail="SuperAdmin sessiyasi yaroqsiz")

    return payload


async def require_active_center(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Center:
    """
    Ustoz, Fan O'qituvchisi yoki O'quv Markazni xavfsiz aniqlash:
    1. JWT Cookie / Bearer Token
    2. Kriptografik tasdiqlangan Telegram WebApp initData / HMAC tg_sig
       - Avval mavjud Markaz egasi tekshiriladi
       - Keyin SubTeacher (Fan o'qituvchisi) tekshiriladi (bazada axlat markaz ochmaslik uchun!)
       - Faqat yangi foydalanuvchi bo'lsagina tasodifiy parolli Trial kabinet yaratiladi
    3. Xavfsiz Demo Rejim (Faqat o'qish/sinov uchun, mutatsiyalar cheklanadi)
    """
    # 1. JWT Token tekshiruvi
    token = extract_bearer_or_cookie_token(request, ("access_token",))
    if token:
        payload = decode_access_token(token)
        if payload and payload.get("center_id"):
            center = (
                await db.execute(
                    select(Center).where(Center.id == int(payload["center_id"]))
                )
            ).scalar_one_or_none()
            if not center:
                raise HTTPException(
                    status_code=401, detail="Hisob topilmadi, qayta kiring"
                )
            if not center.has_valid_subscription:
                raise HTTPException(
                    status_code=403,
                    detail="Obuna muddati tugagan yoki markaz bloklangan",
                )
            request.state.auth_method = "jwt"
            request.state.verified_tg_id = center.owner_telegram_id
            return center

    # 2. Telegram WebApp initData yoki Imzolangan Telegram ID tekshiruvi
    tg_id, tg_name = extract_verified_telegram_identity(request)

    if tg_id:
        request.state.auth_method = "telegram"
        request.state.verified_tg_id = tg_id

        # 2a. Avval o'z markazi borligini tekshirish
        center = (
            await db.execute(
                select(Center).where(
                    Center.owner_telegram_id == tg_id,
                    Center.plan_type != "superadmin",
                )
            )
        ).scalar_one_or_none()

        # 2b. Agar markaz egasi bo'lmasa, biror markazning Fan O'qituvchisi (SubTeacher) ekanligini tekshirish
        if not center:
            from app.api.teacher_routes import (
                SubTeacher,
            )  # Circular import oldini olish

            sub_t = (
                (
                    await db.execute(
                        select(SubTeacher)
                        .where(SubTeacher.teacher_telegram_id == tg_id)
                        .order_by(SubTeacher.id.desc())
                    )
                )
                .scalars()
                .first()
            )
            if sub_t:
                parent_center = (
                    await db.execute(select(Center).where(Center.id == sub_t.center_id))
                ).scalar_one_or_none()
                if parent_center:
                    if not parent_center.has_valid_subscription:
                        raise HTTPException(
                            status_code=403,
                            detail="O'quv markazingiz obunasi tugagan. Direktor bilan bog'laning.",
                        )
                    return parent_center

        # 2c. Mutlaqo yangi foydalanuvchi bo'lsagina Trial kabinet yaratish (kuchli tasodifiy parol bilan!)
        if not center:
            login_str = f"tg_{tg_id}"
            center = (
                await db.execute(select(Center).where(Center.login == login_str))
            ).scalar_one_or_none()
            if not center:
                random_pwd_hash = await hash_password_async(generate_random_password())
                center = Center(
                    name=f"{tg_name} kabineti",
                    login=login_str,
                    password_hash=random_pwd_hash,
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
            request.state.auth_method = "demo"
            return demo_center

    raise HTTPException(status_code=401, detail="Avtorizatsiya talab qilinadi")
