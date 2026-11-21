from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_superadmin
from app.core.config import settings
from app.core.database import get_db
from app.core.security import hash_password_async
from app.models.center import Center
from app.models.crm import (
    AttendanceRecord,
    PaymentTransaction,
    StudentFinance,
    SubTeacher,
)
from app.models.exam import Exam
from app.models.student import Student
from app.models.submission import Submission

router = APIRouter(prefix="/api/admin", tags=["SuperAdmin"])


def _now_for_dt(sample_dt: Optional[datetime] = None) -> datetime:
    if sample_dt is not None and sample_dt.tzinfo is None:
        return datetime.utcnow()
    return datetime.now(timezone.utc)


async def _cascade_delete_centers(center_ids: List[int], db: AsyncSession) -> int:
    """Markaz va unga tegishli BARCHA jadvallarni (CRM + Testlar + Natijalar) toza o'chiradi."""
    if not center_ids:
        return 0

    safe_ids = list(
        (
            await db.execute(
                select(Center.id).where(
                    Center.id.in_(center_ids), Center.plan_type != "superadmin"
                )
            )
        )
        .scalars()
        .all()
    )
    if not safe_ids:
        return 0

    exam_ids = list(
        (await db.execute(select(Exam.id).where(Exam.center_id.in_(safe_ids))))
        .scalars()
        .all()
    )
    stud_ids = list(
        (await db.execute(select(Student.id).where(Student.center_id.in_(safe_ids))))
        .scalars()
        .all()
    )

    if exam_ids:
        await db.execute(delete(Submission).where(Submission.exam_id.in_(exam_ids)))
    if stud_ids:
        await db.execute(delete(Submission).where(Submission.student_id.in_(stud_ids)))

    await db.execute(
        delete(PaymentTransaction).where(PaymentTransaction.center_id.in_(safe_ids))
    )
    await db.execute(
        delete(StudentFinance).where(StudentFinance.center_id.in_(safe_ids))
    )
    await db.execute(
        delete(AttendanceRecord).where(AttendanceRecord.center_id.in_(safe_ids))
    )
    await db.execute(delete(SubTeacher).where(SubTeacher.center_id.in_(safe_ids)))
    await db.execute(delete(Exam).where(Exam.center_id.in_(safe_ids)))
    await db.execute(delete(Student).where(Student.center_id.in_(safe_ids)))
    res = await db.execute(delete(Center).where(Center.id.in_(safe_ids)))
    await db.commit()
    return res.rowcount or len(safe_ids)


@router.get("/overview")
async def get_admin_overview(
    _: dict = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    centers = (
        (
            await db.execute(
                select(Center)
                .where(Center.plan_type != "superadmin")
                .order_by(Center.id.desc())
            )
        )
        .scalars()
        .all()
    )

    total_students = (await db.execute(select(func.count(Student.id)))).scalar() or 0
    total_exams = (await db.execute(select(func.count(Exam.id)))).scalar() or 0
    total_subs = (await db.execute(select(func.count(Submission.id)))).scalar() or 0

    stud_counts = dict(
        (
            await db.execute(
                select(Student.center_id, func.count(Student.id)).group_by(
                    Student.center_id
                )
            )
        ).all()
    )
    exam_counts = dict(
        (
            await db.execute(
                select(Exam.center_id, func.count(Exam.id)).group_by(Exam.center_id)
            )
        ).all()
    )
    sub_counts = dict(
        (
            await db.execute(
                select(Exam.center_id, func.count(Submission.id))
                .join(Submission, Submission.exam_id == Exam.id)
                .group_by(Exam.center_id)
            )
        ).all()
    )

    estimated_mrr = 0
    centers_list = []
    for c in centers:
        is_valid = bool(c.has_valid_subscription)
        if is_valid:
            estimated_mrr += settings.get_plan_price(c.plan_type)

        centers_list.append(
            {
                "id": c.id,
                "name": c.name,
                "phone": c.phone or "-",
                "login": c.login,
                "owner_telegram_id": c.owner_telegram_id,
                "plan_type": c.plan_type or "pro",
                "is_active": c.is_active,
                "has_valid_subscription": is_valid,
                "subscription_until": (
                    c.subscription_until.strftime("%Y-%m-%d")
                    if c.subscription_until
                    else "Cheksiz"
                ),
                "students_count": stud_counts.get(c.id, 0),
                "exams_count": exam_counts.get(c.id, 0),
                "submissions_count": sub_counts.get(c.id, 0),
            }
        )

    return {
        "stats": {
            "total_centers": len(centers),
            "active_centers": sum(1 for c in centers if c.has_valid_subscription),
            "total_students": total_students,
            "total_exams": total_exams,
            "total_submissions": total_subs,
            "estimated_mrr": estimated_mrr,
        },
        "centers": centers_list,
    }


@router.get("/centers/{center_id}/details")
async def get_center_details(
    center_id: int,
    _: dict = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    center = (
        await db.execute(
            select(Center).where(
                Center.id == center_id, Center.plan_type != "superadmin"
            )
        )
    ).scalar_one_or_none()
    if not center:
        raise HTTPException(status_code=404, detail="Markaz topilmadi")

    studs = (
        (
            await db.execute(
                select(Student)
                .where(Student.center_id == center.id)
                .order_by(Student.full_name)
            )
        )
        .scalars()
        .all()
    )

    exams = (
        (
            await db.execute(
                select(Exam).where(Exam.center_id == center.id).order_by(Exam.id.desc())
            )
        )
        .scalars()
        .all()
    )

    return {
        "center": {"id": center.id, "name": center.name, "login": center.login},
        "students": [
            {
                "id": s.id,
                "full_name": s.full_name,
                "group_name": s.group_name,
                "unique_pin": s.unique_pin,
                "parent_linked": bool(s.parent_telegram_id),
            }
            for s in studs
        ],
        "exams": [
            {
                "id": e.id,
                "title": e.title,
                "subject": e.subject,
                "scoring_type": e.scoring_type,
                "total_questions": e.total_questions,
            }
            for e in exams
        ],
    }


@router.post("/centers")
async def create_new_center(
    payload: Dict[str, Any] = Body(...),
    _: dict = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    login = str(payload.get("login") or "").strip()
    password = str(payload.get("password") or "").strip()
    name = str(payload.get("name") or "").strip()

    if not login or not password or not name:
        raise HTTPException(
            status_code=400, detail="Markaz nomi, login va parol kiritilishi shart!"
        )

    existing = await db.execute(select(Center.id).where(Center.login == login))
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=400, detail="Bu login band, boshqa login tanlang!"
        )

    tg_id_raw = str(payload.get("owner_telegram_id") or "").strip()
    tg_id: Optional[int] = int(tg_id_raw) if tg_id_raw.isdigit() else None
    if tg_id is not None:
        dup_tg = await db.execute(
            select(Center.id).where(Center.owner_telegram_id == tg_id)
        )
        if dup_tg.scalar_one_or_none():
            raise HTTPException(
                status_code=400, detail="Bu Telegram ID boshqa markazda band!"
            )

    days = int(payload.get("days", 30))
    sub_until = datetime.now(timezone.utc) + timedelta(days=days)

    plan = str(payload.get("plan_type") or "pro").strip().lower()
    if plan not in ("trial", "pro", "enterprise"):
        plan = "pro"

    new_center = Center(
        name=name[:150],
        phone=str(payload.get("phone") or "").strip()[:30],
        login=login[:50],
        password_hash=await hash_password_async(password),
        owner_telegram_id=tg_id,
        plan_type=plan,
        subscription_until=sub_until,
        is_active=True,
    )
    db.add(new_center)
    await db.commit()
    return {"status": "ok", "message": f"{name} muvaffaqiyatli qo'shildi!"}


@router.put("/centers/{center_id}")
async def update_center_details(
    center_id: int,
    payload: Dict[str, Any] = Body(...),
    _: dict = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    center = (
        await db.execute(
            select(Center).where(
                Center.id == center_id, Center.plan_type != "superadmin"
            )
        )
    ).scalar_one_or_none()
    if not center:
        raise HTTPException(status_code=404, detail="Markaz topilmadi")

    new_name = str(payload.get("name") or "").strip()
    new_login = str(payload.get("login") or "").strip()
    if not new_name or not new_login:
        raise HTTPException(
            status_code=400, detail="Markaz nomi va login bo'sh bo'lishi mumkin emas"
        )

    if new_login != center.login:
        dup = await db.execute(select(Center.id).where(Center.login == new_login))
        if dup.scalar_one_or_none():
            raise HTTPException(
                status_code=400, detail="Bu login boshqa markazda band!"
            )
        center.login = new_login[:50]

    center.name = new_name[:150]
    center.phone = str(payload.get("phone") or "").strip()[:30]
    new_plan = str(payload.get("plan_type") or center.plan_type).strip().lower()
    if new_plan in ("trial", "pro", "enterprise"):
        center.plan_type = new_plan

    if "is_active" in payload:
        center.is_active = bool(payload["is_active"])

    raw_tg = str(payload.get("owner_telegram_id") or "").strip()
    new_tg = int(raw_tg) if raw_tg.isdigit() else None
    if new_tg != center.owner_telegram_id:
        if new_tg is not None:
            dup_tg = await db.execute(
                select(Center.id).where(
                    Center.owner_telegram_id == new_tg, Center.id != center.id
                )
            )
            if dup_tg.scalar_one_or_none():
                raise HTTPException(
                    status_code=400, detail="Bu Telegram ID boshqa markazda band!"
                )
        center.owner_telegram_id = new_tg

    new_pass = str(payload.get("new_password") or "").strip()
    if new_pass:
        center.password_hash = await hash_password_async(new_pass)

    sub_date_str = str(payload.get("subscription_until") or "").strip()
    if sub_date_str and sub_date_str != "Cheksiz":
        try:
            parsed_dt = datetime.strptime(sub_date_str, "%Y-%m-%d")
            if (
                center.subscription_until is None
                or center.subscription_until.tzinfo is not None
            ):
                parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
            center.subscription_until = parsed_dt
        except ValueError:
            pass

    await db.commit()
    return {"status": "ok", "message": "Markaz ma'lumotlari yangilandi!"}


@router.post("/centers/{center_id}/subscription")
async def update_center_subscription(
    center_id: int,
    add_days: int = Body(30, embed=True),
    toggle_active: Optional[bool] = Body(None, embed=True),
    owner_telegram_id: Optional[str] = Body(None, embed=True),
    _: dict = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    center = (
        await db.execute(
            select(Center).where(
                Center.id == center_id, Center.plan_type != "superadmin"
            )
        )
    ).scalar_one_or_none()
    if not center:
        raise HTTPException(status_code=404, detail="Markaz topilmadi")

    if toggle_active is not None:
        center.is_active = toggle_active

    if owner_telegram_id is not None:
        clean_tg = str(owner_telegram_id).strip()
        center.owner_telegram_id = int(clean_tg) if clean_tg.isdigit() else None

    if add_days != 0:
        now = _now_for_dt(center.subscription_until)
        base_date = (
            center.subscription_until
            if (center.subscription_until and center.subscription_until > now)
            else now
        )
        center.subscription_until = base_date + timedelta(days=add_days)

    await db.commit()
    return {"status": "ok"}


@router.delete("/centers/{center_id}")
async def delete_single_center(
    center_id: int,
    _: dict = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    center = (
        await db.execute(
            select(Center).where(
                Center.id == center_id, Center.plan_type != "superadmin"
            )
        )
    ).scalar_one_or_none()
    if not center:
        raise HTTPException(status_code=404, detail="Markaz topilmadi")

    await _cascade_delete_centers([center_id], db)
    return {
        "status": "ok",
        "message": "Markaz va uning barcha ma'lumotlari butunlay o'chirildi!",
    }


@router.post("/centers/bulk-delete")
async def bulk_delete_centers(
    center_ids: List[int] = Body(..., embed=True),
    _: dict = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    if not center_ids:
        raise HTTPException(status_code=400, detail="Markazlar tanlanmagan")

    deleted = await _cascade_delete_centers(center_ids, db)
    return {"status": "ok", "deleted_count": deleted}


@router.post("/centers/bulk-action")
async def bulk_update_centers(
    center_ids: List[int] = Body(...),
    action: str = Body(...),
    add_days: int = Body(30),
    _: dict = Depends(require_superadmin),
    db: AsyncSession = Depends(get_db),
):
    if not center_ids:
        raise HTTPException(status_code=400, detail="Markazlar tanlanmagan")

    centers = (
        (
            await db.execute(
                select(Center).where(
                    Center.id.in_(center_ids), Center.plan_type != "superadmin"
                )
            )
        )
        .scalars()
        .all()
    )

    for c in centers:
        if action == "activate":
            c.is_active = True
        elif action == "block":
            c.is_active = False
        elif action == "extend":
            now = _now_for_dt(c.subscription_until)
            base_date = (
                c.subscription_until
                if (c.subscription_until and c.subscription_until > now)
                else now
            )
            c.subscription_until = base_date + timedelta(days=add_days)

    await db.commit()
    return {"status": "ok", "updated_count": len(centers)}
