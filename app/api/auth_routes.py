from typing import Any, Dict, Optional
from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_superadmin
from app.core import security as sec_module
from app.core.config import settings
from app.core.database import get_db
from app.models.center import Center

router = APIRouter(prefix="/api/auth", tags=["Auth & Admin Profile"])


def _verify_pwd(plain: str, hashed: str) -> bool:
    """Parolni xavfsiz tekshirish."""
    if hasattr(sec_module, "verify_password"):
        try:
            return sec_module.verify_password(plain, hashed)
        except Exception:
            pass
    return sec_module.get_password_hash(plain) == hashed


async def get_or_create_superadmin_record(db: AsyncSession) -> Center:
    """Bazadan SuperAdmin profilini topadi yoki dastlabki holatda yaratadi."""
    res = await db.execute(select(Center).where(Center.plan_type == "superadmin"))
    admin_rec = res.scalar_one_or_none()
    if admin_rec:
        return admin_rec

    default_login = getattr(settings, "ADMIN_LOGIN", "admin")
    default_pass = getattr(settings, "ADMIN_PASSWORD", "admin123")

    # Agar login band bo'lsa, superadmin_ tizim nomidan foydalaniladi
    existing = (
        await db.execute(select(Center).where(Center.login == default_login))
    ).scalar_one_or_none()
    final_login = default_login if not existing else f"super_{default_login}"

    admin_rec = Center(
        name="SuperAdmin",
        phone="+998996676497",
        login=final_login,
        password_hash=sec_module.get_password_hash(default_pass),
        plan_type="superadmin",
        is_active=True,
    )
    db.add(admin_rec)
    await db.commit()
    await db.refresh(admin_rec)
    return admin_rec


@router.post("/login")
async def login_endpoint(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """SuperAdmin va Markazlar uchun kirish."""
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        data = await request.json()
        login = (data.get("login") or "").strip()
        password = (data.get("password") or "").strip()
    else:
        form = await request.form()
        login = str(form.get("login") or "").strip()
        password = str(form.get("password") or "").strip()

    if not login or not password:
        raise HTTPException(status_code=400, detail="Login va parol kiritilishi shart")

    admin_rec = await get_or_create_superadmin_record(db)

    # 1. SuperAdmin tekshiruvi
    if login == admin_rec.login and _verify_pwd(password, admin_rec.password_hash):
        token = sec_module.create_access_token(
            {"role": "superadmin", "sub": admin_rec.login}
        )
        response.set_cookie(
            key="admin_token",
            value=token,
            httponly=True,
            max_age=60 * 60 * 24 * 7,
            samesite="lax",
        )
        return {"status": "ok", "role": "superadmin", "access_token": token}

    # 2. O'quv markaz / Ustoz tekshiruvi
    res = await db.execute(
        select(Center).where(Center.login == login, Center.plan_type != "superadmin")
    )
    center = res.scalar_one_or_none()
    if not center or not _verify_pwd(password, center.password_hash):
        raise HTTPException(status_code=401, detail="Login yoki parol noto'g'ri!")

    token = sec_module.create_access_token(
        {"role": "center", "center_id": center.id, "sub": center.login}
    )
    response.set_cookie(
        key="access_token",
        value=token,
        httponly=True,
        max_age=60 * 60 * 24 * 7,
        samesite="lax",
    )
    return {"status": "ok", "role": "center", "access_token": token}


@router.get("/logout")
async def logout_endpoint(response: Response):
    response.delete_cookie("admin_token")
    response.delete_cookie("access_token")
    return {"status": "ok"}


@router.get("/admin-profile")
async def get_superadmin_profile(
    _: dict = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    """SuperAdmin shaxsiy profil ma'lumotlarini olish."""
    admin_rec = await get_or_create_superadmin_record(db)
    return {
        "name": admin_rec.name,
        "login": admin_rec.login,
        "phone": admin_rec.phone or "",
        "owner_telegram_id": admin_rec.owner_telegram_id or "",
    }


@router.put("/admin-profile")
async def update_superadmin_profile(
    response: Response,
    payload: Dict[str, Any] = Body(...),
    _: dict = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    """SuperAdmin login, parol va Telegram ID ma'lumotlarini botni uzmasdan yangilash."""
    admin_rec = await get_or_create_superadmin_record(db)

    current_password = (payload.get("current_password") or "").strip()
    if not current_password or not _verify_pwd(current_password, admin_rec.password_hash):
        raise HTTPException(status_code=400, detail="Joriy parol noto'g'ri kiritildi!")

    new_login = (payload.get("login") or "").strip()
    if not new_login:
        raise HTTPException(status_code=400, detail="Yangi login bo'sh bo'lishi mumkin emas!")

    if new_login != admin_rec.login:
        dup = (
            await db.execute(select(Center).where(Center.login == new_login))
        ).scalar_one_or_none()
        if dup:
            raise HTTPException(status_code=400, detail="Bu login bazada band!")
        admin_rec.login = new_login

    admin_rec.name = (payload.get("name") or admin_rec.name).strip()
    admin_rec.phone = (payload.get("phone") or "").strip()

    raw_tg = str(payload.get("owner_telegram_id") or "").strip()
    if raw_tg.isdigit():
        admin_rec.owner_telegram_id = int(raw_tg)
    elif raw_tg == "":
        admin_rec.owner_telegram_id = None

    new_password = (payload.get("new_password") or "").strip()
    if new_password:
        if len(new_password) < 5:
            raise HTTPException(
                status_code=400, detail="Yangi parol kamida 5 ta belgidan iborat bo'lishi shart!"
            )
        admin_rec.password_hash = sec_module.get_password_hash(new_password)

    await db.commit()
    await db.refresh(admin_rec)

    # Sessiya uzilib qolmasligi uchun yangi token yozamiz
    new_token = sec_module.create_access_token(
        {"role": "superadmin", "sub": admin_rec.login}
    )
    response.set_cookie(
        key="admin_token",
        value=new_token,
        httponly=True,
        max_age=60 * 60 * 24 * 7,
        samesite="lax",
    )

    return {
        "status": "ok",
        "message": "SuperAdmin profili va xavfsizlik sozlamalari yangilandi!",
        "profile": {
            "name": admin_rec.name,
            "login": admin_rec.login,
            "phone": admin_rec.phone or "",
            "owner_telegram_id": admin_rec.owner_telegram_id or "",
        },
    }