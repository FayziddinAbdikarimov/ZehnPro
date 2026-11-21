from datetime import datetime, timezone
from typing import Any, Dict, List

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy import case, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_active_center
from app.api.teacher_routes import (
    _belongs_to_sub_teacher,
    _resolve_center_and_sub_teacher,
)
from app.core.config import settings
from app.core.database import get_db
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

router = APIRouter(
    prefix="/api/center", tags=["O'quv Markaz (Executive & Finance CRM)"]
)


@router.get("/dashboard")
async def get_center_executive_dashboard(
    request: Request,
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    """O'quv markaz direktori uchun butun markazning sof foydasi, ustozlar maoshi va Qizil Hudud tahlili."""
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    if sub_teacher:
        raise HTTPException(
            status_code=403,
            detail="Executive moliya tahlili faqat o'quv markaz direktori uchun!",
        )

    students = (
        (
            await db.execute(
                select(Student)
                .where(Student.center_id == active_center.id)
                .order_by(Student.full_name)
            )
        )
        .scalars()
        .all()
    )

    exams_count = (
        await db.execute(
            select(func.count(Exam.id)).where(Exam.center_id == active_center.id)
        )
    ).scalar() or 0

    finances = (
        (
            await db.execute(
                select(StudentFinance).where(
                    StudentFinance.center_id == active_center.id
                )
            )
        )
        .scalars()
        .all()
    )
    fin_map: Dict[int, StudentFinance] = {f.student_id: f for f in finances}

    # Haqiqiy joriy oylik tushumlar (SQL GROUP BY)
    month_start = datetime.now(timezone.utc).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    tx_rows = (
        await db.execute(
            select(
                PaymentTransaction.student_id,
                func.coalesce(func.sum(PaymentTransaction.amount), 0),
            )
            .where(
                PaymentTransaction.center_id == active_center.id,
                PaymentTransaction.tx_type == "pay",
                PaymentTransaction.created_at >= month_start,
            )
            .group_by(PaymentTransaction.student_id)
        )
    ).all()
    monthly_paid_map: Dict[int, int] = {int(sid): int(amt) for sid, amt in tx_rows}
    has_any_tx = (
        await db.execute(
            select(func.count(PaymentTransaction.id)).where(
                PaymentTransaction.center_id == active_center.id,
                PaymentTransaction.tx_type == "pay",
            )
        )
    ).scalar() or 0

    # Test natijalari agregatsiyasi (SQL GROUP BY)
    sub_agg = (
        await db.execute(
            select(
                Submission.student_id,
                func.count(Submission.id),
                func.avg(Submission.score),
                func.avg(Submission.percentage),
            )
            .join(Exam, Exam.id == Submission.exam_id)
            .where(Exam.center_id == active_center.id)
            .group_by(Submission.student_id)
        )
    ).all()
    sub_stats = {
        int(sid): (int(cnt), round(float(avg_s or 0), 1), round(float(avg_p or 0), 1))
        for sid, cnt, avg_s, avg_p in sub_agg
    }

    # Davomat agregatsiyasi (SQL GROUP BY)
    att_agg = (
        await db.execute(
            select(
                AttendanceRecord.student_id,
                func.count(AttendanceRecord.id),
                func.sum(
                    case(
                        (AttendanceRecord.status.in_(["present", "late"]), 1),
                        else_=0,
                    )
                ),
            )
            .where(AttendanceRecord.center_id == active_center.id)
            .group_by(AttendanceRecord.student_id)
        )
    ).all()
    att_stats = {int(sid): (int(tot), int(pres or 0)) for sid, tot, pres in att_agg}

    sub_teachers = (
        (
            await db.execute(
                select(SubTeacher)
                .where(SubTeacher.center_id == active_center.id)
                .order_by(SubTeacher.id.desc())
            )
        )
        .scalars()
        .all()
    )

    total_expected_revenue = 0
    total_debt = 0
    total_collected_this_cycle = 0
    debtors_count = 0

    groups_stats: Dict[str, Dict[str, Any]] = {}
    ranked_students: List[Dict[str, Any]] = []
    red_zone_students: List[Dict[str, Any]] = []

    for st in students:
        fin = fin_map.get(st.id)
        m_fee = fin.monthly_fee if fin else settings.DEFAULT_MONTHLY_FEE
        debt = fin.debt_amount if fin else 0
        last_paid = fin.last_payment_amount if fin else 0
        collected = monthly_paid_map.get(st.id, 0) if has_any_tx > 0 else last_paid

        total_expected_revenue += m_fee
        total_debt += debt
        total_collected_this_cycle += collected
        if debt > 0:
            debtors_count += 1

        exams_taken, avg_score, avg_percent = sub_stats.get(st.id, (0, 0.0, 0.0))
        att_tot, att_pres = att_stats.get(st.id, (0, 0))
        att_rate = round((att_pres / att_tot) * 100) if att_tot > 0 else 100

        grp_name = st.group_name or "Asosiy guruh"
        g_item = groups_stats.setdefault(
            grp_name,
            {
                "group_name": grp_name,
                "students_count": 0,
                "expected_revenue": 0,
                "collected_revenue": 0,
                "debt_amount": 0,
                "percents": [],
            },
        )
        g_item["students_count"] += 1
        g_item["expected_revenue"] += m_fee
        g_item["collected_revenue"] += collected
        g_item["debt_amount"] += debt
        if exams_taken > 0:
            g_item["percents"].append(avg_percent)

        student_card = {
            "id": st.id,
            "full_name": st.full_name,
            "group_name": grp_name,
            "unique_pin": st.unique_pin,
            "parent_linked": bool(st.parent_telegram_id),
            "monthly_fee": m_fee,
            "debt_amount": debt,
            "collected_amount": collected,
            "last_payment_date": fin.last_payment_date if fin else None,
            "exams_taken": exams_taken,
            "avg_score": avg_score,
            "avg_percent": avg_percent,
            "attendance_rate": att_rate,
        }
        ranked_students.append(student_card)

        if (exams_taken > 0 and avg_percent < 55) or att_rate < 70:
            red_zone_students.append(student_card)

    ranked_students.sort(
        key=lambda x: (x["avg_score"], x["avg_percent"], x["attendance_rate"]),
        reverse=True,
    )
    for idx, item in enumerate(ranked_students, start=1):
        item["rank"] = idx

    groups_summary = []
    for g_data in groups_stats.values():
        avg_g_pct = (
            round(sum(g_data["percents"]) / len(g_data["percents"]), 1)
            if g_data["percents"]
            else 0.0
        )
        groups_summary.append(
            {
                "group_name": g_data["group_name"],
                "students_count": g_data["students_count"],
                "expected_revenue": g_data["expected_revenue"],
                "collected_revenue": g_data["collected_revenue"],
                "debt_amount": g_data["debt_amount"],
                "avg_percent": avg_g_pct,
            }
        )

    teachers_payroll = []
    total_teacher_salaries = 0

    for t in sub_teachers:
        matched_students = [
            s for s in ranked_students if _belongs_to_sub_teacher(s["group_name"], t)
        ]
        t_expected = sum(s["monthly_fee"] for s in matched_students)
        t_collected = sum(s["collected_amount"] for s in matched_students)
        tested = [s for s in matched_students if s["exams_taken"] > 0]
        t_avg_pct = (
            round(sum(s["avg_percent"] for s in tested) / len(tested), 1)
            if tested
            else 0.0
        )

        salary_accrued = round((t_collected * t.salary_percent) / 100)
        salary_projected = round((t_expected * t.salary_percent) / 100)
        total_teacher_salaries += salary_accrued

        teachers_payroll.append(
            {
                "id": t.id,
                "full_name": t.full_name,
                "subject": t.subject,
                "teacher_telegram_id": t.teacher_telegram_id,
                "salary_percent": t.salary_percent,
                "students_count": len(matched_students),
                "group_collected": t_collected,
                "group_expected": t_expected,
                "salary_to_pay": salary_accrued,
                "salary_projected": salary_projected,
                "avg_mastery": t_avg_pct,
            }
        )

    net_profit = max(0, total_collected_this_cycle - total_teacher_salaries)

    return {
        "center": {
            "id": active_center.id,
            "name": active_center.name,
            "login": active_center.login,
            "phone": active_center.phone or "",
            "plan_type": (active_center.plan_type or "enterprise").upper(),
            "subscription_until": (
                active_center.subscription_until.strftime("%d.%m.%Y")
                if active_center.subscription_until
                else "Cheksiz"
            ),
        },
        "kpis": {
            "total_students": len(students),
            "total_groups": len(groups_summary),
            "total_teachers": len(sub_teachers),
            "total_exams": exams_count,
            "expected_revenue": total_expected_revenue,
            "collected_revenue": total_collected_this_cycle,
            "total_debt": total_debt,
            "debtors_count": debtors_count,
            "teacher_payroll_fund": total_teacher_salaries,
            "center_net_profit": net_profit,
        },
        "groups": groups_summary,
        "teachers": teachers_payroll,
        "rankings": ranked_students,
        "red_zone": red_zone_students,
    }


@router.post("/teachers")
async def create_center_teacher(
    request: Request,
    full_name: str = Body(...),
    subject: str = Body(...),
    teacher_telegram_id: int = Body(...),
    salary_percent: int = Body(50),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    _, sub_teacher = await _resolve_center_and_sub_teacher(request, db, center)
    if sub_teacher:
        raise HTTPException(
            status_code=403, detail="Faqat o'quv markaz direktori ustoz qo'sha oladi!"
        )
    if (center.plan_type or "").lower() != "enterprise":
        raise HTTPException(
            status_code=403,
            detail="Fan o'qituvchilarini qo'shish faqat Enterprise tarifida mavjud!",
        )
    if not full_name.strip() or not subject.strip():
        raise HTTPException(
            status_code=400, detail="Ustoz F.I.Sh va Guruh/Fan nomi kiritilishi shart"
        )

    clean_tg_id = int(teacher_telegram_id)
    existing = (
        (
            await db.execute(
                select(SubTeacher).where(
                    SubTeacher.center_id == center.id,
                    SubTeacher.teacher_telegram_id == clean_tg_id,
                )
            )
        )
        .scalars()
        .first()
    )
    if existing:
        existing.full_name = full_name.strip()[:128]
        existing.subject = subject.strip()[:64]
        existing.salary_percent = max(0, min(100, int(salary_percent)))
    else:
        db.add(
            SubTeacher(
                center_id=center.id,
                teacher_telegram_id=clean_tg_id,
                full_name=full_name.strip()[:128],
                subject=subject.strip()[:64],
                salary_percent=max(0, min(100, int(salary_percent))),
            )
        )
    await db.commit()
    return {
        "status": "ok",
        "message": f"Ustoz {full_name.strip()} markazga biriktirildi!",
    }


@router.delete("/teachers/{teacher_id}")
async def remove_center_teacher(
    request: Request,
    teacher_id: int,
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    _, sub_teacher = await _resolve_center_and_sub_teacher(request, db, center)
    if sub_teacher:
        raise HTTPException(
            status_code=403,
            detail="Faqat o'quv markaz direktori ustozni o'chira oladi!",
        )
    await db.execute(
        delete(SubTeacher).where(
            SubTeacher.id == teacher_id, SubTeacher.center_id == center.id
        )
    )
    await db.commit()
    return {"status": "ok"}
