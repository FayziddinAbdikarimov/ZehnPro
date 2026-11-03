from datetime import datetime
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_active_center
from app.api.teacher_routes import AttendanceRecord, StudentFinance, SubTeacher
from app.bot import router as bot_module
from app.core.database import get_db
from app.models.center import Center
from app.models.exam import Exam
from app.models.student import Student
from app.models.submission import Submission

router = APIRouter(prefix="/api/center", tags=["O'quv Markaz (Executive & Finance CRM)"])


@router.get("/dashboard")
async def get_center_executive_dashboard(
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    """O'quv markaz rahbari uchun butun markazning moliyaviy, ustozlar va reyting tahlili."""
    students = (
        await db.execute(
            select(Student).where(Student.center_id == center.id).order_by(Student.full_name)
        )
    ).scalars().all()

    exams = (
        await db.execute(
            select(Exam).where(Exam.center_id == center.id).order_by(Exam.id.desc())
        )
    ).scalars().all()

    submissions = (
        await db.execute(
            select(Submission).join(Exam).where(Exam.center_id == center.id)
        )
    ).scalars().all()

    finances = (
        await db.execute(
            select(StudentFinance).where(StudentFinance.center_id == center.id)
        )
    ).scalars().all()
    fin_map: Dict[int, StudentFinance] = {f.student_id: f for f in finances}

    att_records = (
        await db.execute(
            select(AttendanceRecord).where(AttendanceRecord.center_id == center.id)
        )
    ).scalars().all()

    sub_teachers = (
        await db.execute(
            select(SubTeacher).where(SubTeacher.center_id == center.id).order_by(SubTeacher.id.desc())
        )
    ).scalars().all()

    # 1. O'quvchilarning o'rtacha bali va davomatini hisoblash
    student_scores: Dict[int, List[float]] = {}
    student_percents: Dict[int, List[float]] = {}
    for sub in submissions:
        student_scores.setdefault(sub.student_id, []).append(float(sub.score or 0))
        student_percents.setdefault(sub.student_id, []).append(float(sub.percentage or 0))

    att_by_student: Dict[int, Dict[str, int]] = {}
    for rec in att_records:
        st_a = att_by_student.setdefault(rec.student_id, {"total": 0, "present": 0})
        st_a["total"] += 1
        if rec.status in ("present", "late"):
            st_a["present"] += 1

    # 2. Moliyaviy va Guruhlar bo'yicha hisob-kitob
    total_expected_revenue = 0
    total_debt = 0
    total_collected_this_cycle = 0
    debtors_count = 0

    groups_stats: Dict[str, Dict[str, Any]] = {}
    ranked_students: List[Dict[str, Any]] = []
    red_zone_students: List[Dict[str, Any]] = []

    for st in students:
        fin = fin_map.get(st.id)
        m_fee = fin.monthly_fee if fin else 300000
        debt = fin.debt_amount if fin else 0
        last_paid = fin.last_payment_amount if fin else 0

        # Guruhdan amalda tushgan mablag' (oylik tarifdan qarzni ayirganda yoki oxirgi to'lov)
        collected = max(0, m_fee - debt) if debt < m_fee else last_paid

        total_expected_revenue += m_fee
        total_debt += debt
        total_collected_this_cycle += collected
        if debt > 0:
            debtors_count += 1

        scores_list = student_scores.get(st.id, [])
        pct_list = student_percents.get(st.id, [])
        avg_score = round(sum(scores_list) / len(scores_list), 1) if scores_list else 0.0
        avg_percent = round(sum(pct_list) / len(pct_list), 1) if pct_list else 0.0

        st_att = att_by_student.get(st.id, {"total": 0, "present": 0})
        att_rate = (
            round((st_att["present"] / st_att["total"]) * 100)
            if st_att["total"] > 0
            else 100
        )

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
        if avg_percent > 0:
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
            "exams_taken": len(scores_list),
            "avg_score": avg_score,
            "avg_percent": avg_percent,
            "attendance_rate": att_rate,
        }
        ranked_students.append(student_card)

        # Qizil hudud: Test o'rtachasi 55% dan past yoki davomati 70% dan past o'quvchilar
        if (len(pct_list) > 0 and avg_percent < 55) or att_rate < 70:
            red_zone_students.append(student_card)

    # Umumiy reytingni saralash
    ranked_students.sort(
        key=lambda x: (x["avg_score"], x["avg_percent"], x["attendance_rate"]),
        reverse=True,
    )
    for idx, item in enumerate(ranked_students, start=1):
        item["rank"] = idx

    # Guruhlar tahlili
    groups_summary = []
    for g_name, g_data in groups_stats.items():
        avg_g_pct = (
            round(sum(g_data["percents"]) / len(g_data["percents"]), 1)
            if g_data["percents"]
            else 0.0
        )
        groups_summary.append({
            "group_name": g_name,
            "students_count": g_data["students_count"],
            "expected_revenue": g_data["expected_revenue"],
            "collected_revenue": g_data["collected_revenue"],
            "debt_amount": g_data["debt_amount"],
            "avg_percent": avg_g_pct,
        })

    # 3. Ustozlar Oylik Fondi (Payroll) va Markaz Sof Foydasi
    teachers_payroll = []
    total_teacher_salaries = 0

    for t in sub_teachers:
        # Ustozning fani/guruhiga mos o'quvchilarni topish
        raw_subj = (t.subject or "").strip()
        matched_students = [
            s for s in ranked_students
            if raw_subj.lower() in s["group_name"].lower()
            or s["group_name"].lower() in raw_subj.lower()
        ]
        # Agar aniq guruh nomi yozilmagan bo'lsa, markaz o'rtacha ulushidan hisoblanadi
        t_expected = sum(s["monthly_fee"] for s in matched_students)
        t_collected = sum(s["collected_amount"] for s in matched_students)
        t_avg_pct = (
            round(
                sum(s["avg_percent"] for s in matched_students if s["exams_taken"] > 0)
                / max(1, sum(1 for s in matched_students if s["exams_taken"] > 0)),
                1,
            )
            if any(s["exams_taken"] > 0 for s in matched_students)
            else 0.0
        )

        salary_accrued = round((t_collected * t.salary_percent) / 100)
        salary_projected = round((t_expected * t.salary_percent) / 100)
        total_teacher_salaries += salary_accrued

        teachers_payroll.append({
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
        })

    net_profit = max(0, total_collected_this_cycle - total_teacher_salaries)

    return {
        "center": {
            "id": center.id,
            "name": center.name,
            "login": center.login,
            "phone": center.phone or "",
            "plan_type": (center.plan_type or "enterprise").upper(),
            "subscription_until": center.subscription_until.strftime("%d.%m.%Y")
            if center.subscription_until
            else "Cheksiz",
        },
        "kpis": {
            "total_students": len(students),
            "total_groups": len(groups_summary),
            "total_teachers": len(sub_teachers),
            "total_exams": len(exams),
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
    full_name: str = Body(...),
    subject: str = Body(...),
    teacher_telegram_id: int = Body(...),
    salary_percent: int = Body(50),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    """O'quv markazga fan o'qituvchisini va uning guruh/ulush foizini qo'shish."""
    if not full_name.strip() or not subject.strip():
        raise HTTPException(status_code=400, detail="Ustoz F.I.Sh va Guruh/Fan nomi kiritilishi shart")

    sub_t = SubTeacher(
        center_id=center.id,
        teacher_telegram_id=int(teacher_telegram_id),
        full_name=full_name.strip(),
        subject=subject.strip(),
        salary_percent=max(0, min(100, int(salary_percent))),
    )
    db.add(sub_t)
    await db.commit()
    return {"status": "ok", "message": f"Ustoz {full_name} markazga biriktirildi!"}


@router.delete("/teachers/{teacher_id}")
async def remove_center_teacher(
    teacher_id: int,
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    await db.execute(
        delete(SubTeacher).where(
            SubTeacher.id == teacher_id, SubTeacher.center_id == center.id
        )
    )
    await db.commit()
    return {"status": "ok"}