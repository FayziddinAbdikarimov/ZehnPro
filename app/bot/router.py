import asyncio
from typing import Optional
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    WebAppInfo,
)
from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.center import Center
from app.models.exam import Exam
from app.models.student import Student
from app.models.submission import Submission
from app.services.pdf_generator import PDFGenerator

bot_router = Router()
bot_instance: Optional[Bot] = None
dp_instance: Optional[Dispatcher] = None


def is_valid_bot_token(token: str) -> bool:
    return bool(token and ":" in token and not token.startswith("YOUR_"))


async def send_latest_student_pdf(chat_id: int, student: Student, db) -> bool:
    """O'quvchining oxirgi topshirgan imtihonini topib, ota-onaga PDF yuboradi."""
    if not bot_instance:
        return False

    sub_res = await db.execute(
        select(Submission)
        .where(Submission.student_id == student.id)
        .order_by(Submission.id.desc())
    )
    sub = sub_res.scalars().first()
    if not sub:
        return False

    exam = (await db.execute(select(Exam).where(Exam.id == sub.exam_id))).scalar_one_or_none()
    center = (await db.execute(select(Center).where(Center.id == student.center_id))).scalar_one_or_none()
    if not exam or not center:
        return False

    all_subs = (
        await db.execute(
            select(Submission)
            .where(Submission.exam_id == exam.id)
            .order_by(Submission.score.desc())
        )
    ).scalars().all()
    rank = next((i for i, s in enumerate(all_subs, start=1) if s.student_id == student.id), 1)

    pdf_bytes = PDFGenerator.generate_student_xray_pdf(
        center_name=center.name,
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

    file_name = f"ZehnPro_{student.full_name.replace(' ', '_')}.pdf"
    await bot_instance.send_document(
        chat_id=chat_id,
        document=BufferedInputFile(pdf_bytes, filename=file_name),
        caption=(
            f"📊 <b>{student.full_name} — Bilim Rentgeni Tahlilnomasi</b>\n\n"
            f"🏫 Markaz: <b>{center.name}</b>\n"
            f"📝 Imtihon: <b>{exam.title} ({exam.subject})</b>\n"
            f"🏆 Natija: <b>{sub.score} ball ({sub.percentage}%)</b> | Guruhda <b>{rank}-o'rin</b>\n\n"
            f"<i>Batafsil mavzular tashxisi PDF faylda ko'rsatilgan.</i>"
        ),
        parse_mode="HTML",
    )
    return True


@bot_router.message(CommandStart())
async def cmd_start(message: Message):
    args = message.text.split(maxsplit=1)
    payload = args[1].strip() if len(args) > 1 else ""

    async with AsyncSessionLocal() as db:
        # 1. Agar ota-ona maxsus deep-link (masalan: /start p_10001) orqali kirgan bo'lsa
        if payload.startswith("p_"):
            pin = payload.replace("p_", "").strip()
            st_res = await db.execute(select(Student).where(Student.unique_pin == pin))
            student = st_res.scalar_one_or_none()
            if student:
                student.parent_telegram_id = message.from_user.id
                await db.commit()
                await message.answer(
                    f"✅ <b>Tabriklaymiz!</b> Siz <b>{student.full_name}</b> (PIN: <code>{student.unique_pin}</code>) "
                    f"ota-onasi sifatida muvaffaqiyatli ulandingiz!\n\n"
                    f"Endi har bir imtihon yakunlanishi bilan farzandingizning <b>Bilim Rentgeni PDF</b> tahlilnomasi shu yerga avtomatik yuboriladi.",
                    parse_mode="HTML",
                )
                await send_latest_student_pdf(message.from_user.id, student, db)
                return

        # 2. Agar kirgan odam O'qituvchi / Markaz egasi bo'lsa
        center_res = await db.execute(
            select(Center).where(Center.owner_telegram_id == message.from_user.id)
        )
        center = center_res.scalar_one_or_none()
        if center:
            webapp_url = getattr(settings, "WEBAPP_URL", "https://zehnpro.onrender.com/webapp")
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="⚡ ZehnPro Speed-Pad Mini App",
                            web_app=WebAppInfo(url=webapp_url),
                        )
                    ]
                ]
            )
            await message.answer(
                f"👋 Assalomu alaykum, <b>{center.name}</b> ustozi!\n\n"
                f"Testlarni 6 soniyada tekshirish va Bilim Rentgenini chiqarish uchun quyidagi tugmani bosing:",
                reply_markup=kb,
                parse_mode="HTML",
            )
            return

        # 3. Oddiy foydalanuvchi / Ota-ona kirganda
        await message.answer(
            "👋 <b>ZehnPro Intellektual Diagnostika Botiga xush kelibsiz!</b>\n\n"
            "👨‍👩‍👧 <b>Ota-onalar va o'quvchilar diqqatiga:</b>\n"
            "Farzandingizning <b>5 xonali PIN-kodini</b> (masalan: <code>10001</code>) shu yerga yozib yuboring — "
            "tizim sizni avtomatik bog'laydi va so'nggi imtihon PDF tahlilnomasini taqdim etadi!",
            parse_mode="HTML",
        )


@bot_router.message(F.text.regexp(r"^\d{5}$"))
async def handle_pin_code(message: Message):
    """Ota-ona 5 xonali PIN kodni (masalan: 10001) yozsa, bog'lab PDF yuboradi."""
    pin = message.text.strip()
    async with AsyncSessionLocal() as db:
        st_res = await db.execute(select(Student).where(Student.unique_pin == pin))
        student = st_res.scalar_one_or_none()
        if not student:
            await message.answer("❌ Bunday 5 xonali PIN-kod topilmadi. Ustozingizdan aniqlashtiring.")
            return

        student.parent_telegram_id = message.from_user.id
        await db.commit()
        await message.answer(
            f"✅ <b>{student.full_name}</b> muvaffaqiyatli bog'landi! So'nggi natija tekshirilmoqda...",
            parse_mode="HTML",
        )
        sent = await send_latest_student_pdf(message.from_user.id, student, db)
        if not sent:
            await message.answer("ℹ️ Hozircha ushbu o'quvchi bo'yicha tekshirilgan imtihon topilmadi. Imtihon tugashi bilan PDF shu yerga keladi!")