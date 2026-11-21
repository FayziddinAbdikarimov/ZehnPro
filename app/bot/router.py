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
from app.models.crm import SubTeacher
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


def is_valid_bot_token(token: Optional[str]) -> bool:
    if not token:
        return False
    clean = token.strip()
    return len(clean) > 20 and ":" in clean and not clean.startswith("123456")


def get_webapp_url(
    user_id: Optional[int] = None,
    full_name: Optional[str] = None,
    path: str = "/webapp",
) -> str:
    """Kriptografik imzolangan (HMAC-SHA256) Mini App / Markaz Portali manzilini qaytaradi."""
    raw_base = (
        getattr(settings, "WEBAPP_URL", None)
        or os.getenv("WEBAPP_URL")
        or f"{settings.PUBLIC_BASE_URL}/webapp"
    ).strip()
    domain_root = raw_base.split("/webapp")[0].rstrip("/")
    target_url = f"{domain_root}{path}"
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
    """
    Rolga moslashadigan ixcham va zamonaviy klaviatura (keraksiz tugmalarsiz):
    - Direktor / Repetitor / Mehmon: Speed-Pad, Markaz ERP, Obuna, Farzandim natijasi
    - Fan ustozi: faqat Speed-Pad va kerak bo'lsa Natija
    - Ota-ona: faqat Farzandim natijasi va Ustoz kabineti ochish
    """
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


def get_welcome_inline_keyboard(has_cabinet: bool) -> InlineKeyboardMarkup:
    rows = []
    if not has_cabinet:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🎁 {settings.TRIAL_DAYS} kunlik Bepul Sinov (PRO)",
                    callback_data="activate_free_trial",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="👨‍👩‍👧 Ota-ona ulanishi",
                callback_data="menu_parent",
            ),
            InlineKeyboardButton(
                text="ℹ️ Imkoniyatlar",
                callback_data="menu_about",
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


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

    # PIN-kodni taxmin qilish (brute-force) dan himoya
    try:
        pin_limiter.hit(f"tg_pin:{tg_id}")
    except HTTPException:
        await message.answer(
            "⏳ <b>Juda ko'p PIN-kod kiritdingiz.</b> Iltimos, 1 daqiqadan so'ng qayta urinib ko'ring."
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


@bot_router.message(Command("admin"))
async def cmd_bind_superadmin(message: Message):
    tg_id = message.from_user.id
    parts = (message.text or "").split(maxsplit=1)

    # Parol chat tarixida qolib ketmasligi uchun xabarni darhol o'chiramiz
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
        f"🆔 Telegram ID: <code>{tg_id}</code>"
    )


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

    has_cabinet = role in ("director", "sub_teacher")

    if role == "director" and center:
        status_txt = (
            "Faol ✅" if center.has_valid_subscription else "Muddati tugagan ⏳"
        )
        plan_txt = (center.plan_type or "pro").upper()
        role_line = f"🏫 <b>Kabinet:</b> {h(center.name)} ({plan_txt} • {status_txt})"
    elif role == "sub_teacher" and sub_teacher:
        role_line = (
            f"👨‍💼 <b>Fan o'qituvchisi:</b> {h(sub_teacher.full_name)} "
            f"(Fan: <b>{h(sub_teacher.subject)}</b>)"
        )
    elif role == "parent":
        names = ", ".join(h(s.full_name) for s in linked_children)
        role_line = f"👨‍👩‍👧 <b>Ota-ona kabineti:</b> {names}"
    else:
        role_line = "🌟 <b>Status:</b> Yangi foydalanuvchi"

    text = (
        f"Assalomu alaykum, <b>{h(full_name)}</b>! 👋\n"
        f"<b>{h(settings.PROJECT_NAME)}</b> — ta'lim diagnostikasi va aqlli CRM tizimiga xush kelibsiz.\n\n"
        f"{role_line}\n\n"
        f"⚡ <b>Speed-Pad 6s</b> — Rash modeli, DTM va PDF Bilim Rentgeni\n"
        f"🏢 <b>Markaz ERP</b> — Kassa, davomat va ustozlar nazorati\n"
        f"👨‍👩‍👧 <b>Ota-onalar</b> — 5 xonali PIN-kod yuborib natijalarni kuzatish"
    )

    await message.answer(
        text,
        reply_markup=get_main_reply_keyboard(
            user_id=tg_id, full_name=full_name, role=role
        ),
    )
    await message.answer(
        "👇 <i>Tezkor harakatlar:</i>",
        reply_markup=get_welcome_inline_keyboard(has_cabinet=has_cabinet),
    )


async def _send_about_info(message: Message) -> None:
    text = (
        "🚀 <b>ZEHNPRO 3.0 IMKONIYATLARI</b>\n\n"
        "⚡ <b>Speed-Pad 6s:</b> Skanersiz, 30 talik testni 6 soniyada ovozli va rangli tekshirish.\n"
        "📐 <b>Rash Modeli & DTM:</b> Milliy Sertifikat (A+, A, B+) va DTM ballarini avtomatik hisoblash.\n"
        "📄 <b>Bilim Rentgeni PDF:</b> O'quvchining mavzular kesimidagi tahlili 1 klikda ota-onaga boradi.\n"
        "💳 <b>Kassa & Davomat:</b> Oylik qarzlar, rasmiy kvitansiya va dars qoldirganlarga avto-xabar.\n"
        "🔒 <b>Ustozlar Izolyatsiyasi:</b> Har bir fan ustozi faqat o'z guruhi va maosh ulushini ko'radi."
    )
    await message.answer(text)


@bot_router.callback_query(F.data == "menu_about")
async def cb_about(call: CallbackQuery):
    await call.answer()
    if call.message:
        await _send_about_info(call.message)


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
                        text="💳 Obunani uzaytirish / Tarifni oshirish",
                        callback_data="request_paid_sub",
                    )
                ]
            ]
        )
    else:
        cabinet_block = (
            f"ℹ️ <b>Sizda hali Ustoz kabineti ochilmagan.</b>\n"
            f"• Telegram ID: <code>{user_id}</code>\n"
            f"• Quyidagi tugma orqali <b>{settings.TRIAL_DAYS} kunlik bepul sinovni</b> hoziroq yoqing!\n"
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
                        text="💳 Pullik tarifga ulanish",
                        callback_data="request_paid_sub",
                    )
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
            f"🔥 <b>YANGI USTOZ SINOV (TRIAL) OCHDI!</b>\n\n"
            f"👨‍🏫 Ustoz: <b>{h(full_name)}</b>\n"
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
            f"🎉 <b>{settings.TRIAL_DAYS} kunlik bepul Sinov kabineti ochildi!</b>\n\n"
            f"Pastdagi <b>«⚡ Ustoz Skaneri»</b> tugmasini bosib darhol ishni boshlashingiz mumkin.\n"
            f"<i>Qayta aloqa uchun telefon raqamingizni tasdiqlab qo'ysangiz, admin yordam bera oladi:</i>",
            reply_markup=get_main_reply_keyboard(
                user_id=user_id, full_name=full_name, role="director", ask_phone=True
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
            # Fan ustozi kontakt yuborsa, uning uchun axlat markaz ochmaymiz!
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
            f"📞 <b>USTOZ TELEFON RAQAMINI TASDIQLADI!</b>\n\n"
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


@bot_router.callback_query(F.data == "request_paid_sub")
async def cb_request_paid_sub(call: CallbackQuery):
    user = call.from_user
    username_str = f"@{user.username}" if user.username else "Yo'q"

    async with AsyncSessionLocal() as db:
        role, center, _, _ = await _detect_user_role(db, user.id)
        phone_str = center.phone if (center and center.phone) else "Kiritilmagan"
        need_phone = not (center and center.phone and center.phone != "-")
        kb = get_admin_manage_keyboard(center.id, user.id) if center else None

        alert_text = (
            f"💳 <b>OBUNA SOTIB OLISH / UZAYTIRISH SO'ROVI!</b>\n\n"
            f"👨‍🏫 Foydalanuvchi: <b>{h(user.full_name)}</b>\n"
            f"📱 Telefon: <b>{h(phone_str)}</b>\n"
            f"🔗 Username: {h(username_str)}\n"
            f"🆔 Telegram ID: <code>{user.id}</code>"
        )
        await notify_superadmins(alert_text, db, reply_markup=kb)

    await call.answer("So'rovingiz adminga yuborildi!", show_alert=True)
    if call.message:
        await call.message.answer(
            "✅ <b>So'rovingiz SuperAdminga yuborildi!</b> Tez orada siz bilan bog'lanamiz.",
            reply_markup=get_main_reply_keyboard(
                user_id=user.id,
                full_name=user.full_name,
                role=role,
                ask_phone=need_phone,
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


@bot_router.callback_query(F.data == "menu_parent")
async def cb_parent_guide(call: CallbackQuery):
    await call.answer()
    if call.message:
        await call.message.answer(
            "👨‍👩‍👧 <b>OTA-ONALAR UCHUN ULANISH:</b>\n\n"
            "1️⃣ Ustozingizdan farzandingizning <b>5 xonali PIN-kodini</b> oling.\n"
            "2️⃣ O'sha 5 xonali raqamni (masalan: <code>10001</code>) shu chatga yuboring — natijalar avtomatik ulangan bo'ladi."
        )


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
