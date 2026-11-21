import re
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy import case, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    extract_bearer_or_cookie_token,
    extract_verified_telegram_identity,
    require_active_center,
)
from app.bot import router as bot_module
from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    build_content_disposition,
    decode_access_token,
    generate_student_pin,
)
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
from app.services.grading_engine import GradingEngine
from app.services.pdf_generator import PDFGenerator

router = APIRouter(
    prefix="/api/teacher", tags=["Teacher, Sub-Teachers, Attendance & CRM"]
)


# ==================== HELPER & STRICT ISOLATION FUNCTIONS ====================


def _extract_verified_tg_id(request: Optional[Request]) -> Optional[int]:
    if not request:
        return None
    # Agar foydalanuvchi /center web-portaliga JWT bilan kirgan bo'lsa, u Direktor hisoblanadi
    if getattr(request.state, "auth_method", None) == "jwt":
        return None
    cached_tg = getattr(request.state, "verified_tg_id", None)
    if cached_tg:
        return int(cached_tg)
    try:
        tg_id, _ = extract_verified_telegram_identity(request)
        return tg_id
    except HTTPException:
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
    """
    Qat'iy fan/guruh izolyatsiyasi:
    Eski 'target in subj_key' xatosi olib tashlandi ("A" guruhi "Matematika"ga tushib qolmaydi).
    """
    if not sub_teacher:
        return True
    subj_key = re.sub(r"\s+", " ", (sub_teacher.subject or "").strip().lower())
    target = re.sub(r"\s+", " ", (item_group_or_subject or "").strip().lower())
    if not subj_key or not target:
        return False
    if target == subj_key:
        return True
    if target.startswith(
        (f"{subj_key} ", f"{subj_key}-", f"{subj_key}(", f"{subj_key}/", f"{subj_key}:")
    ):
        return True
    if len(subj_key) >= 3 and re.search(rf"(?<!\w){re.escape(subj_key)}(?!\w)", target):
        return True
    return False


def _normalize_sub_group(
    raw_group: Optional[str], sub_teacher: Optional[SubTeacher]
) -> str:
    clean = (raw_group or "").strip()
    if not sub_teacher or not (sub_teacher.subject or "").strip():
        return clean or "Asosiy guruh"
    subj = sub_teacher.subject.strip()
    if not clean or clean.lower() in ("asosiy guruh", "all", "umumiy"):
        return subj
    if not _belongs_to_sub_teacher(clean, sub_teacher):
        return f"{subj} - {clean}"
    return clean


def _normalize_sub_exam_subject(
    raw_subject: Optional[str], sub_teacher: Optional[SubTeacher]
) -> str:
    clean = (raw_subject or "").strip()
    if not sub_teacher or not (sub_teacher.subject or "").strip():
        return clean or "Matematika"
    subj = sub_teacher.subject.strip()
    if not clean or (clean.lower() == "matematika" and subj.lower() != "matematika"):
        return subj
    if not _belongs_to_sub_teacher(clean, sub_teacher):
        return f"{subj} ({clean})"
    return clean


async def _verify_pdf_access(
    request: Request,
    center: Optional[Center],
    db: AsyncSession,
    exam_subject: Optional[str] = None,
    student_group: Optional[str] = None,
) -> Optional[SubTeacher]:
    """
    PDF yuklab olishda JWT (Web-Portal direktori) va Telegram (Mini App) avtorizatsiyasini
    birdek qo'llab-quvvatlaydi hamda fan o'qituvchisi uchun IDOR zaifligini 100% yopadi.
    """
    if not center:
        raise HTTPException(status_code=404, detail="Markaz topilmadi")
    if center.login == "demo":
        return None

    # 1. JWT Cookie yoki Bearer Token (Web-portal /center dan kirgan Direktor yoki SuperAdmin)
    token = extract_bearer_or_cookie_token(request, ("access_token", "admin_token"))
    if token:
        payload = decode_access_token(token)
        if payload:
            if payload.get("role") == "superadmin":
                return None
            if payload.get("center_id") and int(payload["center_id"]) == center.id:
                if not center.has_valid_subscription:
                    raise HTTPException(status_code=403, detail="Obuna muddati tugagan")
                return None

    # 2. Telegram WebApp initData yoki kriptografik imzolangan tg_id + tg_sig
    tg_id, _ = extract_verified_telegram_identity(request)
    if not tg_id:
        raise HTTPException(
            status_code=403,
            detail="Xavfsizlik xatosi: PDF yuklash uchun tizimga kiring",
        )

    if not center.has_valid_subscription:
        raise HTTPException(status_code=403, detail="Obuna muddati tugagan")

    if center.owner_telegram_id and center.owner_telegram_id == tg_id:
        return None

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
            detail="Ruxsat yo'q: Bu ma'lumot boshqa o'quv markaziga tegishli",
        )

    # Fan ustozi faqat o'z fani / guruhi PDF ini yuklay oladi (IDOR yopildi)
    if exam_subject and not _belongs_to_sub_teacher(exam_subject, sub_t):
        raise HTTPException(
            status_code=403,
            detail="Ruxsat yo'q: Bu imtihon boshqa fan ustoziga tegishli",
        )
    if student_group and not _belongs_to_sub_teacher(student_group, sub_t):
        raise HTTPException(
            status_code=403, detail="Ruxsat yo'q: Bu o'quvchi boshqa guruhga tegishli"
        )
    return sub_t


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
        await db.flush()
    return fin


def _month_start_utc() -> datetime:
    now = datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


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

    all_students = (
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

    all_exams = (
        (
            await db.execute(
                select(Exam)
                .where(Exam.center_id == active_center.id)
                .order_by(Exam.id.desc())
            )
        )
        .scalars()
        .all()
    )

    submissions = (
        (
            await db.execute(
                select(Submission).join(Exam).where(Exam.center_id == active_center.id)
            )
        )
        .scalars()
        .all()
    )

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

    # Moliyaviy holatlar (1 ta so'rov)
    fin_res = await db.execute(
        select(StudentFinance).where(StudentFinance.center_id == active_center.id)
    )
    fin_map: Dict[int, StudentFinance] = {
        f.student_id: f for f in fin_res.scalars().all()
    }

    # Haqiqiy joriy oylik tushum (PaymentTransaction jadvalidan SQL GROUP BY orqali)
    month_start = _month_start_utc()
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

    # Bugungi davomat (1 ta so'rov)
    att_res = await db.execute(
        select(AttendanceRecord.student_id, AttendanceRecord.status).where(
            AttendanceRecord.center_id == active_center.id,
            AttendanceRecord.att_date == target_date,
        )
    )
    att_today_map: Dict[int, str] = {int(sid): st for sid, st in att_res.all()}

    # Umumiy davomat foizi — BARCHA qatorlarni tortmasdan SQL GROUP BY orqali hisoblash!
    att_agg_rows = (
        await db.execute(
            select(
                AttendanceRecord.student_id,
                func.count(AttendanceRecord.id).label("total"),
                func.sum(
                    case(
                        (AttendanceRecord.status.in_(["present", "late"]), 1),
                        else_=0,
                    )
                ).label("present"),
            )
            .where(AttendanceRecord.center_id == active_center.id)
            .group_by(AttendanceRecord.student_id)
        )
    ).all()
    att_stats: Dict[int, Tuple[int, int]] = {
        int(sid): (int(total), int(present or 0))
        for sid, total, present in att_agg_rows
    }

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

        # Haqiqiy to'langan mablag': yangi tranzaksiyalar bor bo'lsa faqat ulardan,
        # aks holda eski yozuvlardagi last_payment_amount dan (soxta m_fee - debt olib tashlandi!)
        collected = monthly_paid_map.get(st.id, 0) if has_any_tx > 0 else last_paid

        total_expected_income += m_fee
        total_collected_income += collected
        if debt > 0:
            total_debt += debt
            debtors_count += 1

        att_total, att_present = att_stats.get(st.id, (0, 0))
        att_rate = round((att_present / att_total) * 100) if att_total > 0 else 100

        students_payload.append(
            {
                "id": st.id,
                "full_name": st.full_name,
                "group_name": st.group_name,
                "unique_pin": st.unique_pin,
                "parent_linked": bool(st.parent_telegram_id),
                "monthly_fee": m_fee,
                "debt_amount": debt,
                "collected_this_month": collected,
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

    center_info: Dict[str, Any] = {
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
    }
    # Direktor sozlamalar bo'limi uchun qo'shimcha profil ma'lumotlari (fan ustoziga yopiq)
    if not sub_teacher:
        center_info["login"] = active_center.login
        center_info["phone"] = active_center.phone or ""
        center_info["owner_telegram_id"] = active_center.owner_telegram_id

    return {
        "center": center_info,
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
            for ex in exams
        ],
        "sub_teachers": sub_teachers_list,
    }


# ==================== SUB-TEACHERS MANAGEMENT ====================


@router.post("/sub-teachers")
async def add_sub_teacher(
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
    return {"status": "ok", "message": f"{full_name.strip()} muvaffaqiyatli saqlandi!"}


@router.delete("/sub-teachers/{sub_id}")
async def delete_sub_teacher(
    request: Request,
    sub_id: int,
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    _, sub_teacher = await _resolve_center_and_sub_teacher(request, db, center)
    if sub_teacher:
        raise HTTPException(
            status_code=403,
            detail="Faqat o'quv markaz direktori ustozni o'chira oladi!",
        )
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


# ==================== ATTENDANCE ROUTES (N+1 YO'QOTILDI) ====================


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

    clean_date = att_date.strip()[:16]
    existing = (
        (
            await db.execute(
                select(AttendanceRecord).where(
                    AttendanceRecord.center_id == active_center.id,
                    AttendanceRecord.student_id == student_id,
                    AttendanceRecord.att_date == clean_date,
                )
            )
        )
        .scalars()
        .first()
    )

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
    if status not in ("present", "absent", "late"):
        raise HTTPException(status_code=400, detail="Noto'g'ri holat")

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

    clean_date = att_date.strip()[:16]
    # 1 ta batch SELECT (N+1 o'rniga)
    existing_recs = (
        (
            await db.execute(
                select(AttendanceRecord).where(
                    AttendanceRecord.center_id == active_center.id,
                    AttendanceRecord.att_date == clean_date,
                )
            )
        )
        .scalars()
        .all()
    )
    existing_map = {rec.student_id: rec for rec in existing_recs}

    for st in students:
        rec = existing_map.get(st.id)
        if rec:
            rec.status = status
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

    clean_date = att_date.strip()[:16]
    # 1 ta JOIN so'rov (N+1 o'rniga)
    rows = (
        await db.execute(
            select(AttendanceRecord, Student)
            .join(Student, Student.id == AttendanceRecord.student_id)
            .where(
                AttendanceRecord.center_id == active_center.id,
                AttendanceRecord.att_date == clean_date,
                AttendanceRecord.status.in_(["absent", "late"]),
                Student.parent_telegram_id.is_not(None),
            )
        )
    ).all()

    if not rows:
        return {
            "status": "ok",
            "message": "Bugun dars qoldirgan (ota-onasi ulangan) o'quvchilar yo'q!",
        }

    sent_count = 0
    for rec, student in rows:
        if not _belongs_to_sub_teacher(student.group_name, sub_teacher):
            continue
        status_label = (
            "❌ <b>Darsga kelmadi (Sababsiz)</b>"
            if rec.status == "absent"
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


# ==================== FINANCE & DEBT ROUTES (HAQIQIY KASSA) ====================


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
    if action not in ("pay", "add_debt", "set_debt"):
        raise HTTPException(status_code=400, detail="Noto'g'ri moliya amali")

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
        if clean_amount > 0:
            db.add(
                PaymentTransaction(
                    center_id=active_center.id,
                    student_id=student.id,
                    amount=clean_amount,
                    tx_type="pay",
                    note=f"To'lov qabul qilindi ({today_str})",
                )
            )
    elif action == "add_debt":
        fin.debt_amount += clean_amount
        if clean_amount > 0:
            db.add(
                PaymentTransaction(
                    center_id=active_center.id,
                    student_id=student.id,
                    amount=clean_amount,
                    tx_type="add_debt",
                    note="Qo'shimcha qarz yozildi",
                )
            )
    elif action == "set_debt":
        fin.debt_amount = clean_amount
        db.add(
            PaymentTransaction(
                center_id=active_center.id,
                student_id=student.id,
                amount=clean_amount,
                tx_type="set_debt",
                note="Qarz qo'lda o'rnatildi",
            )
        )

    await db.commit()

    if (
        action == "pay"
        and student.parent_telegram_id
        and bot_module.bot_instance
        and clean_amount > 0
    ):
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

    # 1 ta batch SELECT (N+1 o'rniga)
    fin_rows = (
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
    fin_map = {f.student_id: f for f in fin_rows}

    charged = 0
    for st in students:
        fin = fin_map.get(st.id)
        if not fin:
            fin = StudentFinance(
                center_id=active_center.id,
                student_id=st.id,
                monthly_fee=settings.DEFAULT_MONTHLY_FEE,
                debt_amount=settings.DEFAULT_MONTHLY_FEE,
                last_payment_amount=0,
            )
            db.add(fin)
        else:
            fin.debt_amount += fin.monthly_fee

        db.add(
            PaymentTransaction(
                center_id=active_center.id,
                student_id=st.id,
                amount=fin.monthly_fee,
                tx_type="charge_monthly",
                note=f"Oylik to'lov hisoblandi ({st.group_name})",
            )
        )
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

    # 1 ta JOIN so'rov (N+1 o'rniga)
    rows = (
        await db.execute(
            select(StudentFinance, Student)
            .join(Student, Student.id == StudentFinance.student_id)
            .where(
                StudentFinance.center_id == active_center.id,
                StudentFinance.debt_amount > 0,
                Student.parent_telegram_id.is_not(None),
            )
        )
    ).all()

    if not rows:
        return {
            "status": "ok",
            "message": "Ota-onasi ulangan qarzdor o'quvchilar yo'q!",
        }

    sent_count = 0
    for fin, student in rows:
        if not _belongs_to_sub_teacher(student.group_name, sub_teacher):
            continue
        msg = (
            f"💳 <b>TO'LOV ESLATMASI</b>\n\n"
            f"Farzandingiz <b>{student.full_name}</b> ({student.group_name}) uchun "
            f"<b>{active_center.name}</b> markazida qarzdorlik mavjud:\n\n"
            f"🔴 Qarz: <b>{fin.debt_amount:,} so'm</b>"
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
    current_count = (
        await db.execute(
            select(func.count(Student.id)).where(Student.center_id == active_center.id)
        )
    ).scalar() or 0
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
        exists = await db.execute(select(Student.id).where(Student.unique_pin == pin))
        if not exists.scalar_one_or_none():
            break

    final_group = _normalize_sub_group(group_name, sub_teacher)
    student = Student(
        center_id=active_center.id,
        unique_pin=pin,
        full_name=full_name.strip()[:150],
        group_name=final_group[:80],
    )
    db.add(student)
    await db.flush()

    fin = StudentFinance(
        center_id=active_center.id,
        student_id=student.id,
        monthly_fee=max(0, int(monthly_fee)),
        debt_amount=max(0, int(debt_amount)),
        last_payment_amount=0,
    )
    db.add(fin)
    await db.commit()
    await db.refresh(student)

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
    raw_lines = [line.strip() for line in names_text.splitlines() if line.strip()][:500]
    if not raw_lines:
        raise HTTPException(status_code=400, detail="Ro'yxat bo'sh")

    current_count = (
        await db.execute(
            select(func.count(Student.id)).where(Student.center_id == active_center.id)
        )
    ).scalar() or 0
    limit = settings.get_student_limit(active_center.plan_type)

    if current_count >= limit:
        raise HTTPException(
            status_code=403,
            detail=f"O'quvchilar limiti ({limit} ta) to'lgan! Iltimos, PRO yoki MAX tarifga o'ting.",
        )

    existing_pins = set((await db.execute(select(Student.unique_pin))).scalars().all())

    added_count = 0
    clean_group = _normalize_sub_group(group_name, sub_teacher)[:80]
    clean_fee = max(0, int(monthly_fee))

    for line in raw_lines:
        if current_count + added_count >= limit:
            break
        clean_name = line.lstrip("0123456789.-) ").strip()[:150]
        if not clean_name:
            continue

        while True:
            pin = generate_student_pin()
            if pin not in existing_pins:
                existing_pins.add(pin)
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
    student = (
        await db.execute(
            select(Student).where(
                Student.id == student_id, Student.center_id == active_center.id
            )
        )
    ).scalar_one_or_none()
    if not student or not _belongs_to_sub_teacher(student.group_name, sub_teacher):
        raise HTTPException(status_code=404, detail="O'quvchi topilmadi")

    if not full_name.strip():
        raise HTTPException(status_code=400, detail="F.I.Sh bo'sh bo'lishi mumkin emas")

    student.full_name = full_name.strip()[:150]
    student.group_name = _normalize_sub_group(group_name, sub_teacher)[:80]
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

    student = (
        await db.execute(
            select(Student).where(
                Student.id == student_id, Student.center_id == active_center.id
            )
        )
    ).scalar_one_or_none()
    if not student or not _belongs_to_sub_teacher(student.group_name, sub_teacher):
        raise HTTPException(status_code=404, detail="O'quvchi topilmadi")

    await db.execute(delete(Submission).where(Submission.student_id == student.id))
    await db.execute(
        delete(PaymentTransaction).where(PaymentTransaction.student_id == student.id)
    )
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
    valid_ids = [
        st.id
        for st in res.scalars().all()
        if _belongs_to_sub_teacher(st.group_name, sub_teacher)
    ]
    if not valid_ids:
        raise HTTPException(status_code=404, detail="Topilmadi")

    await db.execute(delete(Submission).where(Submission.student_id.in_(valid_ids)))
    await db.execute(
        delete(PaymentTransaction).where(PaymentTransaction.student_id.in_(valid_ids))
    )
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
    clean_group = _normalize_sub_group(target_group, sub_teacher)[:80]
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
    total_q = max(1, min(150, int(payload.get("total_questions", 10))))
    raw_keys = payload.get("answer_key", {}) or {}
    clean_keys = {}
    for i in range(1, total_q + 1):
        k = str(i)
        item = raw_keys.get(k, {})
        if isinstance(item, str):
            clean_keys[k] = {"ans": item.strip().upper() or "A", "topic": "Umumiy"}
        else:
            clean_keys[k] = {
                "ans": (item.get("ans") or "A").strip().upper(),
                "topic": (item.get("topic") or "Umumiy").strip()[:80],
            }

    final_subject = _normalize_sub_exam_subject(payload.get("subject"), sub_teacher)[
        :100
    ]
    scoring = str(payload.get("scoring_type", "dtm")).strip().lower()
    if scoring not in ("standard", "dtm", "rash"):
        scoring = "dtm"

    exam = Exam(
        center_id=active_center.id,
        title=((payload.get("title") or "Blok test").strip() or "Blok test")[:200],
        subject=final_subject,
        total_questions=total_q,
        scoring_type=scoring,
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
    exam = (
        await db.execute(
            select(Exam).where(Exam.id == exam_id, Exam.center_id == active_center.id)
        )
    ).scalar_one_or_none()
    if not exam or not _belongs_to_sub_teacher(exam.subject, sub_teacher):
        raise HTTPException(status_code=404, detail="Test topilmadi")

    total_q = max(
        1, min(150, int(payload.get("total_questions", exam.total_questions)))
    )
    raw_keys = payload.get("answer_key", exam.answer_key) or {}
    clean_keys = {}
    for i in range(1, total_q + 1):
        k = str(i)
        item = raw_keys.get(k, {})
        if isinstance(item, str):
            clean_keys[k] = {"ans": item.strip().upper() or "A", "topic": "Umumiy"}
        else:
            clean_keys[k] = {
                "ans": (item.get("ans") or "A").strip().upper(),
                "topic": (item.get("topic") or "Umumiy").strip()[:80],
            }

    exam.title = ((payload.get("title") or exam.title).strip())[:200]
    exam.subject = _normalize_sub_exam_subject(
        payload.get("subject") or exam.subject, sub_teacher
    )[:100]
    scoring = str(payload.get("scoring_type") or exam.scoring_type).strip().lower()
    if scoring in ("standard", "dtm", "rash"):
        exam.scoring_type = scoring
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

    exam = (
        await db.execute(
            select(Exam).where(Exam.id == exam_id, Exam.center_id == active_center.id)
        )
    ).scalar_one_or_none()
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

    if sub_teacher:
        student = (
            await db.execute(
                select(Student).where(
                    Student.id == student_id, Student.center_id == active_center.id
                )
            )
        ).scalar_one_or_none()
        if not student or not _belongs_to_sub_teacher(student.group_name, sub_teacher):
            raise HTTPException(status_code=403, detail="Ruxsat yo'q")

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

    submission = (
        await db.execute(
            select(Submission).where(
                Submission.exam_id == exam.id, Submission.student_id == student.id
            )
        )
    ).scalar_one_or_none()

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
        all_subs = (
            (await db.execute(select(Submission).where(Submission.exam_id == exam.id)))
            .scalars()
            .all()
        )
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
    await _verify_pdf_access(
        request,
        center,
        db,
        exam_subject=exam.subject,
        student_group=student.group_name,
    )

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
                select(Submission.student_id)
                .where(Submission.exam_id == exam_id)
                .order_by(Submission.score.desc())
            )
        )
        .scalars()
        .all()
    )
    rank = next((i for i, sid in enumerate(all_subs, start=1) if sid == student.id), 1)

    pdf_bytes = await PDFGenerator.generate_student_xray_pdf_async(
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
        bot_username=settings.BOT_USERNAME,
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": build_content_disposition(
                "Rentgen", student.full_name
            )
        },
    )


@router.get("/exams/{exam_id}/ranking-pdf")
async def download_group_ranking_pdf(
    request: Request,
    exam_id: int,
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
    sub_t = await _verify_pdf_access(request, center, db, exam_subject=exam.subject)

    rows = (
        await db.execute(
            select(Submission, Student)
            .join(Student, Student.id == Submission.student_id)
            .where(Submission.exam_id == exam_id)
            .order_by(Submission.score.desc())
        )
    ).all()

    ranked_rows = []
    for sub, st in rows:
        if sub_t and not _belongs_to_sub_teacher(st.group_name, sub_t):
            continue
        ranked_rows.append(
            {
                "student_name": st.full_name,
                "correct_count": sub.correct_count,
                "wrong_count": sub.wrong_count,
                "percentage": sub.percentage,
                "score": sub.score,
            }
        )

    pdf_bytes = await PDFGenerator.generate_group_ranking_pdf_async(
        center_name=center.name if center else settings.PROJECT_NAME,
        exam_title=exam.title,
        subject=exam.subject,
        scoring_type=exam.scoring_type,
        ranked_rows=ranked_rows,
        bot_username=settings.BOT_USERNAME,
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": build_content_disposition("Reyting", f"{exam.id}")
        },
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

    # 1 ta JOIN so'rov (N+1 o'rniga)
    rows = (
        await db.execute(
            select(Submission, Student)
            .join(Student, Student.id == Submission.student_id)
            .where(
                Submission.exam_id == exam_id,
                Student.parent_telegram_id.is_not(None),
            )
        )
    ).all()

    sent = 0
    for _, st in rows:
        if not _belongs_to_sub_teacher(st.group_name, sub_teacher):
            continue
        try:
            ok = await bot_module.send_latest_student_pdf(
                st.parent_telegram_id, st, db, exam_id=exam.id
            )
            if ok:
                sent += 1
        except Exception:
            pass

    return {"status": "ok", "message": f"{sent} ta ota-onaga yuborildi!"}
