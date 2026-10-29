from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_superadmin
from app.core.database import get_db
from app.core.security import get_password_hash
from app.models.center import Center
from app.models.exam import Exam
from app.models.student import Student
from app.models.submission import Submission

router = APIRouter(prefix="/api/admin", tags=["SuperAdmin"])


@router.get("/overview")
async def get_admin_overview(
    _: dict = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    """SuperAdmin uchun barcha markazlar va platforma statistikasi."""
    centers_res = await db.execute(select(Center).order_by(Center.id.desc()))
    centers = centers_res.scalars().all()

    total_students = (await db.execute(select(func.count(Student.id)))).scalar() or 0
    total_exams = (await db.execute(select(func.count(Exam.id)))).scalar() or 0
    total_subs = (await db.execute(select(func.count(Submission.id)))).scalar() or 0

    centers_list = []
    for c in centers:
        s_count = (
            await db.execute(select(func.count(Student.id)).where(Student.center_id == c.id))
        ).scalar() or 0
        e_count = (
            await db.execute(select(func.count(Exam.id)).where(Exam.center_id == c.id))
        ).scalar() or 0

        centers_list.append({
            "id": c.id,
            "name": c.name,
            "phone": c.phone or "-",
            "login": c.login,
            "owner_telegram_id": c.owner_telegram_id,
            "plan_type": c.plan_type,
            "is_active": c.is_active,
            "has_valid_subscription": c.has_valid_subscription,
            "subscription_until": c.subscription_until.strftime("%Y-%m-%d") if c.subscription_until else "Cheksiz",
            "students_count": s_count,
            "exams_count": e_count,
        })

    return {
        "stats": {
            "total_centers": len(centers),
            "active_centers": sum(1 for c in centers if c.has_valid_subscription),
            "total_students": total_students,
            "total_exams": total_exams,
            "total_submissions": total_subs,
        },
        "centers": centers_list,
    }


@router.post("/centers")
async def create_new_center(
    payload: Dict[str, Any] = Body(...),
    _: dict = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    """Yangi o'quv markazi yoki repetitor qo'shish."""
    login = payload.get("login", "").strip()
    password = payload.get("password", "").strip()
    name = payload.get("name", "").strip()

    if not login or not password or not name:
        raise HTTPException(status_code=400, detail="Markaz nomi, login va parol kiritilishi shart!")

    existing = await db.execute(select(Center).where(Center.login == login))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Bu login band, boshqa login tanlang!")

    tg_id_raw = payload.get("owner_telegram_id")
    tg_id: Optional[int] = int(tg_id_raw) if str(tg_id_raw).strip().isdigit() else None

    days = int(payload.get("days", 30))
    sub_until = datetime.now(timezone.utc) + timedelta(days=days)

    new_center = Center(
        name=name,
        phone=payload.get("phone", "").strip(),
        login=login,
        password_hash=get_password_hash(password),
        owner_telegram_id=tg_id,
        plan_type=payload.get("plan_type", "pro"),
        subscription_until=sub_until,
        is_active=True,
    )
    db.add(new_center)
    await db.commit()
    return {"status": "ok", "message": f"{name} muvaffaqiyatli qo'shildi!"}


@router.post("/centers/{center_id}/subscription")
async def update_center_subscription(
    center_id: int,
    add_days: int = Body(30, embed=True),
    toggle_active: Optional[bool] = Body(None, embed=True),
    owner_telegram_id: Optional[str] = Body(None, embed=True),
    _: dict = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    """Markaz obunasini uzaytirish, bloklash yoki Telegram ID bog'lash."""
    res = await db.execute(select(Center).where(Center.id == center_id))
    center = res.scalar_one_or_none()
    if not center:
        raise HTTPException(status_code=404, detail="Markaz topilmadi")

    if toggle_active is not None:
        center.is_active = toggle_active

    if owner_telegram_id is not None:
        clean_tg = str(owner_telegram_id).strip()
        center.owner_telegram_id = int(clean_tg) if clean_tg.isdigit() else None

    if add_days != 0:
        now = datetime.now(timezone.utc)
        base_date = center.subscription_until if (center.subscription_until and center.subscription_until > now) else now
        center.subscription_until = base_date + timedelta(days=add_days)

    await db.commit()
    return {"status": "ok"}