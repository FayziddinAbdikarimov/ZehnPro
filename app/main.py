import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select

from app.api import admin_routes, auth_routes, teacher_routes
from app.bot import router as bot_module
from app.core.config import settings
from app.core.database import AsyncSessionLocal, engine
from app.core.security import get_password_hash
from app.models import Base, Center, Exam, Student

templates = Jinja2Templates(directory="app/web/templates")


async def seed_initial_data():
    async with AsyncSessionLocal() as db:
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
    if bot_module.is_valid_bot_token(settings.BOT_TOKEN):
        bot_module.bot_instance = Bot(
            token=settings.BOT_TOKEN,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        bot_module.dp_instance = Dispatcher()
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
async def root_redirect():
    return RedirectResponse(url="/superadmin")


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