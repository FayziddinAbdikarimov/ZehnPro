import re
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    extract_bearer_or_cookie_token,
    extract_verified_telegram_identity,
    require_superadmin,
)
from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    create_access_token,
    create_tg_signature,
    decode_access_token,
    get_password_hash,
    hash_password_async,
    login_limiter,
    register_limiter,
    verify_password,
    verify_password_async,
    verify_tg_signature,
)
from app.models.center import Center

router = APIRouter(prefix="/api/auth", tags=["Authentication & Role Management"])

_LOGIN_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{3,50}$")


def _hash_pwd(password: str) -> str:
    return get_password_hash(password)


def _verify_pwd(plain: str, hashed: str) -> bool:
    return verify_password(plain, hashed)


async def _parse_request_data(request: Request) -> dict:
    """JSON yoki Form-data formatidagi so'rovlarni xavfsiz o'qiydi (parollarni URL query'dan qabul qilmaydi)."""
    data = {}
    try:
        body = await request.json()
        if isinstance(body, dict):
            data.update(body)
    except Exception:
        try:
            form = await request.form()
            data.update(dict(form))
        except Exception:
            pass
    return data


def _extract_token_payload(request: Request) -> dict | None:
    token = extract_bearer_or_cookie_token(request, ("access_token", "admin_token"))
    return decode_access_token(token) if token else None


def _set_auth_cookies(
    response: Response, request: Request, token: str, role: str
) -> None:
    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto") == "https"
        or settings.is_production
    )
    cookie_params = {
        "value": token,
        "httponly": True,
        "secure": is_https,
        "samesite": "lax",
        "max_age": 60 * 60 * 24 * 7,
        "path": "/",
    }
    response.set_cookie(key="access_token", **cookie_params)
    if role == "superadmin":
        response.set_cookie(key="admin_token", **cookie_params)


async def _safe_bind_telegram_id(
    db: AsyncSession,
    target_center: Center,
    new_tg_id: int | None,
    allow_reassign: bool = False,
) -> None:
    """
    Telegram ID ni boshqa markazdan (ayniqsa SuperAdmin'dan) o'g'irlashga yo'l qo'ymaydi.
    Faqat SuperAdmin o'zi uchun allow_reassign=True bera oladi.
    """
    if new_tg_id is None:
        target_center.owner_telegram_id = None
        return

    existing_owner = (
        (
            await db.execute(
                select(Center).where(
                    Center.owner_telegram_id == new_tg_id,
                    Center.id != target_center.id,
                )
            )
        )
        .scalars()
        .first()
    )

    if existing_owner:
        if not allow_reassign or existing_owner.plan_type == "superadmin":
            raise HTTPException(
                status_code=400,
                detail="Ushbu Telegram ID boshqa faol hisobga ulangan!",
            )
        existing_owner.owner_telegram_id = None
        await db.flush()

    target_center.owner_telegram_id = new_tg_id


async def get_or_create_superadmin_record(db: AsyncSession) -> Center:
    res = await db.execute(select(Center).where(Center.plan_type == "superadmin"))
    admin = res.scalars().first()
    if not admin:
        existing_login = (
            (
                await db.execute(
                    select(Center).where(Center.login == settings.ADMIN_LOGIN)
                )
            )
            .scalars()
            .first()
        )
        if existing_login:
            existing_login.plan_type = "superadmin"
            existing_login.is_active = True
            await db.commit()
            await db.refresh(existing_login)
            return existing_login

        admin = Center(
            name="ZehnPro Bosh Boshqaruv",
            phone=getattr(settings, "ADMIN_PHONE", "+998900000000"),
            login=settings.ADMIN_LOGIN,
            password_hash=await hash_password_async(settings.ADMIN_PASSWORD),
            plan_type="superadmin",
            is_active=True,
        )
        db.add(admin)
        await db.commit()
        await db.refresh(admin)
    return admin


@router.post("/login")
async def login(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    client_ip = login_limiter.get_client_ip(request)
    login_limiter.check(client_ip)

    data = await _parse_request_data(request)
    clean_login = str(data.get("login") or data.get("username") or "").strip()
    raw_password = str(data.get("password") or data.get("pwd") or "").strip()

    if not clean_login or not raw_password:
        raise HTTPException(status_code=400, detail="Login va parolni kiriting!")

    res = await db.execute(select(Center).where(Center.login == clean_login))
    center = res.scalars().first()

    if not center and clean_login == settings.ADMIN_LOGIN:
        center = await get_or_create_superadmin_record(db)

    is_valid = (
        await verify_password_async(raw_password, center.password_hash)
        if center
        else False
    )
    if not center or not is_valid:
        login_limiter.record_failure(client_ip)
        raise HTTPException(status_code=401, detail="Login yoki parol noto'g'ri!")

    if not center.is_active:
        raise HTTPException(status_code=403, detail="Ushbu hisob vaqtincha bloklangan!")

    login_limiter.clear(client_ip)

    role = "superadmin" if center.plan_type == "superadmin" else "center"
    token_data = {
        "sub": center.login,
        "center_id": center.id,
        "role": role,
        "plan_type": center.plan_type,
    }
    token = create_access_token(token_data)
    _set_auth_cookies(response, request, token, role)

    tg_sig = (
        create_tg_signature(center.owner_telegram_id)
        if center.owner_telegram_id
        else None
    )

    return {
        "status": "ok",
        "role": role,
        "plan_type": center.plan_type,
        "is_center": center.plan_type == "enterprise",
        "center_id": center.id,
        "name": center.name,
        "phone": center.phone,
        "login": center.login,
        "owner_telegram_id": center.owner_telegram_id,
        "tg_sig": tg_sig,
        "access_token": token,
    }


@router.post("/register")
async def register_account(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """
    Yangi O'quv Markazi yoki Repetitor hisobini xavfsiz ro'yxatdan o'tkazish.
    - Mavjud hisoblarni hech qachon qayta yozmaydi (Account Takeover 100% yopildi).
    - Yangi hisob faqat TRIAL_DAYS (7 kun) sinov muddati bilan ochiladi.
    - Telegram ID faqat band bo'lmagan taqdirda va tekshirilgandan keyin bog'lanadi.
    """
    client_ip = register_limiter.get_client_ip(request)
    register_limiter.hit(client_ip)

    data = await _parse_request_data(request)
    name = str(data.get("name") or "").strip()
    phone = str(data.get("phone") or "").strip() or "+998900000000"
    clean_login = str(data.get("login") or data.get("username") or "").strip()
    raw_password = str(data.get("password") or "").strip()
    raw_tg = str(data.get("owner_telegram_id") or data.get("tg_id") or "").strip()

    if not name or not clean_login or not raw_password:
        raise HTTPException(
            status_code=400,
            detail="Markaz/Ustoz nomi, login va parolni to'liq kiriting!",
        )
    if len(name) > 150:
        raise HTTPException(
            status_code=400, detail="Markaz nomi juda uzun (maks. 150 belgi)"
        )
    if not _LOGIN_PATTERN.match(clean_login):
        raise HTTPException(
            status_code=400,
            detail="Login 3–50 belgi, faqat lotin harflari, raqamlar va _ . - dan iborat bo'lishi kerak!",
        )
    if len(raw_password) < 6:
        raise HTTPException(
            status_code=400,
            detail="Xavfsizlik uchun parol kamida 6 ta belgidan iborat bo'lishi shart!",
        )

    dup_login = (
        (await db.execute(select(Center).where(Center.login == clean_login)))
        .scalars()
        .first()
    )
    if dup_login:
        raise HTTPException(
            status_code=400,
            detail="Ushbu login band! Iltimos, boshqa login tanlang.",
        )

    # Telegram ID ni xavfsiz tekshirish (agar boshqa hisobda band bo'lsa, darhol rad etiladi)
    tg_id_int: int | None = None
    verified_tg_id, _ = extract_verified_telegram_identity(request)
    if verified_tg_id:
        tg_id_int = verified_tg_id
    elif raw_tg and raw_tg.isdigit():
        tg_id_int = int(raw_tg)

    if tg_id_int is not None:
        existing_tg_owner = (
            (
                await db.execute(
                    select(Center).where(Center.owner_telegram_id == tg_id_int)
                )
            )
            .scalars()
            .first()
        )
        if existing_tg_owner:
            raise HTTPException(
                status_code=400,
                detail="Ushbu Telegram ID allaqachon boshqa hisobga ulangan! Mavjud hisobingizga kiring.",
            )

    # 7 kunlik bepul sinov davri: markaz portalidan ochilganda 7 kunlik sinov muddati beriladi
    trial_days = int(getattr(settings, "TRIAL_DAYS", 7))
    pwd_hash = await hash_password_async(raw_password)

    center = Center(
        name=name,
        phone=phone[:30],
        login=clean_login,
        password_hash=pwd_hash,
        owner_telegram_id=tg_id_int,
        plan_type="trial",
        subscription_until=datetime.now(timezone.utc) + timedelta(days=trial_days),
        is_active=True,
    )
    db.add(center)
    await db.commit()
    await db.refresh(center)

    token_data = {
        "sub": center.login,
        "center_id": center.id,
        "role": "center",
        "plan_type": center.plan_type,
    }
    token = create_access_token(token_data)
    _set_auth_cookies(response, request, token, "center")

    # Faqat haqiqiy kriptografik tasdiqlangan Telegram foydalanuvchisigagina tg_sig qaytariladi
    safe_tg_sig = (
        create_tg_signature(center.owner_telegram_id)
        if (center.owner_telegram_id and verified_tg_id == center.owner_telegram_id)
        else None
    )

    return {
        "status": "ok",
        "message": f"Hisob yaratildi! Sizga {trial_days} kunlik bepul sinov berildi.",
        "role": "center",
        "plan_type": center.plan_type,
        "is_center": False,
        "center_id": center.id,
        "name": center.name,
        "login": center.login,
        "owner_telegram_id": center.owner_telegram_id,
        "tg_sig": safe_tg_sig,
        "access_token": token,
    }


@router.api_route("/sync-account", methods=["POST", "PUT"])
async def sync_center_or_teacher_account(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Markaz profilini xavfsiz tahrirlash:
    - Tarifni (plan_type) foydalanuvchi o'zi o'zgartira olmaydi (faqat SuperAdmin).
    - Demo hisobini o'zgartirish taqiqlangan.
    - Boshqa markaz yoki SuperAdmin Telegram ID sini tortib olish taqiqlangan.
    """
    data = await _parse_request_data(request)
    user_payload = _extract_token_payload(request)
    center = None

    if user_payload and user_payload.get("center_id"):
        center = (
            (
                await db.execute(
                    select(Center).where(Center.id == int(user_payload["center_id"]))
                )
            )
            .scalars()
            .first()
        )

    verified_tg_id, _ = extract_verified_telegram_identity(request)
    if not center and verified_tg_id:
        center = (
            (
                await db.execute(
                    select(Center).where(
                        Center.owner_telegram_id == verified_tg_id,
                        Center.plan_type != "superadmin",
                    )
                )
            )
            .scalars()
            .first()
        )

    if not center:
        raise HTTPException(status_code=401, detail="Avtorizatsiya talab qilinadi!")

    if center.login == "demo":
        raise HTTPException(
            status_code=403,
            detail="Demo hisobining kirish sozlamalarini o'zgartirib bo'lmaydi!",
        )

    if data.get("name") and str(data["name"]).strip():
        center.name = str(data["name"]).strip()[:150]
    if "phone" in data and data["phone"] is not None:
        center.phone = str(data["phone"]).strip()[:30]

    new_login = str(data.get("login") or "").strip()
    if new_login and new_login != center.login:
        if not _LOGIN_PATTERN.match(new_login):
            raise HTTPException(
                status_code=400,
                detail="Login 3–50 belgi, faqat lotin harflari, raqamlar va _ . - bo'lishi kerak!",
            )
        dup = (
            (
                await db.execute(
                    select(Center).where(
                        Center.login == new_login, Center.id != center.id
                    )
                )
            )
            .scalars()
            .first()
        )
        if dup:
            raise HTTPException(
                status_code=400, detail="Ushbu login band, boshqa login tanlang!"
            )
        center.login = new_login

    new_pwd = str(data.get("new_password") or data.get("password") or "").strip()
    if new_pwd:
        if len(new_pwd) < 6:
            raise HTTPException(
                status_code=400,
                detail="Parol kamida 6 ta belgidan iborat bo'lishi kerak!",
            )
        center.password_hash = await hash_password_async(new_pwd)

    # DIQQAT: plan_type foydalanuvchi tomonidan o'zgartirilmaydi! (Privilege Escalation yopildi)

    if "owner_telegram_id" in data:
        raw_tg = str(data.get("owner_telegram_id") or "").strip()
        new_tg_int = int(raw_tg) if (raw_tg and raw_tg.isdigit()) else None
        if new_tg_int != center.owner_telegram_id:
            await _safe_bind_telegram_id(db, center, new_tg_int, allow_reassign=False)

    center.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(center)

    return {
        "status": "ok",
        "message": "Hisob ma'lumotlari muvaffaqiyatli saqlandi!",
        "center": {
            "id": center.id,
            "name": center.name,
            "phone": center.phone,
            "login": center.login,
            "plan_type": center.plan_type,
            "is_center": center.plan_type == "enterprise",
            "owner_telegram_id": center.owner_telegram_id,
        },
    }


@router.get("/admin-profile")
async def get_admin_profile(
    admin_payload: dict = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    admin = await get_or_create_superadmin_record(db)
    return {
        "status": "ok",
        "profile": {
            "name": admin.name,
            "login": admin.login,
            "phone": admin.phone,
            "owner_telegram_id": admin.owner_telegram_id,
        },
    }


@router.put("/admin-profile")
async def update_admin_profile(
    request: Request,
    admin_payload: dict = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    admin = await get_or_create_superadmin_record(db)
    data = await _parse_request_data(request)

    current_password = str(
        data.get("current_password") or data.get("old_password") or ""
    ).strip()
    new_password = str(data.get("new_password") or data.get("password") or "").strip()

    # Joriy parol har doim MAJBURIY va faqat bazadagi Bcrypt hash bilan tekshiriladi
    if not current_password:
        raise HTTPException(
            status_code=400,
            detail="O'zgarishlarni tasdiqlash uchun joriy parolni kiriting!",
        )
    if not await verify_password_async(current_password, admin.password_hash):
        raise HTTPException(status_code=400, detail="Joriy parol noto'g'ri kiritildi!")

    raw_login = data.get("login") or data.get("username")
    if raw_login and str(raw_login).strip() != admin.login:
        new_login = str(raw_login).strip()
        if not _LOGIN_PATTERN.match(new_login):
            raise HTTPException(status_code=400, detail="Login formati noto'g'ri!")
        dup = (
            (
                await db.execute(
                    select(Center).where(
                        Center.login == new_login, Center.id != admin.id
                    )
                )
            )
            .scalars()
            .first()
        )
        if dup:
            raise HTTPException(status_code=400, detail="Bu login allaqachon band!")
        admin.login = new_login

    if data.get("name") and str(data["name"]).strip():
        admin.name = str(data["name"]).strip()[:150]
    if "phone" in data and data["phone"] is not None:
        admin.phone = str(data["phone"]).strip()[:30]

    raw_tg_field = (
        data.get("owner_telegram_id")
        if "owner_telegram_id" in data
        else data.get("telegram_id")
    )
    if raw_tg_field is not None:
        raw_tg = str(raw_tg_field).strip()
        new_tg_id = int(raw_tg) if (raw_tg and raw_tg.isdigit()) else None
        await _safe_bind_telegram_id(db, admin, new_tg_id, allow_reassign=True)

    if new_password:
        if len(new_password) < 6:
            raise HTTPException(
                status_code=400,
                detail="Yangi parol kamida 6 ta belgidan iborat bo'lishi shart!",
            )
        admin.password_hash = await hash_password_async(new_password)

    admin.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(admin)

    return {
        "status": "ok",
        "message": "SuperAdmin profili muvaffaqiyatli yangilandi!",
        "profile": {
            "name": admin.name,
            "login": admin.login,
            "phone": admin.phone,
            "owner_telegram_id": admin.owner_telegram_id,
        },
    }


@router.api_route("/logout", methods=["GET", "POST"])
async def logout(request: Request, response: Response):
    accept = request.headers.get("accept", "")
    if request.method == "GET" and "text/html" in accept:
        redirect = RedirectResponse(url="/superadmin", status_code=302)
        redirect.delete_cookie("access_token", path="/")
        redirect.delete_cookie("admin_token", path="/")
        return redirect

    response.delete_cookie("access_token", path="/")
    response.delete_cookie("admin_token", path="/")
    return {"status": "ok", "message": "Tizimdan chiqildi"}
