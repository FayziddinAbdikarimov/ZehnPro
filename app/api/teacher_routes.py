from typing import Any, Dict, Optional
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_active_center
from app.bot import router as bot_module
from app.core.database import get_db
from app.core.security import generate_student_pin
from app.models.center import Center
from app.models.exam import Exam
from app.models.student import Student
from app.models.submission import Submission
from app.services.grading_engine import GradingEngine
from app.services.pdf_generator import PDFGenerator

router = APIRouter(prefix="/api/teacher", tags=["Teacher & Speed-Pad"])


@router.get("/dashboard-data")
async def get_teacher_dashboard(
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    stud_res = await db.execute(
        select(Student).where(Student.center_id == center.id).order_by(Student.full_name)
    )
    students = stud_res.scalars().all()

    exam_res = await db.execute(
        select(Exam).where(Exam.center_id == center.id).order_by(Exam.id.desc())
    )
    exams = exam_res.scalars().all()

    sub_res = await db.execute(
        select(Submission).join(Exam).where(Exam.center_id == center.id)
    )
    submissions = sub_res.scalars().all()

    subs_by_exam: Dict[int, Dict[int, Any]] = {}
    for s in submissions:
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

    return {
        "center": {
            "id": center.id,
            "name": center.name,
            "plan_type": center.plan_type.upper(),
            "subscription_until": center.subscription_until.strftime("%d.%m.%Y") if center.subscription_until else "Cheksiz",
        },
        "students": [
            {
                "id": st.id,
                "full_name": st.full_name,
                "group_name": st.group_name,
                "unique_pin": st.unique_pin,
                "parent_linked": bool(st.parent_telegram_id),
            }
            for st in students
        ],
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
    }


@router.post("/students")
async def add_student(
    full_name: str = Body(..., embed=True),
    group_name: str = Body("Asosiy guruh", embed=True),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    if not full_name.strip():
        raise HTTPException(status_code=400, detail="O'quvchi F.I.Sh kiritilishi shart")

    while True:
        pin = generate_student_pin()
        exists = await db.execute(select(Student).where(Student.unique_pin == pin))
        if not exists.scalar_one_or_none():
            break

    student = Student(
        center_id=center.id,
        unique_pin=pin,
        full_name=full_name.strip(),
        group_name=group_name.strip() or "Asosiy guruh",
    )
    db.add(student)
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
        },
    }


@router.post("/exams")
async def create_exam(
    payload: Dict[str, Any] = Body(...),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    total_q = int(payload.get("total_questions", 10))
    raw_keys = payload.get("answer_key", {})

    clean_keys = {}
    for i in range(1, total_q + 1):
        k = str(i)
        item = raw_keys.get(k, {})
        clean_keys[k] = {
            "ans": (item.get("ans") or "A").strip().upper(),
            "topic": (item.get("topic") or "Umumiy mavzular").strip(),
        }

    exam = Exam(
        center_id=center.id,
        title=payload.get("title", "Blok test").strip(),
        subject=payload.get("subject", "Matematika").strip(),
        total_questions=total_q,
        scoring_type=payload.get("scoring_type", "dtm"),
        answer_key=clean_keys,
    )
    db.add(exam)
    await db.commit()
    await db.refresh(exam)
    return {"status": "ok", "exam_id": exam.id}


@router.post("/speedpad/submit")
async def submit_speedpad_check(
    exam_id: int = Body(...),
    student_id: int = Body(...),
    student_answers: Dict[str, str] = Body(...),
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    exam_res = await db.execute(
        select(Exam).where(Exam.id == exam_id, Exam.center_id == center.id)
    )
    exam = exam_res.scalar_one_or_none()
    if not exam:
        raise HTTPException(status_code=404, detail="Imtihon topilmadi")

    stud_res = await db.execute(
        select(Student).where(Student.id == student_id, Student.center_id == center.id)
    )
    student = stud_res.scalar_one_or_none()
    if not student:
        raise HTTPException(status_code=404, detail="O'quvchi topilmadi")

    eval_result = GradingEngine.evaluate_submission(
        answer_key=exam.answer_key,
        student_answers=student_answers,
        scoring_type=exam.scoring_type,
        total_questions=exam.total_questions,
    )

    existing_res = await db.execute(
        select(Submission).where(
            Submission.exam_id == exam.id,
            Submission.student_id == student.id,
        )
    )
    submission = existing_res.scalar_one_or_none()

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
    exam_id: int,
    student_id: int,
    tg_id: Optional[int] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Bitta o'quvchining shaxsiy QR-kodli 'Bilim Rentgeni' PDF faylini yuklab olish."""
    exam = (await db.execute(select(Exam).where(Exam.id == exam_id))).scalar_one_or_none()
    student = (await db.execute(select(Student).where(Student.id == student_id))).scalar_one_or_none()

    # Izolyatsiya tekshiruvi: o'quvchi va imtihon bitta markazga tegishli bo'lishi shart
    if not exam or not student or exam.center_id != student.center_id:
        raise HTTPException(status_code=404, detail="Natija topilmadi")

    center = (await db.execute(select(Center).where(Center.id == exam.center_id))).scalar_one_or_none()
    if tg_id and center and center.owner_telegram_id and center.owner_telegram_id != tg_id:
        raise HTTPException(status_code=403, detail="Ruxsat yo'q: Bu o'quvchi boshqa ustozga tegishli")

    sub = (
        await db.execute(
            select(Submission).where(Submission.exam_id == exam_id, Submission.student_id == student_id)
        )
    ).scalar_one_or_none()

    if not sub:
        raise HTTPException(status_code=404, detail="Natija topilmadi")

    all_subs = (
        await db.execute(
            select(Submission).where(Submission.exam_id == exam_id).order_by(Submission.score.desc())
        )
    ).scalars().all()
    rank = next((i for i, s in enumerate(all_subs, start=1) if s.student_id == student.id), 1)

    pdf_bytes = PDFGenerator.generate_student_xray_pdf(
        center_name=center.name if center else "ZehnPro Markazi",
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
    exam_id: int,
    tg_id: Optional[int] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Guruhning umumiy Reyting jadvali PDF faylini ochish / yuklab olish."""
    exam = (await db.execute(select(Exam).where(Exam.id == exam_id))).scalar_one_or_none()
    if not exam:
        raise HTTPException(status_code=404, detail="Imtihon topilmadi")

    center = (await db.execute(select(Center).where(Center.id == exam.center_id))).scalar_one_or_none()
    if tg_id and center and center.owner_telegram_id and center.owner_telegram_id != tg_id:
        raise HTTPException(status_code=403, detail="Ruxsat yo'q: Bu imtihon boshqa ustozga tegishli")

    all_subs = (
        await db.execute(
            select(Submission).where(Submission.exam_id == exam_id).order_by(Submission.score.desc())
        )
    ).scalars().all()

    students_map = {
        s.id: s
        for s in (
            await db.execute(select(Student).where(Student.center_id == exam.center_id))
        ).scalars().all()
    }

    ranked_rows = [
        {
            "student_name": students_map[sub.student_id].full_name if sub.student_id in students_map else "O'quvchi",
            "correct_count": sub.correct_count,
            "wrong_count": sub.wrong_count,
            "percentage": sub.percentage,
            "score": sub.score,
        }
        for sub in all_subs
    ]

    pdf_bytes = PDFGenerator.generate_group_ranking_pdf(
        center_name=center.name if center else "ZehnPro Markazi",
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
    exam_id: int,
    center: Center = Depends(require_active_center),
    db: AsyncSession = Depends(get_db),
):
    """Barcha ulangan ota-onalarga va ustozga PDF hisobotlarni Telegram orqali yuboradi."""
    if not bot_module.bot_instance:
        return {
            "status": "warning",
            "message": "Telegram BOT_TOKEN hali .env fayliga kiritilmagan. Lekin PDF tugmalar orqali brauzerda 100% tayyor!",
        }

    exam = (await db.execute(select(Exam).where(Exam.id == exam_id, Exam.center_id == center.id))).scalar_one_or_none()
    if not exam:
        raise HTTPException(status_code=404, detail="Imtihon topilmadi")

    all_subs = (
        await db.execute(
            select(Submission).where(Submission.exam_id == exam_id).order_by(Submission.score.desc())
        )
    ).scalars().all()

    sent_count = 0
    for s in all_subs:
        student = (
            await db.execute(
                select(Student).where(Student.id == s.student_id, Student.center_id == center.id)
            )
        ).scalar_one_or_none()
        if student and student.parent_telegram_id:
            try:
                ok = await bot_module.send_latest_student_pdf(student.parent_telegram_id, student, db)
                if ok:
                    sent_count += 1
            except Exception:
                pass

    return {
        "status": "ok",
        "message": f"Telegram orqali {sent_count} ta ota-onaga shaxsiy PDF yuborildi!",
    }