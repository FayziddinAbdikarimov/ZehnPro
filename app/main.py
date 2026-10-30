import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import admin_routes, auth_routes, teacher_routes
from app.bot import router as bot_module
from app.core.config import settings
from app.core.database import AsyncSessionLocal, engine, get_db
from app.core.security import get_password_hash
from app.models import Base, Center, Exam, Student
from app.models.submission import Submission
from app.services.pdf_generator import PDFGenerator

templates = Jinja2Templates(directory="app/web/templates")


async def seed_initial_data():
    async with AsyncSessionLocal() as db:
        # SuperAdmin profilini yaratish (agar yo'q bo'lsa)
        await auth_routes.get_or_create_superadmin_record(db)

        res = await db.execute(select(Center).where(Center.login == "demo"))
        if res.scalar_one_or_none():
            return

        demo_center = Center(
            name="Oltinsoy Ziyo O'quv Markazi",
            phone="+998996676497",
            login="demo",
            password_hash=get_password_hash("demo123"),
            plan_type="pro",
            subscription_until=datetime.now(timezone.utc) + timedelta(days=365),
            is_active=True,
        )
        db.add(demo_center)
        await db.commit()
        await db.refresh(demo_center)

        demo_students = [
            Student(center_id=demo_center.id, unique_pin="10001", full_name="Aliyev Vali", group_name="DTM-Matematika"),
            Student(center_id=demo_center.id, unique_pin="10002", full_name="Karimova Malika", group_name="DTM-Matematika"),
            Student(center_id=demo_center.id, unique_pin="10003", full_name="Toshmatov Jasur", group_name="Milliy Sertifikat"),
        ]
        db.add_all(demo_students)

        sample_key = {
            "1": {"ans": "A", "topic": "Kasrlar va foizlar"},
            "2": {"ans": "B", "topic": "Kasrlar va foizlar"},
            "3": {"ans": "C", "topic": "Chiziqli tenglamalar"},
            "4": {"ans": "D", "topic": "Chiziqli tenglamalar"},
            "5": {"ans": "A", "topic": "Kvadrat ildizlar"},
            "6": {"ans": "B", "topic": "Kvadrat ildizlar"},
            "7": {"ans": "C", "topic": "Logarifmlar"},
            "8": {"ans": "D", "topic": "Logarifmlar"},
            "9": {"ans": "A", "topic": "Planimetriya (Geometriya)"},
            "10": {"ans": "B", "topic": "Planimetriya (Geometriya)"},
        }
        demo_exam = Exam(
            center_id=demo_center.id,
            title="Yakshanba Diagnostika Testi #1",
            subject="Matematika",
            total_questions=10,
            scoring_type="dtm",
            answer_key=sample_key,
        )
        db.add(demo_exam)
        await db.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await seed_initial_data()

    bot_task = None
    if (
        os.getenv("TESTING") != "1"
        and bot_module.is_valid_bot_token(settings.BOT_TOKEN)
    ):
        bot_module.bot_instance = Bot(
            token=settings.BOT_TOKEN,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        if bot_module.dp_instance is None:
            bot_module.dp_instance = Dispatcher()
        if bot_module.bot_router.parent_router is None:
            bot_module.dp_instance.include_router(bot_module.bot_router)

        await bot_module.bot_instance.delete_webhook(drop_pending_updates=True)
        bot_task = asyncio.create_task(
            bot_module.dp_instance.start_polling(bot_module.bot_instance)
        )

    yield

    if bot_task:
        bot_task.cancel()
    if bot_module.bot_instance:
        await bot_module.bot_instance.session.close()
    await engine.dispose()

app = FastAPI(
    title=settings.PROJECT_NAME,
    description=settings.PROJECT_SLOGAN,
    lifespan=lifespan,
)

os.makedirs("app/web/static", exist_ok=True)
app.mount("/static", StaticFiles(directory="app/web/static"), name="static")

app.include_router(auth_routes.router)
app.include_router(admin_routes.router)
app.include_router(teacher_routes.router)


@app.get("/")
async def public_landing_page(request: Request):
    """Asosiy ommaviy vitrina sahifasi (SuperAdminga avtomatik o'tib ketmaydi)."""
    return templates.TemplateResponse(request=request, name="landing.html")


@app.get("/api/public/pin/{pin_code}/pdf")
async def public_student_pdf_by_pin(
    pin_code: str,
    db: AsyncSession = Depends(get_db),
):
    """Ota-onalar veb-saytdan 5 xonali PIN terib farzandining oxirgi PDF natijasini olishi."""
    clean_pin = pin_code.strip()
    student = (
        await db.execute(select(Student).where(Student.unique_pin == clean_pin))
    ).scalar_one_or_none()
    if not student:
        raise HTTPException(status_code=404, detail="Bunday PIN-kodli o'quvchi topilmadi")

    sub = (
        await db.execute(
            select(Submission)
            .where(Submission.student_id == student.id)
            .order_by(Submission.id.desc())
        )
    ).scalars().first()
    if not sub:
        raise HTTPException(
            status_code=404,
            detail="O'quvchi topildi, lekin hali tekshirilgan test natijalari yo'q",
        )

    exam = (await db.execute(select(Exam).where(Exam.id == sub.exam_id))).scalar_one_or_none()
    center = (
        await db.execute(select(Center).where(Center.id == student.center_id))
    ).scalar_one_or_none()
    all_subs = (
        await db.execute(
            select(Submission)
            .where(Submission.exam_id == exam.id)
            .order_by(Submission.score.desc())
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


@app.get("/superadmin")
async def superadmin_page(request: Request):
    return templates.TemplateResponse(request=request, name="superadmin.html")


@app.get("/webapp")
async def teacher_webapp_page(request: Request):
    return templates.TemplateResponse(request=request, name="webapp.html")


@app.get("/health")
async def health_check():
    return {
        "project": settings.PROJECT_NAME,
        "slogan": settings.PROJECT_SLOGAN,
        "status": "awake",
        "service": "ZehnPro",
    }