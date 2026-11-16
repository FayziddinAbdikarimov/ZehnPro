from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_superadmin
from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    create_access_token,
    create_tg_signature,
    decode_access_token,
    get_password_hash,
    login_limiter,
    verify_password,
    verify_tg_signature,
)
from app.models.center import Center

router = APIRouter(prefix="/api/auth", tags=["Authentication & Role Management"])


def _hash_pwd(password: str) -> str:
    return get_password_hash(password)


def _verify_pwd(plain: str, hashed: str) -> bool:
    return verify_password(plain, hashed)


async def _parse_request_data(request: Request) -> dict:
    """JSON, Form-data yoki Query-params formatidagi so'rovlarni 422 xatosiz o'qiydi."""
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
    if request.query_params:
        for k, v in request.query_params.items():
            data.setdefault(k, v)
    return data


def _extract_token_payload(request: Request) -> dict | None:
    """Header yoki Cookie ichidan JWT tokenni xavfsiz o'qib oladi."""
    token = None
    auth_header = request.headers.get("Authorization") or request.headers.get(
        "authorization"
    )
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()
    if not token:
        token = request.cookies.get("access_token") or request.cookies.get(
            "admin_token"
        )
    return decode_access_token(token) if token else None


def _set_auth_cookies(
    response: Response, request: Request, token: str, role: str
) -> None:
    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto") == "https"
        or "postgresql" in getattr(settings, "DATABASE_URL", "")
    )
    cookie_params = {
        "value": token,
        "httponly": True,
        "secure": is_https,
        "samesite": "lax",
        "max_age": 60 * 60 * 24 * 7,
    }
    response.set_cookie(key="access_token", **cookie_params)
    if role == "superadmin":
        response.set_cookie(key="admin_token", **cookie_params)


async def _assign_telegram_id_safely(
    db: AsyncSession, target_center: Center, new_tg_id: int | None
) -> None:
    """Telegram ID boshqa test yozuvida band bo'lsa, UniqueViolation bermasdan xavfsiz ko'chiradi."""
    if new_tg_id is None:
        target_center.owner_telegram_id = None
        return

    other_centers = (
        (
            await db.execute(
                select(Center).where(
                    Center.owner_telegram_id == new_tg_id,
                    Center.id != target_center.id,
                )
            )
        )
        .scalars()
        .all()
    )
    for oc in other_centers:
        oc.owner_telegram_id = None
    if other_centers:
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
            password_hash=get_password_hash(settings.ADMIN_PASSWORD),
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

    if not center or not verify_password(raw_password, center.password_hash):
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
    """Web-portal yoki Mini App orqali yangi O'quv Markazi (enterprise) yoki Repetitor (pro) ochish."""
    client_ip = login_limiter.get_client_ip(request)
    login_limiter.check(client_ip)

    data = await _parse_request_data(request)
    name = str(data.get("name") or "").strip()
    phone = str(data.get("phone") or "+998900000000").strip()
    clean_login = str(data.get("login") or data.get("username") or "").strip()
    raw_password = str(data.get("password") or "").strip()
    account_type = (
        str(data.get("account_type") or data.get("plan_type") or "enterprise")
        .strip()
        .lower()
    )
    raw_tg = str(data.get("owner_telegram_id") or data.get("tg_id") or "").strip()

    if not name or not clean_login or not raw_password:
        raise HTTPException(
            status_code=400,
            detail="Tashkilot/Ustoz nomi, login va parolni to'liq kiriting!",
        )
    if len(raw_password) < 4:
        raise HTTPException(
            status_code=400,
            detail="Parol kamida 4 ta belgidan iborat bo'lishi shart!",
        )

    plan = "enterprise" if account_type in ("enterprise", "center", "markaz") else "pro"
    trial_days = int(getattr(settings, "TRIAL_DAYS", 7))
    tg_id_int = int(raw_tg) if (raw_tg and raw_tg.lstrip("-").isdigit()) else None

    dup_login = (
        (await db.execute(select(Center).where(Center.login == clean_login)))
        .scalars()
        .first()
    )

    existing_tg_center = None
    if tg_id_int:
        existing_tg_center = (
            (
                await db.execute(
                    select(Center).where(Center.owner_telegram_id == tg_id_int)
                )
            )
            .scalars()
            .first()
        )

    if dup_login and (not existing_tg_center or dup_login.id != existing_tg_center.id):
        raise HTTPException(
            status_code=400,
            detail="Ushbu login band! Iltimos, boshqa login tanlang.",
        )

    if existing_tg_center and existing_tg_center.plan_type != "superadmin":
        center = existing_tg_center
        center.name = name
        center.phone = phone
        center.login = clean_login
        center.password_hash = get_password_hash(raw_password)
        center.plan_type = plan
        center.is_active = True
        if not center.subscription_until:
            center.subscription_until = datetime.now(timezone.utc) + timedelta(
                days=trial_days
            )
        center.updated_at = datetime.now(timezone.utc)
    else:
        center = Center(
            name=name,
            phone=phone,
            login=clean_login,
            password_hash=get_password_hash(raw_password),
            plan_type=plan,
            subscription_until=datetime.now(timezone.utc) + timedelta(days=trial_days),
            is_active=True,
        )
        db.add(center)
        await db.flush()
        if tg_id_int:
            await _assign_telegram_id_safely(db, center, tg_id_int)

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

    return {
        "status": "ok",
        "message": "Hisob muvaffaqiyatli yaratildi!",
        "role": "center",
        "plan_type": center.plan_type,
        "is_center": center.plan_type == "enterprise",
        "center_id": center.id,
        "name": center.name,
        "login": center.login,
        "owner_telegram_id": center.owner_telegram_id,
        "tg_sig": (
            create_tg_signature(center.owner_telegram_id)
            if center.owner_telegram_id
            else None
        ),
        "access_token": token,
    }


@router.api_route("/sync-account", methods=["POST", "PUT"])
async def sync_center_or_teacher_account(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Web Portal va Telegram Mini App o'rtasida hisobni sinxronlash."""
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

    if not center:
        tg_id = data.get("tg_id") or request.query_params.get("tg_id")
        tg_sig = data.get("tg_sig") or request.query_params.get("tg_sig")
        if tg_id and verify_tg_signature(tg_id, tg_sig):
            center = (
                (
                    await db.execute(
                        select(Center).where(Center.owner_telegram_id == int(tg_id))
                    )
                )
                .scalars()
                .first()
            )

    if not center:
        raise HTTPException(status_code=401, detail="Avtorizatsiya talab qilinadi!")

    if data.get("name") and str(data["name"]).strip():
        center.name = str(data["name"]).strip()
    if data.get("phone") and str(data["phone"]).strip():
        center.phone = str(data["phone"]).strip()

    new_login = str(data.get("login") or "").strip()
    if new_login and new_login != center.login:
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
        if len(new_pwd) < 4:
            raise HTTPException(
                status_code=400,
                detail="Parol kamida 4 ta belgidan iborat bo'lishi kerak!",
            )
        center.password_hash = get_password_hash(new_pwd)

    requested_plan = (
        str(data.get("plan_type") or data.get("account_type") or "").strip().lower()
    )
    if requested_plan in ("pro", "enterprise") and center.plan_type != "superadmin":
        center.plan_type = requested_plan

    if "owner_telegram_id" in data:
        raw_tg = str(data.get("owner_telegram_id") or "").strip()
        new_tg_int = int(raw_tg) if (raw_tg and raw_tg.lstrip("-").isdigit()) else None
        await _assign_telegram_id_safely(db, center, new_tg_int)

    center.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(center)

    return {
        "status": "ok",
        "message": "Hisob ma'lumotlari muvaffaqiyatli sinxronlandi!",
        "center": {
            "id": center.id,
            "name": center.name,
            "phone": center.phone,
            "login": center.login,
            "plan_type": center.plan_type,
            "is_center": center.plan_type == "enterprise",
            "owner_telegram_id": center.owner_telegram_id,
            "tg_sig": (
                create_tg_signature(center.owner_telegram_id)
                if center.owner_telegram_id
                else None
            ),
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

    if current_password:
        is_valid_current = (
            verify_password(current_password, admin.password_hash)
            or current_password == settings.ADMIN_PASSWORD
            or (new_password and current_password == new_password)
        )
        if not is_valid_current:
            raise HTTPException(
                status_code=400, detail="Joriy parol noto'g'ri kiritildi!"
            )

    raw_login = data.get("login") or data.get("username")
    if raw_login and str(raw_login).strip() != admin.login:
        new_login = str(raw_login).strip()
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
        admin.name = str(data["name"]).strip()
    if "phone" in data and data["phone"] is not None:
        admin.phone = str(data["phone"]).strip()

    raw_tg_field = (
        data.get("owner_telegram_id")
        if "owner_telegram_id" in data
        else data.get("telegram_id")
    )
    if raw_tg_field is not None:
        raw_tg = str(raw_tg_field).strip()
        new_tg_id = int(raw_tg) if (raw_tg and raw_tg.lstrip("-").isdigit()) else None
        await _assign_telegram_id_safely(db, admin, new_tg_id)

    if new_password:
        if len(new_password) < 4:
            raise HTTPException(
                status_code=400,
                detail="Yangi parol kamida 4 ta belgidan iborat bo'lishi shart!",
            )
        admin.password_hash = get_password_hash(new_password)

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
        redirect.delete_cookie("access_token")
        redirect.delete_cookie("admin_token")
        return redirect

    response.delete_cookie("access_token")
    response.delete_cookie("admin_token")
    return {"status": "ok", "message": "Tizimdan chiqildi"}
