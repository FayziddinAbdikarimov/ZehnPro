from fastapi import APIRouter, Depends, Form, HTTPException, Response
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    create_access_token,
    verify_password,
    verify_telegram_webapp_data,
)
from app.models.center import Center

router = APIRouter(prefix="/api/auth", tags=["Auth"])


@router.post("/login")
async def login_center(
    login: str = Form(...),
    password: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    """Вход в систему по логину и паролю (для центров и SuperAdmin)."""
    # 1. Проверка входа SuperAdmin
    if login == settings.SUPERADMIN_LOGIN and password == settings.SUPERADMIN_PASSWORD:
        token = create_access_token({"role": "superadmin", "login": login})
        response = JSONResponse({"status": "ok", "redirect": "/superadmin"})
        response.set_cookie(key="admin_token", value=token, httponly=True, max_age=604800)
        return response

    # 2. Проверка входа учебного центра / репетитора
    result = await db.execute(select(Center).where(Center.login == login.strip()))
    center = result.scalar_one_or_none()

    if not center or not verify_password(password, center.password_hash):
        raise HTTPException(status_code=400, detail="Login yoki parol noto'g'ri!")

    if not center.has_valid_subscription:
        raise HTTPException(status_code=403, detail="Markaz obunasi faol emas!")

    token = create_access_token({"center_id": center.id, "role": "center"})
    response = JSONResponse({"status": "ok", "redirect": "/dashboard"})
    response.set_cookie(key="access_token", value=token, httponly=True, max_age=604800)
    return response


@router.post("/telegram-webapp")
async def telegram_webapp_login(
    init_data: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    """Автоматический вход в 1 клик через Telegram Mini App."""
    tg_user = verify_telegram_webapp_data(init_data)
    if not tg_user:
        raise HTTPException(status_code=401, detail="Telegram imzosi tasdiqlanmadi")

    tg_id = int(tg_user["id"])
    result = await db.execute(select(Center).where(Center.owner_telegram_id == tg_id))
    center = result.scalar_one_or_none()

    if not center:
        raise HTTPException(status_code=404, detail="Telegram hisobingiz markazga bog'lanmagan")

    token = create_access_token({"center_id": center.id, "role": "center"})
    response = JSONResponse({"status": "ok", "redirect": "/dashboard"})
    response.set_cookie(key="access_token", value=token, httponly=True, max_age=604800)
    return response


@router.get("/logout")
async def logout():
    response = RedirectResponse(url="/", status_code=302)
    response.delete_cookie("access_token")
    response.delete_cookie("admin_token")
    return response