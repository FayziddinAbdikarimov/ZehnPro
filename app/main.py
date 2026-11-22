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
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import admin_routes, auth_routes, center_routes, teacher_routes
from app.bot import router as bot_module
from app.core.config import settings
from app.core.database import AsyncSessionLocal, engine, get_db
from app.core.security import (
    build_content_disposition,
    hash_password_async,
    pin_limiter,
)
from app.models import Base, Center, Exam, Student, Submission
from app.services.pdf_generator import PDFGenerator

templates = Jinja2Templates(directory="app/web/templates")


async def upgrade_postgres_bigint_columns():
    """PostgreSQL bazasida Telegram ID ustunlarini 64-bit BIGINT ga xavfsiz o'tkazish."""
    if "postgresql" not in settings.DATABASE_URL:
        return
    stmts = [
        "ALTER TABLE IF EXISTS sub_teachers ALTER COLUMN teacher_telegram_id TYPE BIGINT;",
        "ALTER TABLE IF EXISTS centers ALTER COLUMN owner_telegram_id TYPE BIGINT;",
        "ALTER TABLE IF EXISTS students ALTER COLUMN parent_telegram_id TYPE BIGINT;",
        "ALTER TABLE IF EXISTS students ALTER COLUMN student_telegram_id TYPE BIGINT;",
    ]
    async with engine.begin() as conn:
        for sql in stmts:
            try:
                await conn.execute(text(sql))
            except Exception:
                pass


async def seed_initial_data():
    async with AsyncSessionLocal() as db:
        await auth_routes.get_or_create_superadmin_record(db)

        res = await db.execute(select(Center).where(Center.login == "demo"))
        if res.scalar_one_or_none():
            return

        demo_center = Center(
            name="Oltinsoy Ziyo O'quv Markazi",
            phone=settings.ADMIN_PHONE,
            login="demo",
            password_hash=await hash_password_async("demo123"),
            plan_type="enterprise",
            subscription_until=datetime.now(timezone.utc) + timedelta(days=365),
            is_active=True,
        )
        db.add(demo_center)
        await db.commit()
        await db.refresh(demo_center)

        demo_students = [
            Student(
                center_id=demo_center.id,
                unique_pin="10001",
                full_name="Aliyev Vali",
                group_name="DTM-Matematika",
            ),
            Student(
                center_id=demo_center.id,
                unique_pin="10002",
                full_name="Karimova Malika",
                group_name="DTM-Matematika",
            ),
            Student(
                center_id=demo_center.id,
                unique_pin="10003",
                full_name="Toshmatov Jasur",
                group_name="Milliy Sertifikat",
            ),
        ]
        db.add_all(demo_students)

        sample_key = {
            str(i): {
                "ans": "A" if i % 2 else "B",
                "topic": "Kasrlar va foizlar" if i <= 5 else "Tenglamalar",
            }
            for i in range(1, 11)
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
    settings.validate_security()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await upgrade_postgres_bigint_columns()
    await seed_initial_data()

    bot_task = None
    funnel_task = None
    if os.getenv("TESTING") != "1" and bot_module.is_valid_bot_token(
        settings.BOT_TOKEN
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
            bot_module.dp_instance.start_polling(
                bot_module.bot_instance,
                handle_signals=False,
            )
        )
        funnel_task = asyncio.create_task(bot_module.run_funnel_followup_loop())

    yield

    for task in (funnel_task, bot_task):
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    if bot_module.bot_instance:
        await bot_module.bot_instance.session.close()
    await engine.dispose()


app = FastAPI(
    title=settings.PROJECT_NAME,
    description=settings.PROJECT_SLOGAN,
    lifespan=lifespan,
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None if settings.is_production else "/redoc",
    openapi_url=None if settings.is_production else "/openapi.json",
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    """XSS, MIME-sniffing va Clickjacking hujumlaridan himoya qiluvchi sarlavhalar."""
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"

    path = request.url.path
    if path.startswith("/superadmin"):
        response.headers["X-Frame-Options"] = "DENY"
    elif path.startswith("/webapp") or path.startswith("/center"):
        # Telegram Mini App iframe ichida muammosiz ochilishi uchun
        response.headers["Content-Security-Policy"] = (
            "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"
        )
    else:
        response.headers["X-Frame-Options"] = "SAMEORIGIN"

    return response


os.makedirs("app/web/static", exist_ok=True)
app.mount("/static", StaticFiles(directory="app/web/static"), name="static")

app.include_router(auth_routes.router)
app.include_router(admin_routes.router)
app.include_router(teacher_routes.router)
app.include_router(center_routes.router)


@app.get("/")
async def public_landing_page(request: Request):
    return templates.TemplateResponse(request=request, name="landing.html")


@app.get("/api/public/pin/{pin_code}/pdf")
async def public_student_pdf_by_pin(
    pin_code: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Ota-onalar uchun 5 xonali PIN orqali PDF (Brute-force cheklovi bilan)."""
    client_ip = pin_limiter.get_client_ip(request)
    pin_limiter.hit(f"pub_pin:{client_ip}")

    clean_pin = pin_code.strip()
    if not clean_pin.isdigit() or len(clean_pin) != 5:
        raise HTTPException(
            status_code=400, detail="PIN-kod 5 xonali raqamdan iborat bo'lishi kerak"
        )

    student = (
        await db.execute(select(Student).where(Student.unique_pin == clean_pin))
    ).scalar_one_or_none()
    if not student:
        raise HTTPException(
            status_code=404, detail="Bunday PIN-kodli o'quvchi topilmadi"
        )

    sub = (
        (
            await db.execute(
                select(Submission)
                .where(Submission.student_id == student.id)
                .order_by(Submission.id.desc())
            )
        )
        .scalars()
        .first()
    )
    if not sub:
        raise HTTPException(
            status_code=404,
            detail="O'quvchi topildi, lekin hali tekshirilgan test natijalari yo'q",
        )

    exam = (
        await db.execute(select(Exam).where(Exam.id == sub.exam_id))
    ).scalar_one_or_none()
    if not exam:
        raise HTTPException(status_code=404, detail="Imtihon ma'lumoti topilmadi")

    center = (
        await db.execute(select(Center).where(Center.id == student.center_id))
    ).scalar_one_or_none()

    all_student_ids = (
        (
            await db.execute(
                select(Submission.student_id)
                .where(Submission.exam_id == exam.id)
                .order_by(Submission.score.desc())
            )
        )
        .scalars()
        .all()
    )
    rank = next(
        (i for i, sid in enumerate(all_student_ids, start=1) if sid == student.id), 1
    )

    pdf_bytes = await PDFGenerator.generate_student_xray_pdf_async(
        center_name=center.name if center else settings.PROJECT_NAME,
        exam_title=exam.title,
        subject=exam.subject,
        scoring_type=exam.scoring_type,
        student_name=student.full_name,
        student_pin=student.unique_pin,
        rank=rank,
        total_students=len(all_student_ids),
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


@app.get("/superadmin")
async def superadmin_page(request: Request):
    return templates.TemplateResponse(request=request, name="superadmin.html")


@app.get("/center")
async def center_executive_page(request: Request):
    return templates.TemplateResponse(request=request, name="center_portal.html")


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
