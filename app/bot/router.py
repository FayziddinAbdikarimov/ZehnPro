import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from html import escape as h
from typing import List, Optional, Tuple
from urllib.parse import quote

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth_routes import get_or_create_superadmin_record
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.security import (
    create_tg_signature,
    generate_random_password,
    hash_password_async,
    login_limiter,
    pin_limiter,
    verify_password_async,
)
from app.models.center import Center
from app.models.crm import BotLead, BotSetting, SubTeacher
from app.models.exam import Exam
from app.models.student import Student
from app.models.submission import Submission
from app.services.pdf_generator import PDFGenerator

logger = logging.getLogger(__name__)

bot_router = Router()
router = bot_router
bot_instance: Optional[Bot] = None
dp_instance: Optional[Dispatcher] = None

_runtime_admin_ids: set[int] = set()

_SAMPLE_TOPIC_ANALYSIS = {
    "Logarifmlar va ko'rsatkichli tenglamalar": {
        "total": 6,
        "correct": 6,
        "percent": 100.0,
        "status": "strong",
    },
    "Kvadrat tenglamalar va tengsizliklar": {
        "total": 6,
        "correct": 5,
        "percent": 83.3,
        "status": "strong",
    },
    "Funksiyalar va hosila": {
        "total": 6,
        "correct": 4,
        "percent": 66.7,
        "status": "warning",
    },
    "Trigonometriya (Ayniyatlar)": {
        "total": 6,
        "correct": 2,
        "percent": 33.3,
        "status": "critical",
    },
    "Planimetriya va fazoviy geometriya": {
        "total": 6,
        "correct": 2,
        "percent": 33.3,
        "status": "critical",
    },
}

_FAQ_ANSWERS = {
    "scanner": (
        "📱 <b>Kamera yoki qimmat OMR skaner kerakmi?</b>\n\n"
        "<b>Yo'q!</b> ZehnPro aynan kameralarning sekinligi va yorug'lik xatolaridan qutulish uchun yaratilgan.\n"
        "Ichki <b>Speed-Pad 6s</b> klaviaturasida A/B/C/D harflarini bosib borganingizda, 30 ta savol <b>6 soniyada</b> "
        "ovozli va rangli tekshiriladi. Telefon ham, noutbuk ham kifoya."
    ),
    "rash": (
        "📐 <b>Rash modeli haqiqiy Milliy Sertifikatnikidek ishlaydimi?</b>\n\n"
        "<b>Ha!</b> Tizim guruhdagi barcha o'quvchilarning javoblarini tahlil qilib, har bir savolning qiyinlik "
        "og'irligini (Logit koeffitsiyentini) hisoblaydi. Hamma topgan savol kamroq, kamchilik topgan qiyin savol "
        "ko'proq ball beradi va avtomatik <b>A+, A, B+, B, C+, C</b> darajalarini chiqaradi."
    ),
    "security": (
        "🔒 <b>Fan ustozlari markaz bazasini yoki kassani ko'rib qo'ymaydimi?</b>\n\n"
        "<b>Mutlaqo yo'q (100% izolyatsiya).</b> Har bir fan ustozi botga kirganda faqat o'z guruhi, o'z testlari "
        "va o'z maosh ulushini ko'radi. Boshqa ustozlarning o'quvchilari, telefon raqamlari va markaz sof foydasi "
        "faqat Direktor uchun ochiq."
    ),
    "payment": (
        "💳 <b>Sinov tugasa ma'lumotlarim o'chib ketadimi? To'lov qanday?</b>\n\n"
        "Ma'lumotlaringiz <b>hech qachon o'chib ketmaydi</b> — obunani uzaytirishingiz bilan hammasi joyidan davom etadi.\n"
        "• <b>Repetitor PRO:</b> 150 000 so'm / oy (200 o'quvchigacha)\n"
        "• <b>Markaz MAX:</b> 350 000 so'm / oy (Cheksiz + Ustozlar + Moliya ERP)\n"
        "To'lov Click / Payme / karta orqali 1 daqiqada faollashtiriladi."
    ),
}


def is_valid_bot_token(token: Optional[str]) -> bool:
    if not token:
        return False
    clean = token.strip()
    return len(clean) > 20 and ":" in clean and not clean.startswith("123456")


def _get_domain_root() -> str:
    raw_base = (
        getattr(settings, "WEBAPP_URL", None)
        or os.getenv("WEBAPP_URL")
        or f"{settings.PUBLIC_BASE_URL}/webapp"
    ).strip()
    return raw_base.split("/webapp")[0].rstrip("/")


def get_webapp_url(
    user_id: Optional[int] = None,
    full_name: Optional[str] = None,
    path: str = "/webapp",
) -> str:
    """Kriptografik imzolangan (HMAC-SHA256) Mini App / Markaz Portali manzilini qaytaradi."""
    target_url = f"{_get_domain_root()}{path}"
    if user_id:
        sep = "&" if "?" in target_url else "?"
        sig = create_tg_signature(user_id)
        safe_name = quote((full_name or "Ustoz").strip())
        return f"{target_url}{sep}tg_id={user_id}&tg_sig={sig}&tg_name={safe_name}"
    return target_url


async def get_admin_chat_ids(db: AsyncSession) -> List[int]:
    ids = set(_runtime_admin_ids)

    env_admin = getattr(settings, "ADMIN_TELEGRAM_ID", None) or os.getenv(
        "ADMIN_TELEGRAM_ID"
    )
    if env_admin and str(env_admin).strip().isdigit():
        ids.add(int(str(env_admin).strip()))

    admin_rec = (
        await db.execute(select(Center).where(Center.plan_type == "superadmin"))
    ).scalar_one_or_none()
    if admin_rec and admin_rec.owner_telegram_id:
        ids.add(int(admin_rec.owner_telegram_id))

    return list(ids)


async def _upsert_lead(
    db: AsyncSession,
    user_id: int,
    full_name: str,
    username: Optional[str] = None,
    segment: Optional[str] = None,
    saw_sample_pdf: Optional[bool] = None,
    saw_demo: Optional[bool] = None,
) -> BotLead:
    lead = (
        await db.execute(select(BotLead).where(BotLead.telegram_id == user_id))
    ).scalar_one_or_none()

    if not lead:
        lead = BotLead(
            telegram_id=user_id,
            full_name=(full_name or "Foydalanuvchi")[:150],
            username=(username or None),
            segment=segment or "guest",
            saw_sample_pdf=bool(saw_sample_pdf),
            saw_demo=bool(saw_demo),
        )
        db.add(lead)
    else:
        if full_name:
            lead.full_name = full_name[:150]
        if username is not None:
            lead.username = username[:80] if username else None
        if segment:
            lead.segment = segment
        if saw_sample_pdf:
            lead.saw_sample_pdf = True
        if saw_demo:
            lead.saw_demo = True

    await db.commit()
    await db.refresh(lead)
    return lead


def get_admin_manage_keyboard(center_id: int, tg_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ +30 kun PRO",
                    callback_data=f"adm_sub:{center_id}:pro:30",
                ),
                InlineKeyboardButton(
                    text="🏢 +30 kun MAX",
                    callback_data=f"adm_sub:{center_id}:enterprise:30",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔒 Blok / Yoqish",
                    callback_data=f"adm_toggle:{center_id}",
                ),
                InlineKeyboardButton(
                    text="💬 Yozish",
                    url=f"tg://user?id={tg_id}",
                ),
            ],
        ]
    )


async def notify_superadmins(
    text: str, db: AsyncSession, reply_markup: Optional[InlineKeyboardMarkup] = None
) -> None:
    if not bot_instance:
        return
    admin_ids = await get_admin_chat_ids(db)
    for adm_id in admin_ids:
        try:
            await bot_instance.send_message(
                chat_id=adm_id,
                text=text,
                reply_markup=reply_markup,
            )
        except Exception as e:
            logger.warning(f"Adminga ({adm_id}) xabar yuborishda xatolik: {e}")


async def _detect_user_role(
    db: AsyncSession, user_id: int
) -> Tuple[str, Optional[Center], Optional[SubTeacher], List[Student]]:
    """Foydalanuvchi rolini aniqlaydi: 'director' | 'sub_teacher' | 'parent' | 'guest'."""
    center = (
        await db.execute(
            select(Center).where(
                Center.owner_telegram_id == user_id,
                Center.plan_type != "superadmin",
            )
        )
    ).scalar_one_or_none()

    sub_teacher = (
        (
            await db.execute(
                select(SubTeacher)
                .where(SubTeacher.teacher_telegram_id == user_id)
                .order_by(SubTeacher.id.desc())
            )
        )
        .scalars()
        .first()
    )

    children = (
        (await db.execute(select(Student).where(Student.parent_telegram_id == user_id)))
        .scalars()
        .all()
    )

    if center:
        return "director", center, sub_teacher, list(children)
    if sub_teacher:
        return "sub_teacher", None, sub_teacher, list(children)
    if children:
        return "parent", None, None, list(children)
    return "guest", None, None, []


def get_main_reply_keyboard(
    user_id: Optional[int] = None,
    full_name: Optional[str] = None,
    role: str = "guest",
    ask_phone: bool = False,
) -> ReplyKeyboardMarkup:
    """Rolga moslashadigan toza, ixcham pastki klaviatura."""
    rows: List[List[KeyboardButton]] = []

    if role == "parent":
        rows.append([KeyboardButton(text="📊 Farzandim natijasi")])
        rows.append([KeyboardButton(text="💎 Ustoz kabineti ochish")])
    elif role == "sub_teacher":
        rows.append(
            [
                KeyboardButton(
                    text="⚡ Ustoz Skaneri",
                    web_app=WebAppInfo(
                        url=get_webapp_url(user_id, full_name, "/webapp")
                    ),
                )
            ]
        )
        rows.append([KeyboardButton(text="📊 Farzandim natijasi")])
    else:
        rows.append(
            [
                KeyboardButton(
                    text="⚡ Ustoz Skaneri",
                    web_app=WebAppInfo(
                        url=get_webapp_url(user_id, full_name, "/webapp")
                    ),
                ),
                KeyboardButton(
                    text="🏢 Markaz Portali",
                    web_app=WebAppInfo(
                        url=get_webapp_url(user_id, full_name, "/center")
                    ),
                ),
            ]
        )
        rows.append(
            [
                KeyboardButton(text="💎 Obuna va Tariflar"),
                KeyboardButton(text="📊 Farzandim natijasi"),
            ]
        )

    if ask_phone:
        rows.append(
            [
                KeyboardButton(
                    text="📱 Telefon raqamni tasdiqlash",
                    request_contact=True,
                )
            ]
        )

    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        input_field_placeholder="Bo'limni tanlang yoki 5 xonali PIN kiriting...",
    )


def get_guest_funnel_keyboard() -> InlineKeyboardMarkup:
    """Yangi kirgan foydalanuvchini segmentatsiya qiluvchi boshlang'ich voronka menyusi."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="👨‍🏫 Repetitor / Ustozman",
                    callback_data="fnl:role:repetitor",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🏢 O'quv markaz rahbariman",
                    callback_data="fnl:role:center",
                )
            ],
            [
                InlineKeyboardButton(
                    text="👨‍👩‍👧 Ota-onaman (Natija ko'rish)",
                    callback_data="fnl:role:parent",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📄 Namuna «Bilim Rentgeni» PDF ko'rish",
                    callback_data="fnl:sample_pdf",
                )
            ],
        ]
    )


def get_pitch_action_keyboard(segment: str = "repetitor") -> InlineKeyboardMarkup:
    """Segment tanlangandan keyingi yuqori konversiyali harakat tugmalari."""
    demo_url = f"{_get_domain_root()}/webapp?demo=1"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"🎁 {settings.TRIAL_DAYS} kunlik BEPUL sinovni yoqish",
                    callback_data="activate_free_trial",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📄 Namuna PDF ko'rish",
                    callback_data="fnl:sample_pdf",
                ),
                InlineKeyboardButton(
                    text="🎬 20s Demo ko'rish",
                    callback_data="fnl:demo_video",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📱 Jonli Demo (Ro'yxatsiz)",
                    web_app=WebAppInfo(url=demo_url),
                ),
                InlineKeyboardButton(
                    text="❓ Savollar (FAQ)",
                    callback_data="fnl:faq",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Ortga",
                    callback_data="fnl:back",
                )
            ],
        ]
    )


def get_faq_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📱 Kamera / skaner kerakmi?",
                    callback_data="fnl:faq:scanner",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📐 Rash modeli haqiqiymi?",
                    callback_data="fnl:faq:rash",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔒 Ustozlar bazani o'g'irlamaydimi?",
                    callback_data="fnl:faq:security",
                )
            ],
            [
                InlineKeyboardButton(
                    text="💳 Narxlar va to'lov qanday?",
                    callback_data="fnl:faq:payment",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🎁 {settings.TRIAL_DAYS} kunlik Bepul Sinovni Yoqish",
                    callback_data="activate_free_trial",
                )
            ],
        ]
    )


async def send_latest_student_pdf(
    chat_id: int,
    student: Student,
    db: AsyncSession,
    exam_id: Optional[int] = None,
) -> bool:
    """O'quvchining belgilangan yoki eng so'nggi imtihon 'Bilim Rentgeni' PDF ini yuboradi."""
    if not bot_instance:
        return False

    q = select(Submission).where(Submission.student_id == student.id)
    if exam_id is not None:
        q = q.where(Submission.exam_id == exam_id)
    sub = (await db.execute(q.order_by(Submission.id.desc()))).scalars().first()
    if not sub:
        return False

    exam = (
        await db.execute(select(Exam).where(Exam.id == sub.exam_id))
    ).scalar_one_or_none()
    if not exam:
        return False

    center = (
        await db.execute(select(Center).where(Center.id == exam.center_id))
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

    center_name = center.name if center else settings.PROJECT_NAME
    pdf_bytes = await PDFGenerator.generate_student_xray_pdf_async(
        center_name=center_name,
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

    safe_fn = (
        "".join(
            ch if ch.isalnum() or ch in ("_", "-") else "_"
            for ch in student.full_name.replace(" ", "_")
        ).strip("_")
        or f"student_{student.unique_pin}"
    )
    filename = f"Rentgen_{safe_fn}.pdf"

    caption = (
        f"📊 <b>BILIM RENTGENI — RASMIY NATIJA</b>\n\n"
        f"👨‍🎓 O'quvchi: <b>{h(student.full_name)}</b>\n"
        f"🏫 Markaz: <b>{h(center_name)}</b>\n"
        f"📝 Imtihon: <b>{h(exam.title)} ({h(exam.subject)})</b>\n"
        f"✅ To'g'ri javoblar: <b>{sub.correct_count} / {exam.total_questions}</b> ({sub.percentage}%)\n"
        f"🏆 Guruhdagi o'rni: <b>{rank}-o'rin</b> ({len(all_student_ids)} o'quvchi ichida)\n"
        f"🎯 To'plangan ball: <b>{sub.score} ball</b>\n\n"
        f"📎 <i>PDF faylda mavzular bo'yicha to'liq tashxis keltirilgan.</i>"
    )

    await bot_instance.send_document(
        chat_id=chat_id,
        document=BufferedInputFile(pdf_bytes, filename=filename),
        caption=caption,
    )
    return True


async def _link_parent_by_pin(message: Message, pin_code: str) -> None:
    tg_id = message.from_user.id
    full_name = message.from_user.full_name

    try:
        pin_limiter.hit(f"tg_pin:{tg_id}")
    except HTTPException:
        await message.answer(
            "⏳ <b>Juda ko'p PIN-kod kiritdingiz.</b> 1 daqiqadan so'ng qayta urinib ko'ring."
        )
        return

    async with AsyncSessionLocal() as db:
        student = (
            await db.execute(select(Student).where(Student.unique_pin == pin_code))
        ).scalar_one_or_none()
        role, _, _, _ = await _detect_user_role(db, tg_id)

        if not student:
            await message.answer(
                "❌ <b>Bunday PIN-kodli o'quvchi topilmadi.</b>\n"
                "Ustozingiz bergan 5 xonali kodni tekshirib qayta yuboring (masalan: <code>10001</code>).",
                reply_markup=get_main_reply_keyboard(tg_id, full_name, role=role),
            )
            return

        student.parent_telegram_id = tg_id
        await db.commit()
        await _upsert_lead(
            db, tg_id, full_name, message.from_user.username, segment="parent"
        )

        center = (
            await db.execute(select(Center).where(Center.id == student.center_id))
        ).scalar_one_or_none()

        new_role = role if role in ("director", "sub_teacher") else "parent"
        center_name = center.name if center else settings.PROJECT_NAME

        await message.answer(
            f"🎉 <b>Muvaffaqiyatli ulandingiz!</b>\n\n"
            f"👨‍🎓 Farzandingiz: <b>{h(student.full_name)}</b>\n"
            f"👥 Guruh: <b>{h(student.group_name)}</b>\n"
            f"🏫 Markaz: <b>{h(center_name)}</b>\n\n"
            f"🔔 Endi har bir test tahlili (PDF), davomat va to'lov kvitansiyasi shu yerga avtomatik keladi.",
            reply_markup=get_main_reply_keyboard(tg_id, full_name, role=new_role),
        )

        sent = await send_latest_student_pdf(tg_id, student, db)
        if not sent:
            await message.answer(
                "ℹ️ <i>Hozircha tekshirilgan test natijalari yo'q. Ustoz testni kiritishi bilan PDF hisobot keladi.</i>"
            )


# ==================== SUPERADMIN BOT BUYRUQLARI ====================


@bot_router.message(Command("admin"))
async def cmd_bind_superadmin(message: Message):
    tg_id = message.from_user.id
    parts = (message.text or "").split(maxsplit=1)

    try:
        await message.delete()
    except Exception:
        pass

    if len(parts) < 2:
        await message.answer(
            "🔐 SuperAdmin bog'lash: <code>/admin maxfiy_parol</code> ko'rinishida yuboring."
        )
        return

    rate_key = f"tg_admin:{tg_id}"
    try:
        login_limiter.check(rate_key)
    except HTTPException:
        await message.answer(
            "⏳ Juda ko'p xato urinish! 1 daqiqadan so'ng urinib ko'ring."
        )
        return

    input_pwd = parts[1].strip()
    async with AsyncSessionLocal() as db:
        admin_rec = await get_or_create_superadmin_record(db)
        if not await verify_password_async(input_pwd, admin_rec.password_hash):
            login_limiter.record_failure(rate_key)
            await message.answer("❌ <b>SuperAdmin paroli noto'g'ri!</b>")
            return

        login_limiter.clear(rate_key)
        admin_rec.owner_telegram_id = tg_id
        _runtime_admin_ids.add(tg_id)
        await db.commit()

    await message.answer(
        f"✅ <b>SuperAdmin xabarnomalari yoqildi!</b>\n\n"
        f"👤 Login: <code>{h(admin_rec.login)}</code>\n"
        f"🆔 Telegram ID: <code>{tg_id}</code>\n\n"
        f"📌 <b>Admin buyruqlari:</b>\n"
        f"• <code>/funnel</code> — sotuv voronkasi konversiyasi\n"
        f"• Videoga reply qilib <code>/set_demo</code> — bot demo videosini o'rnatish"
    )


@bot_router.message(Command("set_demo"))
async def cmd_set_demo_video(message: Message):
    """SuperAdmin botga video yuborib, unga reply qilib /set_demo yozsa bazaga saqlanadi."""
    async with AsyncSessionLocal() as db:
        admin_ids = await get_admin_chat_ids(db)
        if message.from_user.id not in admin_ids:
            await message.answer("⛔ Bu buyruq faqat SuperAdmin uchun.")
            return

        reply = message.reply_to_message
        file_id = None
        if reply and reply.video:
            file_id = reply.video.file_id
        elif reply and reply.animation:
            file_id = reply.animation.file_id

        if not file_id:
            await message.answer(
                "🎬 <b>Demo video o'rnatish tartibi:</b>\n"
                "1. Botga 15–30 soniyalik Speed-Pad ekran videosini yuboring.\n"
                "2. O'sha videoga <b>Reply (Javob)</b> qilib <code>/set_demo</code> deb yozing."
            )
            return

        setting = (
            await db.execute(
                select(BotSetting).where(BotSetting.key == "demo_video_file_id")
            )
        ).scalar_one_or_none()
        if setting:
            setting.value = file_id
        else:
            db.add(BotSetting(key="demo_video_file_id", value=file_id))
        await db.commit()

    await message.answer(
        "✅ <b>Demo video saqlandi!</b> Endi botda «🎬 20s Demo ko'rish» tugmasini bosgan barcha mijozlarga shu video boradi."
    )


@bot_router.message(Command("funnel"))
async def cmd_funnel_stats(message: Message):
    """SuperAdmin uchun jonli sotuv voronkasi statistikasi."""
    async with AsyncSessionLocal() as db:
        admin_ids = await get_admin_chat_ids(db)
        if message.from_user.id not in admin_ids:
            await message.answer("⛔ Bu buyruq faqat SuperAdmin uchun.")
            return

        total_leads = (await db.execute(select(func.count(BotLead.id)))).scalar() or 0
        rep_leads = (
            await db.execute(
                select(func.count(BotLead.id)).where(BotLead.segment == "repetitor")
            )
        ).scalar() or 0
        center_leads = (
            await db.execute(
                select(func.count(BotLead.id)).where(BotLead.segment == "center")
            )
        ).scalar() or 0
        pdf_viewers = (
            await db.execute(
                select(func.count(BotLead.id)).where(
                    BotLead.saw_sample_pdf == True
                )  # noqa: E712
            )
        ).scalar() or 0
        demo_viewers = (
            await db.execute(
                select(func.count(BotLead.id)).where(
                    BotLead.saw_demo == True
                )  # noqa: E712
            )
        ).scalar() or 0
        trial_centers = (
            await db.execute(
                select(func.count(Center.id)).where(Center.plan_type == "trial")
            )
        ).scalar() or 0
        paid_centers = (
            await db.execute(
                select(func.count(Center.id)).where(
                    Center.plan_type.in_(["pro", "enterprise"]),
                    Center.login != "demo",
                )
            )
        ).scalar() or 0

    conv_trial = (
        round(((trial_centers + paid_centers) / total_leads) * 100, 1)
        if total_leads
        else 0
    )
    await message.answer(
        f"📈 <b>ZEHNPRO SOTUV VORONKASI HISOBOTI</b>\n\n"
        f"👥 Jami start bosganlar: <b>{total_leads}</b>\n"
        f"   • Repetitorlar: <b>{rep_leads}</b>\n"
        f"   • Markaz rahbarlari: <b>{center_leads}</b>\n\n"
        f"📄 Namuna PDF ko'rganlar: <b>{pdf_viewers}</b>\n"
        f"🎬 Demo ko'rganlar: <b>{demo_viewers}</b>\n"
        f"🎁 Trial ochganlar: <b>{trial_centers}</b>\n"
        f"💰 Pullik mijozlar (PRO/MAX): <b>{paid_centers}</b>\n\n"
        f"🎯 Lid → Kabinet konversiyasi: <b>{conv_trial}%</b>"
    )


# ==================== /START VA VORONKA OQIMI ====================


@bot_router.message(CommandStart())
async def cmd_start(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1:
        raw_arg = parts[1].strip()
        if raw_arg.startswith("pin_"):
            pin = raw_arg[4:].strip()
        elif raw_arg.startswith("p_"):
            pin = raw_arg[2:].strip()
        else:
            pin = ""
        if pin.isdigit() and len(pin) == 5:
            await _link_parent_by_pin(message, pin)
            return

    tg_id = message.from_user.id
    full_name = message.from_user.full_name

    async with AsyncSessionLocal() as db:
        role, center, sub_teacher, linked_children = await _detect_user_role(db, tg_id)
        if role == "guest":
            await _upsert_lead(db, tg_id, full_name, message.from_user.username)

    # 1. YANGI MEHMON UCHUN SOTUV VORONKASI
    if role == "guest":
        welcome_text = (
            f"Assalomu alaykum, <b>{h(full_name)}</b>! 👋\n\n"
            f"<b>ZehnPro 3.0</b> — testlarni skanersiz <b>6 soniyada</b> tekshiradigan, "
            f"<b>Rash modeli</b> va <b>«Bilim Rentgeni» PDF</b> chiqaradigan ta'lim ERP tizimi.\n\n"
            f"👇 <b>Sizga eng mos imkoniyatni ko'rsatishim uchun kim sifatida kirganingizni tanlang:</b>"
        )
        await message.answer(
            welcome_text,
            reply_markup=get_main_reply_keyboard(tg_id, full_name, role="guest"),
        )
        await message.answer(
            "🎯 <i>Quyidagilardan birini bosing:</i>",
            reply_markup=get_guest_funnel_keyboard(),
        )
        return

    # 2. MAVJUD FOYDALANUVCHILAR (Direktor / Fan ustozi / Ota-ona)
    if role == "director" and center:
        status_txt = (
            "Faol ✅" if center.has_valid_subscription else "Muddati tugagan ⏳"
        )
        plan_txt = (center.plan_type or "pro").upper()
        role_line = f"🏫 <b>Kabinet:</b> {h(center.name)} ({plan_txt} • {status_txt})"
        inline_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🎬 Demo ko'rish", callback_data="fnl:demo_video"
                    ),
                    InlineKeyboardButton(
                        text="❓ Savollar (FAQ)", callback_data="fnl:faq"
                    ),
                ]
            ]
        )
    elif role == "sub_teacher" and sub_teacher:
        role_line = (
            f"👨‍💼 <b>Fan o'qituvchisi:</b> {h(sub_teacher.full_name)} "
            f"(Fan: <b>{h(sub_teacher.subject)}</b>)"
        )
        inline_kb = None
    else:
        names = ", ".join(h(s.full_name) for s in linked_children)
        role_line = f"👨‍👩‍👧 <b>Ota-ona kabineti:</b> {names}"
        inline_kb = None

    await message.answer(
        f"Assalomu alaykum, <b>{h(full_name)}</b>! 👋\n\n"
        f"{role_line}\n\n"
        f"👇 <i>Pastdagi menyudan ishni davom ettiring:</i>",
        reply_markup=get_main_reply_keyboard(tg_id, full_name, role=role),
    )
    if inline_kb:
        await message.answer("⚡ <i>Tezkor yordam:</i>", reply_markup=inline_kb)


@bot_router.callback_query(F.data == "fnl:back")
async def cb_funnel_back(call: CallbackQuery):
    await call.answer()
    if call.message:
        await call.message.edit_text(
            "🎯 <b>Sizga eng mos imkoniyatni ko'rsatishim uchun tanlang:</b>",
            reply_markup=get_guest_funnel_keyboard(),
        )


@bot_router.callback_query(F.data.startswith("fnl:role:"))
async def cb_funnel_role(call: CallbackQuery):
    await call.answer()
    segment = call.data.split(":")[2]
    user = call.from_user

    async with AsyncSessionLocal() as db:
        await _upsert_lead(db, user.id, user.full_name, user.username, segment=segment)

    if segment == "repetitor":
        text = (
            "👨‍🏫 <b>REPETITOR VA USTOZLAR UCHUN ZEHNPRO</b>\n\n"
            "Kecha-kunduz qo'lda test tekshirib, ota-onalarga bittalab hisobot yozishdan charchadingizmi?\n\n"
            "⏱ <b>30 ta test = 6 soniya:</b> Skanersiz Speed-Pad klaviaturada ovozli tekshirish.\n"
            "📐 <b>Avto Rash & DTM:</b> A+, A, B+ darajalar va guruh reytingi 1 soniyada tayyor.\n"
            "📄 <b>QR-kodli «Bilim Rentgeni» PDF:</b> O'quvchining kuchli va kuchsiz mavzulari 1 klikda ota-onaga boradi.\n"
            "💳 <b>Qarz va davomat nazorati:</b> To'lov kvitansiyasi va dars qoldirganlarga avto-xabar.\n\n"
            f"🎁 <b>{settings.TRIAL_DAYS} kun mutlaqo BEPUL sinab ko'ring</b> (keyin bor-yo'g'i {settings.PRICE_PRO:,} so'm/oy)."
        )
        kb = get_pitch_action_keyboard("repetitor")
    elif segment == "center":
        text = (
            "🏢 <b>O'QUV MARKAZ RAHBARLARI UCHUN EXECUTIVE ERP</b>\n\n"
            "Markazingizdagi kassa, ustozlar maoshi va ta'lim sifatini bitta ekrandan boshqaring:\n\n"
            "💰 <b>Haqiqiy Kassa va Sof Foyda:</b> Oylik tushum, qarzdorlar ro'yxati va ustozlar oylik ulushi (Payroll) avto-hisoblanadi.\n"
            "🔒 <b>100% Ustozlar Izolyatsiyasi:</b> Har bir fan ustozi faqat o'z guruhi va ulushini ko'radi — bazangiz himoyalangan.\n"
            "🚨 <b>Qizil Hudud tahlili:</b> Oqsayotgan (55% dan past) va dars qoldirayotgan o'quvchilar darhol ko'rinadi.\n"
            "🏆 <b>Brendli PDF Reytinglar:</b> Telegram kanalingiz va ota-onalar uchun nufuzli hisobotlar.\n\n"
            f"🎁 <b>{settings.TRIAL_DAYS} kun BEPUL sinab ko'ring</b> (MAX tarif: {settings.PRICE_ENTERPRISE:,} so'm/oy — cheksiz)."
        )
        kb = get_pitch_action_keyboard("center")
    else:
        text = (
            "👨‍👩‍👧 <b>OTA-ONALAR UCHUN FARZAND NAZORATI</b>\n\n"
            "1️⃣ Farzandingiz o'qiydigan ustozdan <b>5 xonali shaxsiy PIN-kodni</b> so'rang.\n"
            "2️⃣ O'sha 5 xonali raqamni (masalan: <code>10001</code>) shu chatga yuboring.\n\n"
            "🔔 Shundan so'ng har bir test tahlili (PDF), davomat va to'lov kvitansiyasi sizga avtomatik keladi!"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="📄 Namuna natija PDF ko'rish",
                        callback_data="fnl:sample_pdf",
                    )
                ],
                [InlineKeyboardButton(text="⬅️ Ortga", callback_data="fnl:back")],
            ]
        )

    if call.message:
        await call.message.edit_text(text, reply_markup=kb)


@bot_router.callback_query(F.data == "fnl:sample_pdf")
async def cb_send_sample_pdf(call: CallbackQuery):
    await call.answer("📄 Namuna PDF tayyorlanmoqda...")
    user = call.from_user

    async with AsyncSessionLocal() as db:
        await _upsert_lead(
            db, user.id, user.full_name, user.username, saw_sample_pdf=True
        )

    pdf_bytes = await PDFGenerator.generate_student_xray_pdf_async(
        center_name="ZehnPro Akademiyasi (Namuna)",
        exam_title="Milliy Sertifikat Rash #1",
        subject="Matematika",
        scoring_type="rash",
        student_name="Aliyev Sardorbek",
        student_pin="10001",
        rank=2,
        total_students=28,
        score=71.4,
        correct_count=19,
        total_questions=30,
        percentage=63.3,
        topic_analysis=_SAMPLE_TOPIC_ANALYSIS,
        bot_username=settings.BOT_USERNAME,
    )

    caption = (
        "📄 <b>MANA SHUNDAY «BILIM RENTGENI» PDF OTA-ONAGA 1 KLIKDA BORADI!</b>\n\n"
        "E'tibor bering:\n"
        "✅ O'quvchining guruhdagi o'rni va <b>Rash bali</b>\n"
        "🚦 Qaysi mavzuda <b>A'lo</b>, qaysisida <b>SOS (Bo'shliq)</b> borligi\n"
        "📲 Pastda markazingiz nomi va QR-kod\n\n"
        "<i>Ota-onalar bunday hisobotni ko'rgach, markazingizga bo'lgan ishonchi 2 baravar oshadi!</i>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"🎁 O'z o'quvchilarimda {settings.TRIAL_DAYS} kun BEPUL sinash",
                    callback_data="activate_free_trial",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🎬 20s Demo ko'rish",
                    callback_data="fnl:demo_video",
                ),
                InlineKeyboardButton(
                    text="💳 Tariflar",
                    callback_data="menu_sub",
                ),
            ],
        ]
    )

    if bot_instance:
        await bot_instance.send_document(
            chat_id=user.id,
            document=BufferedInputFile(
                pdf_bytes, filename="ZehnPro_Namuna_Bilim_Rentgeni.pdf"
            ),
            caption=caption,
            reply_markup=kb,
        )


@bot_router.callback_query(F.data == "fnl:demo_video")
async def cb_send_demo_video(call: CallbackQuery):
    await call.answer()
    user = call.from_user

    async with AsyncSessionLocal() as db:
        await _upsert_lead(db, user.id, user.full_name, user.username, saw_demo=True)
        demo_setting = (
            await db.execute(
                select(BotSetting).where(BotSetting.key == "demo_video_file_id")
            )
        ).scalar_one_or_none()

    demo_url = f"{_get_domain_root()}/webapp?demo=1"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"🎁 {settings.TRIAL_DAYS} kunlik BEPUL sinovni yoqish",
                    callback_data="activate_free_trial",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📱 Jonli Demo ilovani ochish",
                    web_app=WebAppInfo(url=demo_url),
                ),
                InlineKeyboardButton(
                    text="📄 Namuna PDF",
                    callback_data="fnl:sample_pdf",
                ),
            ],
        ]
    )

    if demo_setting and demo_setting.value and bot_instance:
        try:
            await bot_instance.send_video(
                chat_id=user.id,
                video=demo_setting.value,
                caption=(
                    "🎬 <b>ZehnPro 3.0 — 20 soniyada qanday ishlaydi?</b>\n\n"
                    "1️⃣ Speed-Pad orqali 6 soniyada test tekshirasiz\n"
                    "2️⃣ Rash modeli reyting va PDF Rentgen tayyorlaydi\n"
                    "3️⃣ 1 klikda barcha ota-onalarga yuboriladi\n\n"
                    "👇 <i>Hoziroq bepul kabinet ochib o'zingiz sinab ko'ring:</i>"
                ),
                reply_markup=kb,
            )
            return
        except Exception:
            pass

    if call.message:
        await call.message.answer(
            "🎬 <b>ZEHNPRO 3.0 — 3 TA ODDIY QADAM:</b>\n\n"
            "1️⃣ <b>Imtihon kalitini kiritasiz</b> (DTM yoki Milliy Sertifikat Rash modeli).\n"
            "2️⃣ <b>Speed-Pad 6s da harflarni bosasiz</b> — har bir to'g'ri/xato javob ovozli va rangli chiqadi.\n"
            "3️⃣ <b>«Ota-onaga yuborish» ni bosasiz</b> — barchaga QR-kodli PDF tahlil bir zumda yetib boradi.\n\n"
            "👇 <i>Pastdagi <b>«📱 Jonli Demo ilovani ochish»</b> tugmasini bosib, hoziroq o'z qo'lingiz bilan bosib ko'ring:</i>",
            reply_markup=kb,
        )


@bot_router.callback_query(F.data == "fnl:faq")
async def cb_faq_menu(call: CallbackQuery):
    await call.answer()
    if call.message:
        await call.message.answer(
            "❓ <b>ENG KO'P BERILADIGAN SAVOLLAR</b>\n\nQiziqtirgan savolingizni tanlang:",
            reply_markup=get_faq_keyboard(),
        )


@bot_router.callback_query(F.data.startswith("fnl:faq:"))
async def cb_faq_answer(call: CallbackQuery):
    await call.answer()
    topic = call.data.split(":")[2]
    ans = _FAQ_ANSWERS.get(topic)
    if ans and call.message:
        await call.message.edit_text(ans, reply_markup=get_faq_keyboard())


@bot_router.callback_query(F.data == "menu_about")
async def cb_about(call: CallbackQuery):
    await call.answer()
    if call.message:
        await call.message.answer(
            "🚀 <b>ZEHNPRO 3.0 IMKONIYATLARI</b>\n\n"
            "⚡ <b>Speed-Pad 6s:</b> Skanersiz 30 talik testni 6 soniyada tekshirish.\n"
            "📐 <b>Rash Modeli & DTM:</b> A+/A/B+ daraja va DTM ballari.\n"
            "📄 <b>Bilim Rentgeni PDF:</b> Mavzular kesimidagi tashxis ota-onaga 1 klikda.\n"
            "💳 <b>Kassa & Davomat:</b> Qarzdorlik, kvitansiya va dars qoldirganlarga xabar.\n"
            "🔒 <b>Ustozlar Izolyatsiyasi:</b> Har ustoz faqat o'z guruhi va ulushini ko'radi.",
            reply_markup=get_pitch_action_keyboard("repetitor"),
        )


@bot_router.callback_query(F.data == "menu_parent")
async def cb_parent_guide(call: CallbackQuery):
    await call.answer()
    if call.message:
        await call.message.answer(
            "👨‍👩‍👧 <b>OTA-ONALAR UCHUN ULANISH:</b>\n\n"
            "1️⃣ Ustozingizdan farzandingizning <b>5 xonali PIN-kodini</b> oling.\n"
            "2️⃣ O'sha 5 xonali raqamni (masalan: <code>10001</code>) shu chatga yuboring."
        )


# ==================== OBUNA, TRIAL VA TO'LOV SO'ROVI ====================


async def _send_subscription_info(
    user_id: int, full_name: str, target_msg: Message
) -> None:
    async with AsyncSessionLocal() as db:
        center = (
            await db.execute(
                select(Center).where(
                    Center.owner_telegram_id == user_id,
                    Center.plan_type != "superadmin",
                )
            )
        ).scalar_one_or_none()

        stud_count = 0
        exam_count = 0
        if center:
            stud_count = (
                await db.execute(
                    select(func.count(Student.id)).where(Student.center_id == center.id)
                )
            ).scalar() or 0
            exam_count = (
                await db.execute(
                    select(func.count(Exam.id)).where(Exam.center_id == center.id)
                )
            ).scalar() or 0

    if center:
        now = (
            datetime.utcnow()
            if (center.subscription_until and center.subscription_until.tzinfo is None)
            else datetime.now(timezone.utc)
        )
        days_left = (
            max(0, (center.subscription_until - now).days)
            if center.subscription_until
            else 999
        )
        sub_str = (
            center.subscription_until.strftime("%d.%m.%Y")
            if center.subscription_until
            else "Cheksiz"
        )
        status_badge = (
            "✅ <b>FAOL</b>"
            if center.has_valid_subscription
            else "⛔ <b>MUDDATI TUGAGAN</b>"
        )

        cabinet_block = (
            f"🪪 <b>OBUNA PASPORTINGIZ</b>\n"
            f"• Kabinet: <b>{h(center.name)}</b>\n"
            f"• Tarif: <b>{(center.plan_type or 'pro').upper()}</b> ({status_badge})\n"
            f"• Muddat: <b>{sub_str} gacha</b> ({days_left} kun qoldi)\n"
            f"• Baza: <b>{stud_count}</b> o'quvchi • <b>{exam_count}</b> imtihon\n"
            f"• Telegram ID: <code>{user_id}</code>\n"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=f"🚀 PRO ulash ({settings.PRICE_PRO:,} so'm)",
                        callback_data="fnl:choose_plan:pro",
                    ),
                    InlineKeyboardButton(
                        text=f"🏢 MAX ulash ({settings.PRICE_ENTERPRISE:,} so'm)",
                        callback_data="fnl:choose_plan:enterprise",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="❓ Savollar (FAQ)", callback_data="fnl:faq"
                    )
                ],
            ]
        )
    else:
        cabinet_block = (
            f"ℹ️ <b>Sizda hali kabinet faollashtirilmagan.</b>\n"
            f"• Telegram ID: <code>{user_id}</code>\n"
            f"• Hoziroq <b>{settings.TRIAL_DAYS} kunlik bepul sinovni</b> yoqib ishlatib ko'ring!\n"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=f"🎁 {settings.TRIAL_DAYS} kunlik Bepul Sinovni Yoqish",
                        callback_data="activate_free_trial",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=f"🚀 PRO ({settings.PRICE_PRO:,})",
                        callback_data="fnl:choose_plan:pro",
                    ),
                    InlineKeyboardButton(
                        text=f"🏢 MAX ({settings.PRICE_ENTERPRISE:,})",
                        callback_data="fnl:choose_plan:enterprise",
                    ),
                ],
            ]
        )

    pricing_block = (
        f"\n💎 <b>TARIFLAR:</b>\n"
        f"• <b>Sinov (Trial):</b> Bepul — {settings.TRIAL_DAYS} kun ({settings.LIMIT_TRIAL_STUDENTS} o'quvchi)\n"
        f"• <b>Repetitor PRO:</b> {settings.PRICE_PRO:,} so'm/oy ({settings.LIMIT_PRO_STUDENTS} o'quvchi)\n"
        f"• <b>Markaz MAX:</b> {settings.PRICE_ENTERPRISE:,} so'm/oy (Cheksiz + Ustozlar + Moliya ERP)"
    )

    await target_msg.answer(cabinet_block + pricing_block, reply_markup=kb)


@bot_router.message(F.text.in_(["💎 Obuna va Tariflar", "💎 Ustoz kabineti ochish"]))
@bot_router.message(Command("sub", "tarif"))
async def msg_subscription(message: Message):
    await _send_subscription_info(
        message.from_user.id, message.from_user.full_name, message
    )


@bot_router.callback_query(F.data == "menu_sub")
async def cb_subscription(call: CallbackQuery):
    await call.answer()
    if call.message:
        await _send_subscription_info(
            call.from_user.id, call.from_user.full_name, call.message
        )


@bot_router.callback_query(F.data == "activate_free_trial")
async def cb_activate_trial(call: CallbackQuery):
    user = call.from_user
    user_id = user.id
    full_name = user.full_name
    username_str = f"@{user.username}" if user.username else "Yo'q"

    async with AsyncSessionLocal() as db:
        existing = (
            await db.execute(
                select(Center).where(
                    Center.owner_telegram_id == user_id,
                    Center.plan_type != "superadmin",
                )
            )
        ).scalar_one_or_none()

        if existing:
            await call.answer("Sizda allaqachon kabinet mavjud!", show_alert=True)
            return

        lead = await _upsert_lead(db, user_id, full_name, user.username)
        login_str = f"tg_{user_id}"
        random_hash = await hash_password_async(generate_random_password())
        new_center = Center(
            name=f"{full_name[:120]} kabineti",
            login=login_str,
            password_hash=random_hash,
            owner_telegram_id=user_id,
            plan_type="trial",
            is_active=True,
            subscription_until=datetime.now(timezone.utc)
            + timedelta(days=settings.TRIAL_DAYS),
        )
        db.add(new_center)
        await db.commit()
        await db.refresh(new_center)

        admin_alert = (
            f"🔥 <b>YANGI TRIAL KABINET OCHILDI!</b>\n\n"
            f"👨‍🏫 Foydalanuvchi: <b>{h(full_name)}</b>\n"
            f"🎯 Segment: <b>{h(lead.segment.upper())}</b>\n"
            f"🔗 Username: {h(username_str)}\n"
            f"🆔 Telegram ID: <code>{user_id}</code>\n"
            f"⏳ Obuna: <b>{settings.TRIAL_DAYS} kunlik Trial</b>"
        )
        await notify_superadmins(
            admin_alert,
            db,
            reply_markup=get_admin_manage_keyboard(new_center.id, user_id),
        )

    await call.answer("🎉 Sinov kabinetingiz faollashtirildi!", show_alert=True)
    if call.message:
        await call.message.answer(
            f"🎉 <b>Tabriklaymiz! {settings.TRIAL_DAYS} kunlik bepul kabinetingiz tayyor!</b>\n\n"
            f"<b>Birinchi 3 daqiqada nima qiling:</b>\n"
            f"1️⃣ Pastdagi <b>«⚡ Ustoz Skaneri»</b> ni oching\n"
            f"2️⃣ 2–3 ta o'quvchi qo'shib, 5 savollik test yarating\n"
            f"3️⃣ Speed-Pad'da tekshirib, <b>«Rentgen PDF»</b> tugmasini bosing!\n\n"
            f"<i>Telefon raqamingizni tasdiqlab qo'ysangiz, kerakli paytda tezkor yordam bera olamiz:</i>",
            reply_markup=get_main_reply_keyboard(
                user_id=user_id, full_name=full_name, role="director", ask_phone=True
            ),
        )


@bot_router.callback_query(F.data.startswith("fnl:choose_plan:"))
@bot_router.callback_query(F.data == "request_paid_sub")
async def cb_request_paid_sub(call: CallbackQuery):
    user = call.from_user
    username_str = f"@{user.username}" if user.username else "Yo'q"
    chosen_plan = "Aniqlanmagan"
    if call.data.startswith("fnl:choose_plan:"):
        raw_p = call.data.split(":")[2]
        chosen_plan = (
            f"PRO ({settings.PRICE_PRO:,} so'm)"
            if raw_p == "pro"
            else f"MAX / Enterprise ({settings.PRICE_ENTERPRISE:,} so'm)"
        )

    async with AsyncSessionLocal() as db:
        role, center, _, _ = await _detect_user_role(db, user.id)
        phone_str = center.phone if (center and center.phone) else "Kiritilmagan"
        need_phone = not (center and center.phone and center.phone != "-")
        kb = get_admin_manage_keyboard(center.id, user.id) if center else None

        alert_text = (
            f"💰 <b>PULLIK OBUNA SO'ROVI!</b>\n\n"
            f"🎯 Tanlangan tarif: <b>{h(chosen_plan)}</b>\n"
            f"👨‍🏫 Foydalanuvchi: <b>{h(user.full_name)}</b>\n"
            f"📱 Telefon: <b>{h(phone_str)}</b>\n"
            f"🔗 Username: {h(username_str)}\n"
            f"🆔 Telegram ID: <code>{user.id}</code>"
        )
        await notify_superadmins(alert_text, db, reply_markup=kb)

    await call.answer("So'rovingiz adminga yuborildi!", show_alert=True)
    if call.message:
        await call.message.answer(
            f"✅ <b>{h(chosen_plan)} bo'yicha so'rovingiz qabul qilindi!</b>\n\n"
            f"Admin tez orada Telegram orqali sizga to'lov ma'lumotlarini yuboradi va obunangizni 1 daqiqada yoqib beradi.",
            reply_markup=get_main_reply_keyboard(
                user_id=user.id,
                full_name=user.full_name,
                role=role,
                ask_phone=need_phone,
            ),
        )


@bot_router.message(F.contact)
async def msg_contact_received(message: Message):
    contact = message.contact
    if not contact:
        return

    user = message.from_user
    phone = contact.phone_number
    if not phone.startswith("+"):
        phone = "+" + phone

    async with AsyncSessionLocal() as db:
        role, center, sub_teacher, _ = await _detect_user_role(db, user.id)

        if center:
            center.phone = phone[:30]
            await db.commit()
            center_id = center.id
            center_name = center.name
            final_role = "director"
        elif sub_teacher:
            center_id = sub_teacher.center_id
            center_name = f"{sub_teacher.full_name} (Fan ustozi)"
            final_role = "sub_teacher"
        else:
            login_str = f"tg_{user.id}"
            random_hash = await hash_password_async(generate_random_password())
            new_center = Center(
                name=f"{user.full_name[:120]} kabineti",
                phone=phone[:30],
                login=login_str,
                password_hash=random_hash,
                owner_telegram_id=user.id,
                plan_type="trial",
                is_active=True,
                subscription_until=datetime.now(timezone.utc)
                + timedelta(days=settings.TRIAL_DAYS),
            )
            db.add(new_center)
            await db.commit()
            await db.refresh(new_center)
            center_id = new_center.id
            center_name = new_center.name
            final_role = "director"

        username_str = f"@{user.username}" if user.username else "Yo'q"
        admin_alert = (
            f"📞 <b>TELEFON RAQAM TASDIQLANDI!</b>\n\n"
            f"👨‍🏫 Foydalanuvchi: <b>{h(user.full_name)}</b> ({h(center_name)})\n"
            f"📱 Telefon: <b>{h(phone)}</b>\n"
            f"🔗 Username: {h(username_str)}\n"
            f"🆔 Telegram ID: <code>{user.id}</code>"
        )
        await notify_superadmins(
            admin_alert,
            db,
            reply_markup=get_admin_manage_keyboard(center_id, user.id),
        )

    await message.answer(
        f"✅ <b>Rahmat! Telefon raqamingiz ({h(phone)}) tasdiqlandi.</b>",
        reply_markup=get_main_reply_keyboard(
            user_id=user.id,
            full_name=user.full_name,
            role=final_role,
            ask_phone=False,
        ),
    )


@bot_router.callback_query(F.data.startswith("adm_sub:"))
async def cb_admin_quick_sub(call: CallbackQuery):
    async with AsyncSessionLocal() as db:
        admin_ids = await get_admin_chat_ids(db)
        if call.from_user.id not in admin_ids:
            await call.answer(
                "⛔ Ruxsat yo'q! Faqat SuperAdmin uchun.", show_alert=True
            )
            return

        parts = call.data.split(":")
        if len(parts) != 4:
            await call.answer("Noto'g'ri buyruq!", show_alert=True)
            return

        _, center_id_str, plan_type, days_str = parts
        if plan_type not in ("trial", "pro", "enterprise"):
            await call.answer("Noto'g'ri tarif!", show_alert=True)
            return

        center_id = int(center_id_str)
        days = max(1, min(3650, int(days_str)))

        center = (
            await db.execute(
                select(Center).where(
                    Center.id == center_id, Center.plan_type != "superadmin"
                )
            )
        ).scalar_one_or_none()
        if not center:
            await call.answer("Markaz topilmadi!", show_alert=True)
            return

        now = (
            datetime.utcnow()
            if (center.subscription_until and center.subscription_until.tzinfo is None)
            else datetime.now(timezone.utc)
        )
        base_dt = (
            center.subscription_until
            if (center.subscription_until and center.subscription_until > now)
            else now
        )
        center.plan_type = plan_type
        center.is_active = True
        center.subscription_until = base_dt + timedelta(days=days)
        await db.commit()

        sub_str = center.subscription_until.strftime("%d.%m.%Y")
        owner_tg = center.owner_telegram_id
        center_name = center.name

    await call.answer(
        f"✅ {center_name}: +{days} kun ({plan_type.upper()}) yoqildi!",
        show_alert=True,
    )

    if owner_tg and bot_instance:
        try:
            await bot_instance.send_message(
                chat_id=owner_tg,
                text=(
                    f"🎉 <b>OBUNANGIZ FAOLLASHTIRILDI!</b>\n\n"
                    f"🏫 Kabinet: <b>{h(center_name)}</b>\n"
                    f"💎 Tarif: <b>{plan_type.upper()}</b>\n"
                    f"📅 Yangi muddat: <b>{sub_str} gacha</b> (+{days} kun)"
                ),
            )
        except Exception:
            pass


@bot_router.callback_query(F.data.startswith("adm_toggle:"))
async def cb_admin_quick_toggle(call: CallbackQuery):
    async with AsyncSessionLocal() as db:
        admin_ids = await get_admin_chat_ids(db)
        if call.from_user.id not in admin_ids:
            await call.answer(
                "⛔ Ruxsat yo'q! Faqat SuperAdmin uchun.", show_alert=True
            )
            return

        center_id = int(call.data.split(":")[1])
        center = (
            await db.execute(
                select(Center).where(
                    Center.id == center_id, Center.plan_type != "superadmin"
                )
            )
        ).scalar_one_or_none()
        if not center:
            await call.answer("Markaz topilmadi!", show_alert=True)
            return

        center.is_active = not center.is_active
        state_txt = "FAOLLASHTIRILDI 🔓" if center.is_active else "BLOKLANDI 🔒"
        await db.commit()

    await call.answer(f"{center.name}: {state_txt}", show_alert=True)


@bot_router.message(F.text == "📊 Farzandim natijasi")
async def msg_my_child_results(message: Message):
    tg_id = message.from_user.id
    full_name = message.from_user.full_name
    async with AsyncSessionLocal() as db:
        role, _, _, students = await _detect_user_role(db, tg_id)

        if not students:
            await message.answer(
                "ℹ️ <b>Siz hali o'quvchiga ulanmagansiz.</b>\n"
                "Farzandingiz ustozidan <b>5 xonali PIN-kodni</b> olib shu chatga yuboring.",
                reply_markup=get_main_reply_keyboard(tg_id, full_name, role=role),
            )
            return

        sent_any = False
        for st in students:
            ok = await send_latest_student_pdf(tg_id, st, db)
            if ok:
                sent_any = True

        if not sent_any:
            names = ", ".join(h(s.full_name) for s in students)
            await message.answer(
                f"👨‍🎓 Ulangan o'quvchi: <b>{names}</b>\n"
                f"⏳ Hozircha tekshirilgan test natijalari mavjud emas."
            )


@bot_router.message(F.text.regexp(r"^\d{5}$"))
async def msg_pin_code_handler(message: Message):
    pin = (message.text or "").strip()
    await _link_parent_by_pin(message, pin)


@bot_router.message()
async def fallback_handler(message: Message):
    tg_id = message.from_user.id
    async with AsyncSessionLocal() as db:
        role, _, _, _ = await _detect_user_role(db, tg_id)
    await message.answer(
        "👇 Pastdagi menyudan kerakli bo'limni tanlang yoki <b>5 xonali PIN-kodni</b> yuboring:",
        reply_markup=get_main_reply_keyboard(
            user_id=tg_id, full_name=message.from_user.full_name, role=role
        ),
    )


# ==================== AVTOMATIK FOLLOW-UP VA TRIAL ESLATMA DIZAYNI ====================


async def run_funnel_followup_loop() -> None:
    """
    Har 3 soatda fon rejimida ishlaydi:
    1) /start bosib lekin 20 soat ichida kabinet ochmagan lidlarga 1 marta muloyim eslatma + Namuna PDF tugmasi.
    2) 7 kunlik Trial tugashiga 48 soat qolgan ustozlarga 1 marta obuna eslatmasi.
    """
    await asyncio.sleep(90)
    while True:
        try:
            if bot_instance:
                now = datetime.now(timezone.utc)
                cutoff_20h = now - timedelta(hours=20)
                cutoff_7d = now - timedelta(days=7)

                async with AsyncSessionLocal() as db:
                    # 1. Kabinet ochmagan iliq lidlar
                    owner_ids = set(
                        (
                            await db.execute(
                                select(Center.owner_telegram_id).where(
                                    Center.owner_telegram_id.is_not(None)
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )

                    cold_leads = (
                        (
                            await db.execute(
                                select(BotLead).where(
                                    BotLead.followup_24h_sent == False,  # noqa: E712
                                    BotLead.segment.in_(
                                        ["guest", "repetitor", "center"]
                                    ),
                                    BotLead.created_at <= cutoff_20h,
                                    BotLead.created_at >= cutoff_7d,
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )

                    for lead in cold_leads:
                        if lead.telegram_id in owner_ids:
                            lead.followup_24h_sent = True
                            continue
                        try:
                            await bot_instance.send_message(
                                chat_id=lead.telegram_id,
                                text=(
                                    f"👋 Salom, <b>{h(lead.full_name)}</b>!\n\n"
                                    f"Kecha ZehnPro bilan tanishgandingiz. Hali bepul sinovni yoqib ko'rmadingiz — "
                                    f"atigi <b>30 soniyada</b> 1 ta namuna «Bilim Rentgeni» PDF ni ko'rib chiqing "
                                    f"yoki {settings.TRIAL_DAYS} kunlik bepul kabinet ochib ko'ring 👇"
                                ),
                                reply_markup=InlineKeyboardMarkup(
                                    inline_keyboard=[
                                        [
                                            InlineKeyboardButton(
                                                text="📄 Namuna PDF ko'rish",
                                                callback_data="fnl:sample_pdf",
                                            )
                                        ],
                                        [
                                            InlineKeyboardButton(
                                                text=f"🎁 {settings.TRIAL_DAYS} kunlik Bepul Sinov",
                                                callback_data="activate_free_trial",
                                            )
                                        ],
                                    ]
                                ),
                            )
                        except Exception:
                            pass
                        lead.followup_24h_sent = True

                    # 2. Trial muddati 48 soat ichida tugaydigan ustozlar
                    in_48h = now + timedelta(hours=48)
                    expiring_trials = (
                        (
                            await db.execute(
                                select(Center).where(
                                    Center.plan_type == "trial",
                                    Center.is_active == True,  # noqa: E712
                                    Center.owner_telegram_id.is_not(None),
                                    Center.subscription_until.is_not(None),
                                    Center.subscription_until > now,
                                    Center.subscription_until <= in_48h,
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )

                    for c in expiring_trials:
                        lead = (
                            await db.execute(
                                select(BotLead).where(
                                    BotLead.telegram_id == c.owner_telegram_id
                                )
                            )
                        ).scalar_one_or_none()
                        if lead and lead.trial_reminder_sent:
                            continue
                        try:
                            end_str = c.subscription_until.strftime("%d.%m.%Y")
                            await bot_instance.send_message(
                                chat_id=c.owner_telegram_id,
                                text=(
                                    f"⏳ <b>Sinov muddatingiz tugashiga kam vaqt qoldi ({end_str} gacha)!</b>\n\n"
                                    f"Kabinetdagi barcha o'quvchilaringiz va testlaringiz saqlanib turibdi. "
                                    f"To'xtovsiz ishlashda davom etish uchun qulay tarifni tanlang:"
                                ),
                                reply_markup=InlineKeyboardMarkup(
                                    inline_keyboard=[
                                        [
                                            InlineKeyboardButton(
                                                text=f"🚀 Repetitor PRO ({settings.PRICE_PRO:,} so'm)",
                                                callback_data="fnl:choose_plan:pro",
                                            )
                                        ],
                                        [
                                            InlineKeyboardButton(
                                                text=f"🏢 Markaz MAX ({settings.PRICE_ENTERPRISE:,} so'm)",
                                                callback_data="fnl:choose_plan:enterprise",
                                            )
                                        ],
                                    ]
                                ),
                            )
                        except Exception:
                            pass
                        if lead:
                            lead.trial_reminder_sent = True
                        else:
                            db.add(
                                BotLead(
                                    telegram_id=c.owner_telegram_id,
                                    full_name=c.name[:150],
                                    segment="repetitor",
                                    followup_24h_sent=True,
                                    trial_reminder_sent=True,
                                )
                            )

                    await db.commit()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"Funnel follow-up xatoligi: {e}")

        await asyncio.sleep(60 * 60 * 3)
