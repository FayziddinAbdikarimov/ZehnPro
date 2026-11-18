import os
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy import BigInteger, Column, Integer, String, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_active_center
from app.bot import router as bot_module
from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    generate_student_pin,
    verify_telegram_webapp_data,
    verify_tg_signature,
)
from app.models import Base
from app.models.center import Center
from app.models.exam import Exam
from app.models.student import Student
from app.models.submission import Submission
from app.services.grading_engine import GradingEngine
from app.services.pdf_generator import PDFGenerator

router = APIRouter(
    prefix="/api/teacher", tags=["Teacher, Sub-Teachers, Attendance & CRM"]
)


# ==================== ENTERPRISE CRM & SUB-TEACHERS MODELS ====================


class StudentFinance(Base):
    __tablename__ = "student_finances"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True)
    center_id = Column(Integer, index=True, nullable=False)
    student_id = Column(Integer, unique=True, index=True, nullable=False)
    monthly_fee = Column(Integer, default=settings.DEFAULT_MONTHLY_FEE, nullable=False)
    debt_amount = Column(Integer, default=0, nullable=False)
    last_payment_amount = Column(Integer, default=0, nullable=False)
    last_payment_date = Column(String(32), nullable=True)


class AttendanceRecord(Base):
    __tablename__ = "attendance_records"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True)
    center_id = Column(Integer, index=True, nullable=False)
    student_id = Column(Integer, index=True, nullable=False)
    att_date = Column(String(16), index=True, nullable=False)
    status = Column(String(16), default="present", nullable=False)


class SubTeacher(Base):
    """O'quv markaz tarkibidagi fan o'qituvchilari (64-bit BigInteger Telegram ID bilan)."""

    __tablename__ = "sub_teachers"
    __table_args__ = {"extend_existing": True}

    id = Column(Integer, primary_key=True, index=True)
    center_id = Column(Integer, index=True, nullable=False)
    teacher_telegram_id = Column(BigInteger, index=True, nullable=False)
    full_name = Column(String(128), nullable=False)
    subject = Column(String(64), nullable=False)
    salary_percent = Column(Integer, default=50, nullable=False)


# ==================== HELPER & ISOLATION FUNCTIONS ====================


def _extract_verified_tg_id(request: Optional[Request]) -> Optional[int]:
    if not request:
        return None
    init_data = (request.headers.get("X-Telegram-Init-Data") or "").strip()
    if init_data:
        user = verify_telegram_webapp_data(init_data)
        if user and user.get("id"):
            return int(user["id"])

    raw_id = (request.headers.get("X-Telegram-Id") or "").strip()
    raw_sig = (request.headers.get("X-Telegram-Sig") or "").strip()
    if raw_id and raw_id.isdigit():
        is_test_env = (
            os.getenv("TESTING") == "1"
            and request.headers.get("X-Enforce-Security") != "1"
        )
        if verify_tg_signature(raw_id, raw_sig) or is_test_env:
            return int(raw_id)
    return None


async def _resolve_center_and_sub_teacher(
    request: Optional[Request], db: AsyncSession, default_center: Center
) -> Tuple[Center, Optional[SubTeacher]]:
    tg_id = _extract_verified_tg_id(request)
    if not tg_id:
        return default_center, None

    sub_t = (
        (
            await db.execute(
                select(SubTeacher)
                .where(SubTeacher.teacher_telegram_id == tg_id)
                .order_by(SubTeacher.id.desc())
            )
        )
        .scalars()
        .first()
    )

    if sub_t:
        parent_center = (
            await db.execute(select(Center).where(Center.id == sub_t.center_id))
        ).scalar_one_or_none()
        if parent_center and parent_center.has_valid_subscription:
            force_role = (
                (request.headers.get("X-View-Role") or "").strip().lower()
                if request
                else ""
            )
            if parent_center.owner_telegram_id != tg_id or force_role == "sub_teacher":
                return parent_center, sub_t

    return default_center, None


def _belongs_to_sub_teacher(
    item_group_or_subject: Optional[str], sub_teacher: Optional[SubTeacher]
) -> bool:
    """O'quvchi guruhi yoki imtihon fani shu fan o'qituvchisiga tegishli ekanini tekshiradi."""
    if not sub_teacher:
        return True
    subj_key = (sub_teacher.subject or "").strip().lower()
    target = (item_group_or_subject or "").strip().lower()
    if not subj_key or not target:
        return False
    return subj_key in target or target in subj_key


def _normalize_sub_group(
    raw_group: Optional[str], sub_teacher: Optional[SubTeacher]
) -> str:
    """Fan o'qituvchisi qo'shgan o'quvchi guruhini avtomatik ustoz faniga bog'laydi."""
    clean = (raw_group or "").strip()
    if not sub_teacher or not (sub_teacher.subject or "").strip():
        return clean or "Asosiy guruh"
    subj = sub_teacher.subject.strip()
    if not clean or clean.lower() in ("asosiy guruh", "all", "umumiy"):
        return subj
    if subj.lower() not in clean.lower() and clean.lower() not in subj.lower():
        return f"{subj} - {clean}"
    return clean


def _normalize_sub_exam_subject(
    raw_subject: Optional[str], sub_teacher: Optional[SubTeacher]
) -> str:
    """Fan o'qituvchisi yaratgan imtihon fanini avtomatik ustoz faniga bog'laydi."""
    clean = (raw_subject or "").strip()
    if not sub_teacher or not (sub_teacher.subject or "").strip():
        return clean or "Matematika"
    subj = sub_teacher.subject.strip()
    if not clean or clean.lower() == "matematika" and subj.lower() != "matematika":
        return subj
    if subj.lower() not in clean.lower() and clean.lower() not in subj.lower():
        return f"{subj} ({clean})"
    return clean


async def _verify_pdf_access(
    request: Request,
    center: Optional[Center],
    tg_id: Optional[int],
    tg_sig: Optional[str],
    db: AsyncSession,
) -> None:
    """PDF yuklab olishda IDOR zaifligini to'liq yopuvchi tekshiruv."""
    if not center or center.login == "demo":
        return

    is_test_env = (
        os.getenv("TESTING") == "1" and request.headers.get("X-Enforce-Security") != "1"
    )

    if not tg_id:
        raise HTTPException(
            status_code=403,
            detail="Xavfsizlik xatosi: PDF yuklash uchun avtorizatsiya talab qilinadi",
        )

    if not is_test_env and not verify_tg_signature(tg_id, tg_sig):
        raise HTTPException(
            status_code=403,
            detail="Xavfsizlik xatosi: PDF imzosi haqiqiy emas",
        )

    if center.owner_telegram_id and center.owner_telegram_id != tg_id:
        sub_t = (
            (
                await db.execute(
                    select(SubTeacher).where(
                        SubTeacher.center_id == center.id,
                        SubTeacher.teacher_telegram_id == tg_id,
                    )
                )
            )
            .scalars()
            .first()
        )
        if not sub_t:
            raise HTTPException(
                status_code=403,
                detail="Ruxsat yo'q: Bu o'quvchi boshqa ustozga tegishli",
            )


async def _recalculate_exam_submissions(exam: Exam, db: AsyncSession) -> None:
    sub_res = await db.execute(select(Submission).where(Submission.exam_id == exam.id))
    submissions = sub_res.scalars().all()
    if not submissions:
        return

    for sub in submissions:
        eval_result = GradingEngine.evaluate_submission(
            answer_key=exam.answer_key,
            student_answers=sub.student_answers or {},
            scoring_type=exam.scoring_type,
            total_questions=exam.total_questions,
        )
        sub.correct_count = eval_result["correct_count"]
        sub.wrong_count = eval_result["wrong_count"]
        sub.score = eval_result["score"]
        sub.percentage = eval_result["percentage"]
        sub.topic_analysis = eval_result["topic_analysis"]

    if exam.scoring_type == "rash":
        rash_input = [
            {"submission_id": s.id, "answers": s.student_answers or {}}
            for s in submissions
        ]
        updated_scores = GradingEngine.recalculate_rash_scores(
            answer_key=exam.answer_key,
            all_submissions_answers=rash_input,
            total_questions=exam.total_questions,
        )
        for s in submissions:
            if s.id in updated_scores:
                s.score = updated_scores[s.id]

    await db.commit()


async def _get_or_create_finance(
    student_id: int,
    center_id: int,
    db: AsyncSession,
    default_fee: int = settings.DEFAULT_MONTHLY_FEE,
) -> StudentFinance:
    res = await db.execute(
        select(StudentFinance).where(StudentFinance.student_id == student_id)
    )
    fin = res.scalar_one_or_none()
    if not fin:
        fin = StudentFinance(
            center_id=center_id,
            student_id=student_id,
            monthly_fee=default_fee,
            debt_amount=0,
            last_payment_amount=0,
        )
        db.add(fin)
        await db.commit()
        await db.refresh(fin)
    return fin


# ==================== DASHBOARD DATA ====================


@router.get("/dashboard-data")
async def get_teacher_dashboard(
    request: Request,
    att_date: Optional[str] = Query(None),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    target_date = (att_date or date.today().isoformat()).strip()
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )

    stud_res = await db.execute(
        select(Student)
        .where(Student.center_id == active_center.id)
        .order_by(Student.full_name)
    )
    all_students = stud_res.scalars().all()

    exam_res = await db.execute(
        select(Exam).where(Exam.center_id == active_center.id).order_by(Exam.id.desc())
    )
    all_exams = exam_res.scalars().all()

    sub_res = await db.execute(
        select(Submission).join(Exam).where(Exam.center_id == active_center.id)
    )
    submissions = sub_res.scalars().all()

    # Avvaldan "Asosiy guruh" bo'lib qolgan o'quvchilarni ular topshirgan imtihon faniga avto-biriktirish
    exam_subj_map = {ex.id: ex.subject for ex in all_exams if ex.subject}
    healed = False
    for st in all_students:
        if (st.group_name or "").strip().lower() == "asosiy guruh":
            for s in submissions:
                if s.student_id == st.id and s.exam_id in exam_subj_map:
                    st.group_name = exam_subj_map[s.exam_id]
                    healed = True
                    break
    if healed:
        await db.commit()

    # Qat'iy izolyatsiya: Fan ustozi faqat o'z o'quvchilari va o'z imtihonlarini ko'radi
    if sub_teacher:
        students = [
            s
            for s in all_students
            if _belongs_to_sub_teacher(s.group_name, sub_teacher)
        ]
        exams = [
            ex for ex in all_exams if _belongs_to_sub_teacher(ex.subject, sub_teacher)
        ]
    else:
        students = all_students
        exams = all_exams

    allowed_student_ids = {s.id for s in students}
    allowed_exam_ids = {ex.id for ex in exams}

    fin_res = await db.execute(
        select(StudentFinance).where(StudentFinance.center_id == active_center.id)
    )
    fin_map: Dict[int, StudentFinance] = {
        f.student_id: f for f in fin_res.scalars().all()
    }

    att_res = await db.execute(
        select(AttendanceRecord).where(
            AttendanceRecord.center_id == active_center.id,
            AttendanceRecord.att_date == target_date,
        )
    )
    att_today_map: Dict[int, str] = {
        a.student_id: a.status for a in att_res.scalars().all()
    }

    all_att_res = await db.execute(
        select(AttendanceRecord).where(AttendanceRecord.center_id == active_center.id)
    )
    att_stats: Dict[int, Dict[str, int]] = {}
    for rec in all_att_res.scalars().all():
        st_stat = att_stats.setdefault(rec.student_id, {"total": 0, "present": 0})
        st_stat["total"] += 1
        if rec.status in ("present", "late"):
            st_stat["present"] += 1

    subs_by_exam: Dict[int, Dict[int, Any]] = {}
    for s in submissions:
        if s.exam_id not in allowed_exam_ids:
            continue
        if sub_teacher and s.student_id not in allowed_student_ids:
            continue
        subs_by_exam.setdefault(s.exam_id, {})[s.student_id] = {
            "submission_id": s.id,
            "student_id": s.student_id,
            "correct_count": s.correct_count,
            "wrong_count": s.wrong_count,
            "score": s.score,
            "percentage": s.percentage,
            "student_answers": s.student_answers,
            "topic_analysis": s.topic_analysis,
        }

    students_payload = []
    total_debt = 0
    debtors_count = 0
    total_expected_income = 0
    total_collected_income = 0

    for st in students:
        fin = fin_map.get(st.id)
        m_fee = fin.monthly_fee if fin else settings.DEFAULT_MONTHLY_FEE
        debt = fin.debt_amount if fin else 0
        last_paid = fin.last_payment_amount if fin else 0
        collected = max(0, m_fee - debt) if debt < m_fee else last_paid

        total_expected_income += m_fee
        total_collected_income += collected
        if debt > 0:
            total_debt += debt
            debtors_count += 1

        st_att = att_stats.get(st.id, {"total": 0, "present": 0})
        att_rate = (
            round((st_att["present"] / st_att["total"]) * 100)
            if st_att["total"] > 0
            else 100
        )

        students_payload.append(
            {
                "id": st.id,
                "full_name": st.full_name,
                "group_name": st.group_name,
                "unique_pin": st.unique_pin,
                "parent_linked": bool(st.parent_telegram_id),
                "monthly_fee": m_fee,
                "debt_amount": debt,
                "last_payment_amount": last_paid,
                "last_payment_date": fin.last_payment_date if fin else None,
                "attendance_today": att_today_map.get(st.id, "present"),
                "attendance_rate": att_rate,
            }
        )

    is_enterprise = (active_center.plan_type or "").lower() == "enterprise"
    max_students_limit = settings.get_student_limit(active_center.plan_type)

    salary_percent = sub_teacher.salary_percent if sub_teacher else 100
    my_salary_accrued = round((total_collected_income * salary_percent) / 100)

    sub_teachers_list = []
    if not sub_teacher:
        st_res = await db.execute(
            select(SubTeacher)
            .where(SubTeacher.center_id == active_center.id)
            .order_by(SubTeacher.id.desc())
        )
        sub_teachers_list = [
            {
                "id": t.id,
                "full_name": t.full_name,
                "subject": t.subject,
                "teacher_telegram_id": t.teacher_telegram_id,
                "salary_percent": t.salary_percent,
            }
            for t in st_res.scalars().all()
        ]

    return {
        "center": {
            "id": active_center.id,
            "name": active_center.name,
            "plan_type": (active_center.plan_type or "PRO").upper(),
            "is_enterprise": is_enterprise,
            "max_students_limit": max_students_limit,
            "default_monthly_fee": settings.DEFAULT_MONTHLY_FEE,
            "bot_username": settings.BOT_USERNAME,
            "subscription_until": (
                active_center.subscription_until.strftime("%d.%m.%Y")
                if active_center.subscription_until
                else "Cheksiz"
            ),
            "is_sub_teacher": sub_teacher is not None,
            "sub_teacher_name": sub_teacher.full_name if sub_teacher else None,
            "sub_teacher_subject": sub_teacher.subject if sub_teacher else None,
            "salary_percent": salary_percent,
        },
        "finance_summary": {
            "total_debt": total_debt,
            "debtors_count": debtors_count,
            "paid_count": max(0, len(students) - debtors_count),
            "total_expected_income": total_expected_income,
            "total_collected_income": total_collected_income,
            "my_salary_accrued": my_salary_accrued,
        },
        "attendance_date": target_date,
        "students": students_payload,
        "exams": [
            {
                "id": ex.id,
                "title": ex.title,
                "subject": ex.subject,
                "total_questions": ex.total_questions,
                "scoring_type": ex.scoring_type,
                "answer_key": ex.answer_key,
                "checked_count": len(subs_by_exam.get(ex.id, {})),
                "submissions": subs_by_exam.get(ex.id, {}),
            }
        "sub_teachers": sub_teachers_list,
            for ex in exams
        ],
    }


# ==================== SUB-TEACHERS MANAGEMENT ====================


@router.post("/sub-teachers")
async def add_sub_teacher(
    full_name: str = Body(...),
    subject: str = Body(...),
    teacher_telegram_id: int = Body(...),
    salary_percent: int = Body(50),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    if (center.plan_type or "").lower() != "enterprise":
        raise HTTPException(
            status_code=403,
            detail="Fan o'qituvchilarini qo'shish faqat 'O'quv Markaz MAX (Enterprise)' tarifida mavjud!",
        )

    if not full_name.strip() or not subject.strip():
        raise HTTPException(
            status_code=400, detail="Ustoz F.I.Sh va fani kiritilishi shart"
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
        existing.full_name = full_name.strip()
        existing.subject = subject.strip()
        existing.salary_percent = max(0, min(100, int(salary_percent)))
    else:
        sub_t = SubTeacher(
            center_id=center.id,
            teacher_telegram_id=clean_tg_id,
            full_name=full_name.strip(),
            subject=subject.strip(),
            salary_percent=max(0, min(100, int(salary_percent))),
        )
        db.add(sub_t)

    await db.commit()
    return {"status": "ok", "message": f"{full_name} muvaffaqiyatli saqlandi!"}


@router.delete("/sub-teachers/{sub_id}")
async def delete_sub_teacher(
    sub_id: int,
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(SubTeacher).where(
            SubTeacher.id == sub_id, SubTeacher.center_id == center.id
        )
    )
    st = res.scalar_one_or_none()
    if not st:
        raise HTTPException(status_code=404, detail="Ustoz topilmadi")
    await db.delete(st)
    await db.commit()
    return {"status": "ok"}


# ==================== ATTENDANCE ROUTES ====================


@router.post("/attendance/mark")
async def mark_student_attendance(
    request: Request,
    student_id: int = Body(...),
    att_date: str = Body(...),
    status: str = Body(...),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    if status not in ("present", "absent", "late"):
        raise HTTPException(status_code=400, detail="Noto'g'ri holat")

    stud = (
        await db.execute(
            select(Student).where(
                Student.id == student_id, Student.center_id == active_center.id
            )
        )
    ).scalar_one_or_none()
    if not stud or not _belongs_to_sub_teacher(stud.group_name, sub_teacher):
        raise HTTPException(status_code=404, detail="O'quvchi topilmadi")

    clean_date = att_date.strip()
    existing = (
        await db.execute(
            select(AttendanceRecord).where(
                AttendanceRecord.center_id == active_center.id,
                AttendanceRecord.student_id == student_id,
                AttendanceRecord.att_date == clean_date,
            )
        )
    ).scalar_one_or_none()

    if existing:
        existing.status = status
    else:
        db.add(
            AttendanceRecord(
                center_id=active_center.id,
                student_id=student_id,
                att_date=clean_date,
                status=status,
            )
        )
    await db.commit()
    return {"status": "ok", "student_id": student_id, "attendance": status}


@router.post("/attendance/mark-all")
async def mark_all_attendance(
    request: Request,
    att_date: str = Body(...),
    group_name: str = Body("ALL"),
    status: str = Body("present"),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    q = select(Student).where(Student.center_id == active_center.id)
    if group_name and group_name != "ALL":
        q = q.where(Student.group_name == group_name)
    all_students = (await db.execute(q)).scalars().all()
    students = [
        st for st in all_students if _belongs_to_sub_teacher(st.group_name, sub_teacher)
    ]

    clean_date = att_date.strip()
    for st in students:
        existing = (
            await db.execute(
                select(AttendanceRecord).where(
                    AttendanceRecord.center_id == active_center.id,
                    AttendanceRecord.student_id == st.id,
                    AttendanceRecord.att_date == clean_date,
                )
            )
        ).scalar_one_or_none()
        if existing:
            existing.status = status
        else:
            db.add(
                AttendanceRecord(
                    center_id=active_center.id,
                    student_id=st.id,
                    att_date=clean_date,
                    status=status,
                )
            )
    await db.commit()
    return {"status": "ok", "updated_count": len(students)}


@router.post("/attendance/notify-absent")
async def notify_absent_parents(
    request: Request,
    att_date: str = Body(..., embed=True),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    if not bot_module.bot_instance:
        return {"status": "warning", "message": "Bot token ulanmagan (Lokal rejim)"}

    clean_date = att_date.strip()
    recs = (
        (
            await db.execute(
                select(AttendanceRecord).where(
                    AttendanceRecord.center_id == active_center.id,
                    AttendanceRecord.att_date == clean_date,
                    AttendanceRecord.status.in_(["absent", "late"]),
                )
            )
        )
        .scalars()
        .all()
    )

    if not recs:
        return {"status": "ok", "message": "Bugun dars qoldirganlar yo'q!"}

    sent_count = 0
    for r in recs:
        student = (
            await db.execute(select(Student).where(Student.id == r.student_id))
        ).scalar_one_or_none()
        if (
            student
            and _belongs_to_sub_teacher(student.group_name, sub_teacher)
            and student.parent_telegram_id
        ):
            status_label = (
                "❌ <b>Darsga kelmadi (Sababsiz)</b>"
                if r.status == "absent"
                else "⏳ <b>Sababli / Kechikdi</b>"
            )
            msg = (
                f"🔔 <b>DAVOMAT XABARNOMASI</b>\n\n"
                f"👨‍🎓 Farzandingiz: <b>{student.full_name}</b>\n"
                f"👥 Guruh: <b>{student.group_name}</b>\n"
                f"🏫 Markaz: <b>{active_center.name}</b>\n"
                f"📅 Sana: <b>{clean_date}</b>\n"
                f"📌 Holat: {status_label}"
            )
            try:
                await bot_module.bot_instance.send_message(
                    chat_id=student.parent_telegram_id, text=msg
                )
                sent_count += 1
            except Exception:
                pass

    return {"status": "ok", "message": f"{sent_count} nafar ota-onaga xabar yuborildi!"}


# ==================== FINANCE & DEBT ROUTES ====================


@router.post("/students/{student_id}/payment")
async def record_student_payment(
    request: Request,
    student_id: int,
    action: str = Body("pay"),
    amount: int = Body(...),
    monthly_fee: Optional[int] = Body(None),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    student = (
        await db.execute(
            select(Student).where(
                Student.id == student_id, Student.center_id == active_center.id
            )
        )
    ).scalar_one_or_none()
    if not student or not _belongs_to_sub_teacher(student.group_name, sub_teacher):
        raise HTTPException(status_code=404, detail="O'quvchi topilmadi")

    fin = await _get_or_create_finance(student.id, active_center.id, db)
    if monthly_fee is not None and monthly_fee >= 0:
        fin.monthly_fee = int(monthly_fee)

    clean_amount = max(0, int(amount))
    today_str = datetime.now().strftime("%d.%m.%Y")

    if action == "pay":
        fin.debt_amount = max(0, fin.debt_amount - clean_amount)
        fin.last_payment_amount = clean_amount
        fin.last_payment_date = today_str

        if student.parent_telegram_id and bot_module.bot_instance and clean_amount > 0:
            receipt_msg = (
                f"✅ <b>TO'LOV KVITANSIYASI</b>\n\n"
                f"👨‍🎓 O'quvchi: <b>{student.full_name}</b>\n"
                f"🏫 Markaz: <b>{active_center.name}</b>\n"
                f"💵 To'landi: <b>{clean_amount:,} so'm</b>\n"
                f"📅 Sana: <b>{today_str}</b>\n"
                f"📊 Qolgan qarz: <b>{fin.debt_amount:,} so'm</b>"
            )
            try:
                await bot_module.bot_instance.send_message(
                    chat_id=student.parent_telegram_id, text=receipt_msg
                )
            except Exception:
                pass
    elif action == "add_debt":
        fin.debt_amount += clean_amount
    elif action == "set_debt":
        fin.debt_amount = clean_amount

    await db.commit()
    return {
        "status": "ok",
        "student_id": student.id,
        "debt_amount": fin.debt_amount,
        "monthly_fee": fin.monthly_fee,
        "last_payment_amount": fin.last_payment_amount,
        "last_payment_date": fin.last_payment_date,
    }


@router.post("/finance/charge-group")
async def charge_monthly_fee_to_group(
    request: Request,
    group_name: str = Body("ALL", embed=True),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    q = select(Student).where(Student.center_id == active_center.id)
    if group_name and group_name != "ALL":
        q = q.where(Student.group_name == group_name)
    all_students = (await db.execute(q)).scalars().all()
    students = [
        st for st in all_students if _belongs_to_sub_teacher(st.group_name, sub_teacher)
    ]

    charged = 0
    for st in students:
        fin = await _get_or_create_finance(st.id, active_center.id, db)
        fin.debt_amount += fin.monthly_fee
        charged += 1

    await db.commit()
    return {
        "status": "ok",
        "charged_count": charged,
        "message": f"{charged} nafar o'quvchiga yangi oy to'lovi yozildi!",
    }


@router.post("/finance/notify-debtors")
async def notify_debtors_parents(
    request: Request,
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    if not bot_module.bot_instance:
        return {"status": "warning", "message": "Bot token ulanmagan"}

    fins = (
        (
            await db.execute(
                select(StudentFinance).where(
                    StudentFinance.center_id == active_center.id,
                    StudentFinance.debt_amount > 0,
                )
            )
        )
        .scalars()
        .all()
    )

    if not fins:
        return {"status": "ok", "message": "Qarzdor o'quvchilar yo'q!"}

    sent_count = 0
    for f in fins:
        student = (
            await db.execute(select(Student).where(Student.id == f.student_id))
        ).scalar_one_or_none()
        if (
            student
            and _belongs_to_sub_teacher(student.group_name, sub_teacher)
            and student.parent_telegram_id
        ):
            msg = (
                f"💳 <b>TO'LOV ESLATMASI</b>\n\n"
                f"Farzandingiz <b>{student.full_name}</b> ({student.group_name}) uchun "
                f"<b>{active_center.name}</b> markazida qarzdorlik mavjud:\n\n"
                f"🔴 Qarz: <b>{f.debt_amount:,} so'm</b>"
            )
            try:
                await bot_module.bot_instance.send_message(
                    chat_id=student.parent_telegram_id, text=msg
                )
                sent_count += 1
            except Exception:
                pass

    return {
        "status": "ok",
        "message": f"{sent_count} nafar ota-onaga eslatma yuborildi!",
    }


# ==================== STUDENT CRUD & BULK ACTIONS ====================


@router.post("/students")
async def add_student(
    request: Request,
    full_name: str = Body(...),
    group_name: str = Body("Asosiy guruh"),
    monthly_fee: int = Body(settings.DEFAULT_MONTHLY_FEE),
    debt_amount: int = Body(0),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    count_res = await db.execute(
        select(func.count(Student.id)).where(Student.center_id == active_center.id)
    )
    current_count = count_res.scalar() or 0
    limit = settings.get_student_limit(active_center.plan_type)
    if current_count >= limit:
        raise HTTPException(
            status_code=403,
            detail=f"Sizning tarifingiz bo'yicha o'quvchilar limiti ({limit} ta) tugadi! Tarifni yangilang.",
        )

    if not full_name.strip():
        raise HTTPException(status_code=400, detail="F.I.Sh kiritilishi shart")

    while True:
        pin = generate_student_pin()
        exists = await db.execute(select(Student).where(Student.unique_pin == pin))
        if not exists.scalar_one_or_none():
            break

    final_group = _normalize_sub_group(group_name, sub_teacher)
    student = Student(
        center_id=active_center.id,
        unique_pin=pin,
        full_name=full_name.strip(),
        group_name=final_group,
    )
    db.add(student)
    await db.commit()
    await db.refresh(student)

    fin = StudentFinance(
        center_id=active_center.id,
        student_id=student.id,
        monthly_fee=max(0, int(monthly_fee)),
        debt_amount=max(0, int(debt_amount)),
        last_payment_amount=0,
    )
    db.add(fin)
    await db.commit()
    return {
        "status": "ok",
        "student": {
            "id": student.id,
            "full_name": student.full_name,
            "group_name": student.group_name,
            "unique_pin": student.unique_pin,
            "parent_linked": False,
            "monthly_fee": fin.monthly_fee,
            "debt_amount": fin.debt_amount,
        },
    }


@router.post("/students/bulk-import")
async def bulk_import_students(
    request: Request,
    names_text: str = Body(...),
    group_name: str = Body("Asosiy guruh"),
    monthly_fee: int = Body(settings.DEFAULT_MONTHLY_FEE),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    raw_lines = [line.strip() for line in names_text.splitlines() if line.strip()]
    if not raw_lines:
        raise HTTPException(status_code=400, detail="Ro'yxat bo'sh")

    count_res = await db.execute(
        select(func.count(Student.id)).where(Student.center_id == active_center.id)
    )
    current_count = count_res.scalar() or 0
    limit = settings.get_student_limit(active_center.plan_type)

    if current_count >= limit:
        raise HTTPException(
            status_code=403,
            detail=f"O'quvchilar limiti ({limit} ta) to'lgan! Iltimos, PRO yoki MAX tarifga o'ting.",
        )

    added_count = 0
    clean_group = _normalize_sub_group(group_name, sub_teacher)
    clean_fee = max(0, int(monthly_fee))

    for line in raw_lines:
        if current_count + added_count >= limit:
            break
        clean_name = line.lstrip("0123456789.-) ").strip()
        if not clean_name:
            continue

        while True:
            pin = generate_student_pin()
            exists = await db.execute(select(Student).where(Student.unique_pin == pin))
            if not exists.scalar_one_or_none():
                break

        student = Student(
            center_id=active_center.id,
            unique_pin=pin,
            full_name=clean_name,
            group_name=clean_group,
        )
        db.add(student)
        await db.flush()

        db.add(
            StudentFinance(
                center_id=active_center.id,
                student_id=student.id,
                monthly_fee=clean_fee,
                debt_amount=0,
                last_payment_amount=0,
            )
        )
        added_count += 1

    await db.commit()
    return {"status": "ok", "added_count": added_count}


@router.put("/students/{student_id}")
async def update_student(
    request: Request,
    student_id: int,
    full_name: str = Body(...),
    group_name: str = Body(...),
    monthly_fee: Optional[int] = Body(None),
    debt_amount: Optional[int] = Body(None),
    unlink_parent: bool = Body(False),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    res = await db.execute(
        select(Student).where(
            Student.id == student_id, Student.center_id == active_center.id
        )
    )
    student = res.scalar_one_or_none()
    if not student or not _belongs_to_sub_teacher(student.group_name, sub_teacher):
        raise HTTPException(status_code=404, detail="O'quvchi topilmadi")

    if not full_name.strip():
        raise HTTPException(status_code=400, detail="F.I.Sh bo'sh bo'lishi mumkin emas")

    student.full_name = full_name.strip()
    student.group_name = _normalize_sub_group(group_name, sub_teacher)
    if unlink_parent:
        student.parent_telegram_id = None

    fin = await _get_or_create_finance(student.id, active_center.id, db)
    if monthly_fee is not None:
        fin.monthly_fee = max(0, int(monthly_fee))
    if debt_amount is not None:
        fin.debt_amount = max(0, int(debt_amount))

    await db.commit()
    return {"status": "ok"}


@router.delete("/students/{student_id}")
async def delete_student(
    request: Request,
    student_id: int,
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    if active_center.login == "demo" and request.headers.get("X-Demo-Mode") == "true":
        raise HTTPException(
            status_code=403,
            detail="Demo rejimda namuna o'quvchilarni o'chirish cheklangan!",
        )

    res = await db.execute(
        select(Student).where(
            Student.id == student_id, Student.center_id == active_center.id
        )
    )
    student = res.scalar_one_or_none()
    if not student or not _belongs_to_sub_teacher(student.group_name, sub_teacher):
        raise HTTPException(status_code=404, detail="O'quvchi topilmadi")

    await db.execute(delete(Submission).where(Submission.student_id == student.id))
    await db.execute(
        delete(StudentFinance).where(StudentFinance.student_id == student.id)
    )
    await db.execute(
        delete(AttendanceRecord).where(AttendanceRecord.student_id == student.id)
    )
    await db.delete(student)
    await db.commit()
    return {"status": "ok"}


@router.post("/students/bulk-delete")
async def bulk_delete_students(
    request: Request,
    student_ids: List[int] = Body(..., embed=True),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    if active_center.login == "demo" and request.headers.get("X-Demo-Mode") == "true":
        raise HTTPException(
            status_code=403,
            detail="Demo rejimda ommaviy o'chirish cheklangan!",
        )
    if not student_ids:
        raise HTTPException(status_code=400, detail="O'quvchilar tanlanmagan")

    res = await db.execute(
        select(Student).where(
            Student.id.in_(student_ids), Student.center_id == active_center.id
        )
    )
    valid_students = [
        st
        for st in res.scalars().all()
        if _belongs_to_sub_teacher(st.group_name, sub_teacher)
    ]
    valid_ids = [st.id for st in valid_students]
    if not valid_ids:
        raise HTTPException(status_code=404, detail="Topilmadi")

    await db.execute(delete(Submission).where(Submission.student_id.in_(valid_ids)))
    await db.execute(
        delete(StudentFinance).where(StudentFinance.student_id.in_(valid_ids))
    )
    await db.execute(
        delete(AttendanceRecord).where(AttendanceRecord.student_id.in_(valid_ids))
    )
    await db.execute(delete(Student).where(Student.id.in_(valid_ids)))
    await db.commit()
    return {"status": "ok", "deleted_count": len(valid_ids)}


@router.post("/students/bulk-group")
async def bulk_move_students_group(
    request: Request,
    student_ids: List[int] = Body(...),
    target_group: str = Body(...),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    clean_group = _normalize_sub_group(target_group, sub_teacher)
    if not student_ids or not clean_group:
        raise HTTPException(status_code=400, detail="Ma'lumotlar to'liq emas")

    res = await db.execute(
        select(Student).where(
            Student.id.in_(student_ids), Student.center_id == active_center.id
        )
    )
    students = [
        st
        for st in res.scalars().all()
        if _belongs_to_sub_teacher(st.group_name, sub_teacher)
    ]
    for st in students:
        st.group_name = clean_group
    await db.commit()
    return {"status": "ok", "updated_count": len(students)}


# ==================== EXAMS & SPEEDPAD ====================


@router.post("/exams")
async def create_exam(
    request: Request,
    payload: Dict[str, Any] = Body(...),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    total_q = int(payload.get("total_questions", 10))
    raw_keys = payload.get("answer_key", {})
    clean_keys = {}
    for i in range(1, total_q + 1):
        k = str(i)
        item = raw_keys.get(k, {})
        clean_keys[k] = {
            "ans": (item.get("ans") or "A").strip().upper(),
            "topic": (item.get("topic") or "Umumiy").strip(),
        }

    final_subject = _normalize_sub_exam_subject(payload.get("subject"), sub_teacher)
    exam = Exam(
        center_id=active_center.id,
        title=(payload.get("title") or "Blok test").strip() or "Blok test",
        subject=final_subject,
        total_questions=total_q,
        scoring_type=payload.get("scoring_type", "dtm"),
        answer_key=clean_keys,
    )
    db.add(exam)
    await db.commit()
    await db.refresh(exam)
    return {"status": "ok", "exam_id": exam.id}


@router.put("/exams/{exam_id}")
async def update_exam(
    request: Request,
    exam_id: int,
    payload: Dict[str, Any] = Body(...),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    res = await db.execute(
        select(Exam).where(Exam.id == exam_id, Exam.center_id == active_center.id)
    )
    exam = res.scalar_one_or_none()
    if not exam or not _belongs_to_sub_teacher(exam.subject, sub_teacher):
        raise HTTPException(status_code=404, detail="Test topilmadi")

    total_q = int(payload.get("total_questions", exam.total_questions))
    raw_keys = payload.get("answer_key", exam.answer_key)
    clean_keys = {}
    for i in range(1, total_q + 1):
        k = str(i)
        item = raw_keys.get(k, {})
        clean_keys[k] = {
            "ans": (item.get("ans") or "A").strip().upper(),
            "topic": (item.get("topic") or "Umumiy").strip(),
        }

    exam.title = (payload.get("title") or exam.title).strip()
    exam.subject = _normalize_sub_exam_subject(
        payload.get("subject") or exam.subject, sub_teacher
    )
    exam.scoring_type = payload.get("scoring_type") or exam.scoring_type
    exam.total_questions = total_q
    exam.answer_key = clean_keys

    await db.commit()
    await db.refresh(exam)
    await _recalculate_exam_submissions(exam, db)
    return {"status": "ok", "exam_id": exam.id}


@router.delete("/exams/{exam_id}")
async def delete_exam(
    request: Request,
    exam_id: int,
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    if active_center.login == "demo" and request.headers.get("X-Demo-Mode") == "true":
        raise HTTPException(status_code=403, detail="Demo testni o'chirish cheklangan!")

    res = await db.execute(
        select(Exam).where(Exam.id == exam_id, Exam.center_id == active_center.id)
    )
    exam = res.scalar_one_or_none()
    if not exam or not _belongs_to_sub_teacher(exam.subject, sub_teacher):
        raise HTTPException(status_code=404, detail="Test topilmadi")

    await db.execute(delete(Submission).where(Submission.exam_id == exam.id))
    await db.delete(exam)
    await db.commit()
    return {"status": "ok"}


@router.delete("/exams/{exam_id}/submissions/{student_id}")
async def delete_single_submission(
    request: Request,
    exam_id: int,
    student_id: int,
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    exam = (
        await db.execute(
            select(Exam).where(Exam.id == exam_id, Exam.center_id == active_center.id)
        )
    ).scalar_one_or_none()
    if not exam or not _belongs_to_sub_teacher(exam.subject, sub_teacher):
        raise HTTPException(status_code=404, detail="Imtihon topilmadi")

    await db.execute(
        delete(Submission).where(
            Submission.exam_id == exam_id, Submission.student_id == student_id
        )
    )
    await db.commit()

    if exam.scoring_type == "rash":
        await _recalculate_exam_submissions(exam, db)

    return {"status": "ok"}


@router.post("/speedpad/submit")
async def submit_speedpad_check(
    request: Request,
    exam_id: int = Body(...),
    student_id: int = Body(...),
    student_answers: Dict[str, str] = Body(...),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    exam = (
        await db.execute(
            select(Exam).where(Exam.id == exam_id, Exam.center_id == active_center.id)
        )
    ).scalar_one_or_none()
    student = (
        await db.execute(
            select(Student).where(
                Student.id == student_id, Student.center_id == active_center.id
            )
        )
    ).scalar_one_or_none()
    if (
        not exam
        or not student
        or not _belongs_to_sub_teacher(exam.subject, sub_teacher)
        or not _belongs_to_sub_teacher(student.group_name, sub_teacher)
    ):
        raise HTTPException(status_code=404, detail="Topilmadi")

    eval_result = GradingEngine.evaluate_submission(
        answer_key=exam.answer_key,
        student_answers=student_answers,
        scoring_type=exam.scoring_type,
        total_questions=exam.total_questions,
    )

    sub_res = await db.execute(
        select(Submission).where(
            Submission.exam_id == exam.id, Submission.student_id == student.id
        )
    )
    submission = sub_res.scalar_one_or_none()

    if submission:
        submission.student_answers = student_answers
        submission.correct_count = eval_result["correct_count"]
        submission.wrong_count = eval_result["wrong_count"]
        submission.score = eval_result["score"]
        submission.percentage = eval_result["percentage"]
        submission.topic_analysis = eval_result["topic_analysis"]
    else:
        submission = Submission(
            exam_id=exam.id,
            student_id=student.id,
            student_answers=student_answers,
            correct_count=eval_result["correct_count"],
            wrong_count=eval_result["wrong_count"],
            score=eval_result["score"],
            percentage=eval_result["percentage"],
            topic_analysis=eval_result["topic_analysis"],
            checked_by="speedpad",
        )
        db.add(submission)

    await db.commit()
    await db.refresh(submission)

    if exam.scoring_type == "rash":
        all_subs_res = await db.execute(
            select(Submission).where(Submission.exam_id == exam.id)
        )
        all_subs = all_subs_res.scalars().all()
        rash_input = [
            {"submission_id": s.id, "answers": s.student_answers} for s in all_subs
        ]
        updated_scores = GradingEngine.recalculate_rash_scores(
            answer_key=exam.answer_key,
            all_submissions_answers=rash_input,
            total_questions=exam.total_questions,
        )
        for s in all_subs:
            if s.id in updated_scores:
                s.score = updated_scores[s.id]
        await db.commit()
        await db.refresh(submission)

    return {
        "status": "ok",
        "submission": {
            "submission_id": submission.id,
            "student_id": student.id,
            "student_name": student.full_name,
            "correct_count": submission.correct_count,
            "wrong_count": submission.wrong_count,
            "score": submission.score,
            "percentage": submission.percentage,
            "student_answers": submission.student_answers,
            "topic_analysis": submission.topic_analysis,
        },
    }


@router.get("/exams/{exam_id}/student/{student_id}/pdf")
async def download_student_xray_pdf(
    request: Request,
    exam_id: int,
    student_id: int,
    tg_id: Optional[int] = Query(None),
    tg_sig: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    exam = (
        await db.execute(select(Exam).where(Exam.id == exam_id))
    ).scalar_one_or_none()
    student = (
        await db.execute(select(Student).where(Student.id == student_id))
    ).scalar_one_or_none()
    if not exam or not student or exam.center_id != student.center_id:
        raise HTTPException(status_code=404, detail="Topilmadi")

    center = (
        await db.execute(select(Center).where(Center.id == exam.center_id))
    ).scalar_one_or_none()
    await _verify_pdf_access(request, center, tg_id, tg_sig, db)

    sub = (
        await db.execute(
            select(Submission).where(
                Submission.exam_id == exam_id, Submission.student_id == student_id
            )
        )
    ).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=404, detail="Natija yo'q")

    all_subs = (
        (
            await db.execute(
                select(Submission)
                .where(Submission.exam_id == exam_id)
                .order_by(Submission.score.desc())
            )
        )
        .scalars()
        .all()
    )
    rank = next(
        (i for i, s in enumerate(all_subs, start=1) if s.student_id == student.id), 1
    )

    pdf_bytes = PDFGenerator.generate_student_xray_pdf(
        center_name=center.name if center else settings.PROJECT_NAME,
        exam_title=exam.title,
        subject=exam.subject,
        scoring_type=exam.scoring_type,
        student_name=student.full_name,
        student_pin=student.unique_pin,
        rank=rank,
        total_students=len(all_subs),
        score=sub.score,
        correct_count=sub.correct_count,
        total_questions=exam.total_questions,
        percentage=sub.percentage,
        topic_analysis=sub.topic_analysis,
    )
    filename = f"Rentgen_{student.full_name.replace(' ', '_')}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


@router.get("/exams/{exam_id}/ranking-pdf")
async def download_group_ranking_pdf(
    request: Request,
    exam_id: int,
    tg_id: Optional[int] = Query(None),
    tg_sig: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    exam = (
        await db.execute(select(Exam).where(Exam.id == exam_id))
    ).scalar_one_or_none()
    if not exam:
        raise HTTPException(status_code=404, detail="Imtihon topilmadi")

    center = (
        await db.execute(select(Center).where(Center.id == exam.center_id))
    ).scalar_one_or_none()
    await _verify_pdf_access(request, center, tg_id, tg_sig, db)

    all_subs = (
        (
            await db.execute(
                select(Submission)
                .where(Submission.exam_id == exam_id)
                .order_by(Submission.score.desc())
            )
        )
        .scalars()
        .all()
    )
    students_map = {
        s.id: s
        for s in (
            await db.execute(select(Student).where(Student.center_id == exam.center_id))
        )
        .scalars()
        .all()
    }
    ranked_rows = [
        {
            "student_name": (
                students_map[s.student_id].full_name
                if s.student_id in students_map
                else "O'quvchi"
            ),
            "correct_count": s.correct_count,
            "wrong_count": s.wrong_count,
            "percentage": s.percentage,
            "score": s.score,
        }
        for s in all_subs
    ]
    pdf_bytes = PDFGenerator.generate_group_ranking_pdf(
        center_name=center.name if center else settings.PROJECT_NAME,
        exam_title=exam.title,
        subject=exam.subject,
        scoring_type=exam.scoring_type,
        ranked_rows=ranked_rows,
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="Reyting_{exam.id}.pdf"'},
    )


@router.post("/exams/{exam_id}/publish-telegram")
async def publish_results_to_telegram(
    request: Request,
    exam_id: int,
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    active_center, sub_teacher = await _resolve_center_and_sub_teacher(
        request, db, center
    )
    if not bot_module.bot_instance:
        return {"status": "warning", "message": "Bot token kiritilmagan"}
    exam = (
        await db.execute(
            select(Exam).where(Exam.id == exam_id, Exam.center_id == active_center.id)
        )
    ).scalar_one_or_none()
    if not exam or not _belongs_to_sub_teacher(exam.subject, sub_teacher):
        raise HTTPException(status_code=404, detail="Imtihon topilmadi")

    all_subs = (
        (await db.execute(select(Submission).where(Submission.exam_id == exam_id)))
        .scalars()
        .all()
    )
    sent = 0
    for s in all_subs:
        st = (
            await db.execute(select(Student).where(Student.id == s.student_id))
        ).scalar_one_or_none()
        if (
            st
            and _belongs_to_sub_teacher(st.group_name, sub_teacher)
            and st.parent_telegram_id
        ):
            try:
                await bot_module.send_latest_student_pdf(st.parent_telegram_id, st, db)
                sent += 1
            except Exception:
                pass
    return {"status": "ok", "message": f"{sent} ta ota-onaga yuborildi!"}
