from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_superadmin
from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    create_access_token,
    get_password_hash,
    login_limiter,
    verify_password,
)
from app.models.center import Center

router = APIRouter(prefix="/api/auth", tags=["Authentication & SuperAdmin Management"])


def _hash_pwd(password: str) -> str:
    return get_password_hash(password)


def _verify_pwd(plain: str, hashed: str) -> bool:
    return verify_password(plain, hashed)


async def _parse_request_data(request: Request) -> dict:
    """JSON, Form-data yoki Query-params formatidagi so'rovlarni xatosiz (422 siz) o'qiydi."""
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

    return {
        "status": "ok",
        "role": role,
        "plan_type": center.plan_type,
        "center_id": center.id,
        "name": center.name,
        "access_token": token,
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

    # Joriy parol bazadagi hashga, yangi parolga (2 marta bosilganda) yoki default parolga mos bo'lsa ruxsat beriladi:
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
        if raw_tg and raw_tg.lstrip("-").isdigit():
            new_tg_id = int(raw_tg)
            other_centers = (
                (
                    await db.execute(
                        select(Center).where(
                            Center.owner_telegram_id == new_tg_id,
                            Center.id != admin.id,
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
            admin.owner_telegram_id = new_tg_id
        else:
            admin.owner_telegram_id = None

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
