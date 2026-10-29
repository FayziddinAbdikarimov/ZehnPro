from typing import Optional
from fastapi import Cookie, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import decode_access_token
from app.models.center import Center


async def get_current_center(
    request: Request,
    access_token: Optional[str] = Cookie(default=None),
    db: AsyncSession = Depends(get_db),
) -> Optional[Center]:
    """JWT token (Cookie yoki Header) orqali joriy o'quv markazni aniqlaydi."""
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

    # DEBUG rejimida lokal brauzerda Mini App'ni darhol sinash uchun demo markazni qaytaradi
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