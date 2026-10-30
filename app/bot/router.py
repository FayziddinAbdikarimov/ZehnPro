import logging
import os
from datetime import datetime, timedelta, timezone
from typing import List, Optional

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
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.security import get_password_hash
from app.models.center import Center
from app.models.exam import Exam
from app.models.student import Student
from app.models.submission import Submission
from app.services.pdf_generator import PDFGenerator

logger = logging.getLogger(__name__)

bot_router = Router()
router = bot_router
bot_instance: Optional[Bot] = None
dp_instance: Optional[Dispatcher] = None

# Xotirada saqlanadigan Admin Telegram ID'lari
_runtime_admin_ids: set[int] = set()


def is_valid_bot_token(token: Optional[str]) -> bool:
    """BOT_TOKEN haqiqiy ekanligini tekshiradi."""
    if not token:
        return False
    clean = token.strip()
    return len(clean) > 20 and ":" in clean and not clean.startswith("123456")


def get_webapp_url() -> str:
    url = getattr(settings, "WEBAPP_URL", None) or os.getenv("WEBAPP_URL") or "https://zehnpro.onrender.com/webapp"
    return url.strip()


async def get_admin_chat_ids(db: AsyncSession) -> List[int]:
    """Xabarnoma yuboriladigan SuperAdmin Telegram ID'larini topadi."""
    ids = set(_runtime_admin_ids)

    # 1. Environment variable'dan tekshirish (ADMIN_TELEGRAM_ID)
    env_admin = getattr(settings, "ADMIN_TELEGRAM_ID", None) or os.getenv("ADMIN_TELEGRAM_ID")
    if env_admin and str(env_admin).strip().isdigit():
        ids.add(int(str(env_admin).strip()))

    # 2. Bazadagi 'demo' markaziga biriktirilgan SuperAdmin ID'ni tekshirish
    demo_center = (
        await db.execute(select(Center).where(Center.login == "demo"))
    ).scalar_one_or_none()
    if demo_center and demo_center.owner_telegram_id:
        ids.add(int(demo_center.owner_telegram_id))

    return list(ids)


def get_admin_manage_keyboard(center_id: int, tg_id: int) -> InlineKeyboardMarkup:
    """Adminga kelgan xabar ostida ustozni 1-klikda boshqarish tugmalari."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ +30 kun PRO yoqish",
                    callback_data=f"adm_sub:{center_id}:pro:30",
                ),
                InlineKeyboardButton(
                    text="🏢 +30 kun MAX yoqish",
                    callback_data=f"adm_sub:{center_id}:enterprise:30",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔒 Bloklash / Yoqish",
                    callback_data=f"adm_toggle:{center_id}",
                ),
                InlineKeyboardButton(
                    text="💬 Ustozga yozish",
                    url=f"tg://user?id={tg_id}",
                ),
            ],
        ]
    )


async def notify_superadmins(text: str, db: AsyncSession, reply_markup: Optional[InlineKeyboardMarkup] = None):
    """Barcha ulangan SuperAdminlarga Telegram orqali tezkor xabarnoma yuboradi."""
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


def get_main_reply_keyboard(ask_phone: bool = False) -> ReplyKeyboardMarkup:
    """Pastki asosiy menyu."""
    rows = [
        [
            KeyboardButton(
                text="📱 Ustoz Kabineti (Mini App)",
                web_app=WebAppInfo(url=get_webapp_url()),
            )
        ]
    ]
    if ask_phone:
        rows.append(
            [
                KeyboardButton(
                    text="📱 Telefon raqamni tasdiqlash (Qayta aloqa)",
                    request_contact=True,
                )
            ]
        )
    rows.extend(
        [
            [
                KeyboardButton(text="💎 Obuna va Tariflar"),
                KeyboardButton(text="ℹ️ ZehnPro haqida"),
            ],
            [
                KeyboardButton(text="👨‍👩‍👧 Ota-ona ulanishi"),
                KeyboardButton(text="📊 Farzandim natijasi"),
            ],
        ]
    )
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        input_field_placeholder="Menyudan tanlang yoki 5 xonali PIN kiriting...",
    )


def get_welcome_inline_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🚀 Ustoz Mini App'ni Ochish",
                    web_app=WebAppInfo(url=get_webapp_url()),
                )
            ],
            [
                InlineKeyboardButton(text="💎 Mening obunam va Tariflar", callback_data="menu_sub"),
                InlineKeyboardButton(text="ℹ️ Kimlar uchun?", callback_data="menu_about"),
            ],
            [
                InlineKeyboardButton(text="👨‍👩‍👧 Ota-ona sifatida ulanish", callback_data="menu_parent"),
            ],
        ]
    )


async def send_latest_student_pdf(
    chat_id: int, student: Student, db: AsyncSession
) -> bool:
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

    exam = (
        await db.execute(select(Exam).where(Exam.id == sub.exam_id))
    ).scalar_one_or_none()
    if not exam:
        return False

    center = (
        await db.execute(select(Center).where(Center.id == exam.center_id))
    ).scalar_one_or_none()

    all_subs = (
        await db.execute(
            select(Submission)
            .where(Submission.exam_id == exam.id)
            .order_by(Submission.score.desc())
        )
    ).scalars().all()
    rank = next(
        (i for i, s in enumerate(all_subs, start=1) if s.student_id == student.id), 1
    )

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
    caption = (
        f"📊 <b>BILIM RENTGENI — RASMIY NATIJA</b>\n\n"
        f"👨‍🎓 O'quvchi: <b>{student.full_name}</b>\n"
        f"🏫 Markaz: <b>{center.name if center else 'ZehnPro'}</b>\n"
        f"📝 Imtihon: <b>{exam.title} ({exam.subject})</b>\n"
        f"✅ To'g'ri javoblar: <b>{sub.correct_count} / {exam.total_questions}</b> ({sub.percentage}%)\n"
        f"🏆 Guruhdagi o'rni: <b>{rank}-o'rin</b> ({len(all_subs)} o'quvchi ichida)\n"
        f"🎯 To'plangan ball: <b>{sub.score} ball</b>\n\n"
        f"📎 <i>Quyidagi PDF faylda farzandingiz qaysi mavzularda kuchli va qaysi mavzularda qiynalayotgani batafsil ko'rsatilgan.</i>"
    )

    await bot_instance.send_document(
        chat_id=chat_id,
        document=BufferedInputFile(pdf_bytes, filename=filename),
        caption=caption,
    )
    return True


async def _link_parent_by_pin(message: Message, pin_code: str) -> None:
    async with AsyncSessionLocal() as db:
        res = await db.execute(select(Student).where(Student.unique_pin == pin_code))
        student = res.scalar_one_or_none()

        if not student:
            await message.answer(
                "❌ <b>Bunday PIN-kodli o'quvchi topilmadi!</b>\n\n"
                "Iltimos, ustozingiz bergan 5 xonali PIN-kodni tekshirib qayta yuboring (Masalan: <code>10001</code>).",
                reply_markup=get_main_reply_keyboard(),
            )
            return

        student.parent_telegram_id = message.from_user.id
        await db.commit()

        center = (
            await db.execute(select(Center).where(Center.id == student.center_id))
        ).scalar_one_or_none()

        await message.answer(
            f"🎉 <b>Muvaffaqiyatli ulandingiz!</b>\n\n"
            f"👨‍🎓 Farzandingiz: <b>{student.full_name}</b>\n"
            f"👥 Guruh: <b>{student.group_name}</b>\n"
            f"🏫 O'quv markazi / Ustoz: <b>{center.name if center else 'ZehnPro'}</b>\n\n"
            f"🔔 Endi ustoz har safar yangi test tekshirganda, farzandingizning <b>QR-kodli 'Bilim Rentgeni' PDF tahlilnomasi</b> shu yerga avtomatik yuboriladi!",
            reply_markup=get_main_reply_keyboard(),
        )

        sent = await send_latest_student_pdf(message.from_user.id, student, db)
        if not sent:
            await message.answer(
                "ℹ️ <i>Hozircha farzandingiz ishtirok etgan test natijalari kiritilmagan. Ustoz testni tekshirishi bilan natija shu yerga keladi!</i>"
            )


# ==================== SUPERADMINNI TELEGRAMDA BOG'LASH (/admin) ====================


@bot_router.message(Command("admin"))
async def cmd_bind_superadmin(message: Message):
    """SuperAdmin Telegram hisobini botga bog'lash: /admin admin123"""
    parts = (message.text or "").split(maxsplit=1)
    expected_pass = getattr(settings, "ADMIN_PASSWORD", "admin123")

    if len(parts) < 2 or parts[1].strip() != expected_pass:
        await message.answer(
            "🔐 <b>SuperAdmin xabarnomalarini yoqish uchun parol bilan yozing:</b>\n"
            "Masalan: <code>/admin admin123</code>"
        )
        return

    tg_id = message.from_user.id
    _runtime_admin_ids.add(tg_id)

    async with AsyncSessionLocal() as db:
        demo_center = (
            await db.execute(select(Center).where(Center.login == "demo"))
        ).scalar_one_or_none()
        if demo_center and not demo_center.owner_telegram_id:
            demo_center.owner_telegram_id = tg_id
            await db.commit()

    await message.answer(
        f"✅ <b>Tabriklaymiz! Siz SuperAdmin sifatida ro'yxatdan o'tdingiz!</b>\n\n"
        f"🆔 Sizning Telegram ID: <code>{tg_id}</code>\n"
        f"🔔 Endi botda har bir yangi ustoz <b>7 kunlik Sinov (Trial)</b> yoqqanda, telefon raqamini qoldirganda yoki obuna so'rovini yuborganda sizga shu yerga tezkor xabar va boshqaruv tugmalari keladi!"
    )


# ==================== UNIVERSAL /START ====================


@bot_router.message(CommandStart())
async def cmd_start(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1 and parts[1].startswith("p_"):
        pin = parts[1].replace("p_", "").strip()
        if pin.isdigit():
            await _link_parent_by_pin(message, pin)
            return

    tg_id = message.from_user.id
    full_name = message.from_user.full_name

    async with AsyncSessionLocal() as db:
        center = (
            await db.execute(select(Center).where(Center.owner_telegram_id == tg_id))
        ).scalar_one_or_none()
        linked_children = (
            await db.execute(select(Student).where(Student.parent_telegram_id == tg_id))
        ).scalars().all()

    role_badge = "🌟 <b>Status:</b> Yangi foydalanuvchi"
    need_phone = False
    if center:
        status_txt = "Faol ✅" if center.has_valid_subscription else "Muddati tugagan ⏳"
        role_badge = f"👨‍🏫 <b>Ustoz kabineti:</b> {center.name} ({status_txt})"
        if not center.phone or center.phone == "-":
            need_phone = True
    elif linked_children:
        names = ", ".join(s.full_name for s in linked_children)
        role_badge = f"👨‍👩‍👧 <b>Ota-ona:</b> {names}ga ulangan"

    text = (
        f"Assalomu alaykum, <b>{full_name}</b>! 👋\n"
        f"<b>ZehnPro — Intellektual Diagnostika va Bilim Rentgeni</b> platformasiga xush kelibsiz!\n\n"
        f"{role_badge}\n\n"
        f"🎯 <b>Platforma kimlar uchun va vazifasi nima?</b>\n"
        f"• <b>👨‍🏫 O'qituvchi va Repetitorlar:</b> Testlarni <b>Speed-Pad 6s</b> orqali 6 soniyada tekshirish, DTM (3.1/2.1) va <b>Rash modeli</b>da hisoblash.\n"
        f"• <b>🏢 O'quv Markazlari:</b> Guruh reytinglari va har bir o'quvchiga <b>QR-kodli PDF Sertifikat</b> chiqarish.\n"
        f"• <b>👨‍👩‍👧 Ota-onalar:</b> 5 xonali PIN-kod orqali farzandning qaysi mavzularda oqsayotganini jonli kuzatib borish.\n\n"
        f"👇 <i>Quyidagi menyudan o'zingizga kerakli bo'limni tanlang:</i>"
    )

    await message.answer(text, reply_markup=get_main_reply_keyboard(ask_phone=need_phone))
    await message.answer(
        "⚡ <b>Tezkor boshqaruv paneli:</b>",
        reply_markup=get_welcome_inline_keyboard(),
    )


# ==================== 1. ZEHNPRO HAQIDA ====================


async def _send_about_info(message: Message):
    text = (
        "🚀 <b>ZEHNPRO — ZAMONAVIY TA'LIM DIAGNOSTIKASI</b>\n\n"
        "Ko'pchilik repetitor va o'quv markazlarda test olingandan so'ng o'quvchiga faqat <i>«30 tadan 18 ta topding»</i> deyiladi. Lekin bola <b>aynan qaysi mavzularda</b> xato qilgani tahlil qilinmaydi.\n\n"
        "🔥 <b>ZehnPro bu muammoni 3 ta yo'nalishda hal qiladi:</b>\n\n"
        "1️⃣ <b>USTOZ VA REPETITORLAR UCHUN:</b>\n"
        "• Kamera va skanerlarsiz <b>Speed-Pad 6s</b> klaviaturasi yordamida 1 ta o'quvchi varag'ini <b>6 soniyada</b> tekshirasiz.\n"
        "• Tizim avtomatik tarzda <b>DTM (3.1 / 2.1)</b>, <b>Rash Modeli</b> yoki <b>Standart</b> usulda ballarni va o'rinlarni hisoblaydi.\n"
        "• 30–40 nafar o'quvchini ro'yxatdan 1-klikda (Bulk Import) qo'sha olasiz.\n\n"
        "2️⃣ <b>O'QUV MARKAZLARI UCHUN:</b>\n"
        "• Har bir imtihondan so'ng markazingiz nomi tushirilgan rasmiy <b>Reyting PDF</b> va har bir o'quvchi uchun <b>QR-kodli 'Bilim Rentgeni' PDF</b> tahlilnomasi tayyorlanadi.\n\n"
        "3️⃣ <b>OTA-ONALAR UCHUN:</b>\n"
        "• Ota-ona farzandining 5 xonali PIN-kodini botga 1 marta kiritadi.\n"
        "• Farzandi qaysi mavzuni 🟢 <b>A'lo</b>, 🟡 <b>O'rtacha</b> yoki 🔴 <b>Qoniqarsiz (Qizil hudud)</b> o'zlashtirganini PDF hisobotda ko'rib boradi."
    )
    await message.answer(text, reply_markup=get_welcome_inline_keyboard())


@bot_router.message(F.text == "ℹ️ ZehnPro haqida")
async def msg_about(message: Message):
    await _send_about_info(message)


@bot_router.callback_query(F.data == "menu_about")
async def cb_about(call: CallbackQuery):
    await call.answer()
    if call.message:
        await _send_about_info(call.message)


# ==================== 2. OBUNA HOLATI, TRIAL VA TARIFLAR ====================


async def _send_subscription_info(user_id: int, full_name: str, target_msg: Message):
    async with AsyncSessionLocal() as db:
        center = (
            await db.execute(select(Center).where(Center.owner_telegram_id == user_id))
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
            else "⛔ <b>MUDDATI TUGAGAN / BLOKLANGAN</b>"
        )

        cabinet_block = (
            f"🪪 <b>SIZNING SHAXSIY OBUNA PASPORTINGIZ:</b>\n"
            f"• Kabinet nomi: <b>{center.name}</b>\n"
            f"• Login: <code>{center.login}</code>\n"
            f"• Telefon: <b>{center.phone or 'Kiritilmagan'}</b>\n"
            f"• Telegram ID: <code>{user_id}</code>\n"
            f"• Joriy tarif: <b>{(center.plan_type or 'pro').upper()}</b>\n"
            f"• Holati: {status_badge}\n"
            f"• Amal qilish muddati: <b>{sub_str} gacha</b> ({days_left} kun qoldi)\n"
            f"• Bazangizda: <b>{stud_count} ta o'quvchi</b> | <b>{exam_count} ta imtihon</b>\n"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="📱 Ustoz Kabinetini Ochish",
                        web_app=WebAppInfo(url=get_webapp_url()),
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="💳 Obunani uzaytirish / Admin bilan bog'lanish",
                        callback_data="request_paid_sub",
                    )
                ],
            ]
        )
    else:
        cabinet_block = (
            f"ℹ️ <b>Sizda hali Ustoz kabineti faollashtirilmagan.</b>\n"
            f"• Sizning Telegram ID raqamingiz: <code>{user_id}</code>\n"
            f"• Quyidagi <b>«🎁 7 kunlik PRO Sinovni Yoqish»</b> tugmasini bosib, hoziroq bepul shaxsiy kabinet ochishingiz mumkin!\n"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🎁 7 kunlik PRO Sinovni Yoqish (Bepul)",
                        callback_data="activate_free_trial",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="💳 To'liq obuna sotib olish (Admin)",
                        callback_data="request_paid_sub",
                    )
                ],
            ]
        )

    pricing_block = (
        "\n💎 <b>ZEHNPRO OBUNA TARIFLARI:</b>\n\n"
        "1️⃣ <b>🎁 SINOV (TRIAL) — BEPUL (7 kun)</b>\n"
        "• Tizimni to'liq sinab ko'rish, Speed-Pad 6s va QR-kodli PDF generatsiya.\n\n"
        "2️⃣ <b>🚀 REPETITOR PRO — 150,000 so'm / oy</b>\n"
        "• Shaxsiy kabinet, cheksiz imtihonlar, DTM va Rash modeli, Ota-onalarga Telegram orqali 1-klikda PDF yuborish.\n\n"
        "3️⃣ <b>🏢 O'QUV MARKAZ MAX — 350,000 so'm / oy</b>\n"
        "• Katta o'quv markazlari uchun: cheksiz guruhlar, ommaviy (Bulk) boshqaruv, Excel/PDF eksport va 24/7 texnik yordam."
    )

    await target_msg.answer(cabinet_block + pricing_block, reply_markup=kb)


@bot_router.message(F.text == "💎 Obuna va Tariflar")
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
    """Yangi ustoz 7 kunlik Trial yoqqanda kabinet ochadi va SuperAdminga darhol xabar yuboradi."""
    user = call.from_user
    user_id = user.id
    full_name = user.full_name
    username_str = f"@{user.username}" if user.username else "Yo'q"

    async with AsyncSessionLocal() as db:
        existing = (
            await db.execute(select(Center).where(Center.owner_telegram_id == user_id))
        ).scalar_one_or_none()

        if existing:
            await call.answer("Sizda allaqachon kabinet mavjud!", show_alert=True)
            return

        login_str = f"tg_{user_id}"
        new_center = Center(
            name=f"{full_name} kabineti",
            login=login_str,
            password_hash=get_password_hash(str(user_id)),
            owner_telegram_id=user_id,
            plan_type="trial",
            is_active=True,
            subscription_until=datetime.now(timezone.utc) + timedelta(days=7),
        )
        db.add(new_center)
        await db.commit()
        await db.refresh(new_center)

        # SUPERADMINGA BILDIRISHNOMA YUBORISH
        admin_alert = (
            f"🔥 <b>YANGI USTOZ SINOV (TRIAL) KABINET OCHDI!</b>\n\n"
            f"👨‍🏫 Ustoz: <b>{full_name}</b>\n"
            f"🔗 Username: {username_str}\n"
            f"🆔 Telegram ID: <code>{user_id}</code>\n"
            f"🔑 Login: <code>{login_str}</code>\n"
            f"⏳ Obuna: <b>7 kunlik Trial</b>\n\n"
            f"💡 <i>Ustozga telefon raqamini tasdiqlash so'rovi yuborildi. Quyidagi tugmalar orqali uni to'g'ridan-to'g'ri boshqarishingiz mumkin:</i>"
        )
        await notify_superadmins(
            admin_alert,
            db,
            reply_markup=get_admin_manage_keyboard(new_center.id, user_id),
        )

    await call.answer("🎉 7 kunlik Sinov kabinetingiz faollashtirildi!", show_alert=True)
    if call.message:
        await call.message.answer(
            "🎉 <b>Tabriklaymiz! Sizga 7 kunlik bepul PRO Sinov kabineti ochildi!</b>\n\n"
            "📞 <i>Sizga texnik yordam ko'rsatishimiz va obuna bo'yicha bog'lanishimiz uchun pastdagi <b>«📱 Telefon raqamni tasdiqlash»</b> tugmasini bosing:</i>",
            reply_markup=get_main_reply_keyboard(ask_phone=True),
        )
        await _send_subscription_info(user_id, full_name, call.message)


@bot_router.message(F.contact)
async def msg_contact_received(message: Message):
    """Ustoz telefon raqamini yuborganda bazaga saqlaydi va SuperAdminga yuboradi."""
    contact = message.contact
    if not contact:
        return

    user = message.from_user
    phone = contact.phone_number
    if not phone.startswith("+"):
        phone = "+" + phone

    async with AsyncSessionLocal() as db:
        center = (
            await db.execute(select(Center).where(Center.owner_telegram_id == user.id))
        ).scalar_one_or_none()

        if center:
            center.phone = phone
            await db.commit()
            center_id = center.id
            center_name = center.name
        else:
            login_str = f"tg_{user.id}"
            new_center = Center(
                name=f"{user.full_name} kabineti",
                phone=phone,
                login=login_str,
                password_hash=get_password_hash(str(user.id)),
                owner_telegram_id=user.id,
                plan_type="trial",
                is_active=True,
                subscription_until=datetime.now(timezone.utc) + timedelta(days=7),
            )
            db.add(new_center)
            await db.commit()
            await db.refresh(new_center)
            center_id = new_center.id
            center_name = new_center.name

        username_str = f"@{user.username}" if user.username else "Yo'q"
        admin_alert = (
            f"📞 <b>USTOZ TELEFON RAQAMINI TASDIQLADI!</b>\n\n"
            f"👨‍🏫 Ustoz: <b>{user.full_name}</b> ({center_name})\n"
            f"📱 Telefon: <b>{phone}</b>\n"
            f"🔗 Username: {username_str}\n"
            f"🆔 Telegram ID: <code>{user.id}</code>\n\n"
            f"✅ <i>Raqam SuperAdmin paneliga ham avtomatik saqlandi!</i>"
        )
        await notify_superadmins(
            admin_alert,
            db,
            reply_markup=get_admin_manage_keyboard(center_id, user.id),
        )

    await message.answer(
        f"✅ <b>Rahmat! Telefon raqamingiz ({phone}) tasdiqlandi.</b>\n"
        f"Endi <b>«📱 Ustoz Kabineti (Mini App)»</b> tugmasini bosib ishlashni boshlashingiz mumkin!",
        reply_markup=get_main_reply_keyboard(ask_phone=False),
    )


@bot_router.callback_query(F.data == "request_paid_sub")
async def cb_request_paid_sub(call: CallbackQuery):
    """Ustoz obuna sotib olish yoki uzaytirish uchun adminga so'rov yuboradi."""
    user = call.from_user
    username_str = f"@{user.username}" if user.username else "Yo'q"

    async with AsyncSessionLocal() as db:
        center = (
            await db.execute(select(Center).where(Center.owner_telegram_id == user.id))
        ).scalar_one_or_none()

        phone_str = center.phone if (center and center.phone) else "Kiritilmagan"
        kb = get_admin_manage_keyboard(center.id, user.id) if center else None

        alert_text = (
            f"💳 <b>OBUNA SOTIB OLISH / UZAYTIRISH SO'ROVI!</b>\n\n"
            f"👨‍🏫 Foydalanuvchi: <b>{user.full_name}</b>\n"
            f"📱 Telefon: <b>{phone_str}</b>\n"
            f"🔗 Username: {username_str}\n"
            f"🆔 Telegram ID: <code>{user.id}</code>\n\n"
            f"⚡ <i>Mijoz bilan bog'lanib, to'lovdan so'ng pastdagi tugma orqali obunani 1-klikda yoqib bering:</i>"
        )
        await notify_superadmins(alert_text, db, reply_markup=kb)

    await call.answer("So'rovingiz adminga yuborildi!", show_alert=True)
    if call.message:
        await call.message.answer(
            "✅ <b>Obuna bo'yicha so'rovingiz SuperAdminga yuborildi!</b>\n\n"
            "📞 Adminimiz tez orada siz bilan bog'lanadi. Agar telefon raqamingizni hali yubormagan bo'lsangiz, pastdagi <b>«📱 Telefon raqamni tasdiqlash»</b> tugmasini bosing.",
            reply_markup=get_main_reply_keyboard(ask_phone=True),
        )


# ==================== ADMIN TUGMALARI (TELEGRAMDAN TURIB BOSHQARISH) ====================


@bot_router.callback_query(F.data.startswith("adm_sub:"))
async def cb_admin_quick_sub(call: CallbackQuery):
    """SuperAdmin Telegramning o'zidan +30 kun PRO yoki MAX yoqib berishi."""
    _, center_id_str, plan_type, days_str = call.data.split(":")
    center_id = int(center_id_str)
    days = int(days_str)

    async with AsyncSessionLocal() as db:
        center = (
            await db.execute(select(Center).where(Center.id == center_id))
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

    await call.answer(f"✅ {center_name}: +{days} kun ({plan_type.upper()}) yoqildi!", show_alert=True)

    if owner_tg and bot_instance:
        try:
            await bot_instance.send_message(
                chat_id=owner_tg,
                text=(
                    f"🎉 <b>TABRIKLAYMIZ! OBUNANGIZ FAOLLASHTIRILDI!</b>\n\n"
                    f"🏫 Kabinet: <b>{center_name}</b>\n"
                    f"💎 Tarif: <b>{plan_type.upper()}</b>\n"
                    f"📅 Yangi muddat: <b>{sub_str} gacha</b> (+{days} kun)\n\n"
                    f"🚀 Pastdagi <b>«📱 Ustoz Kabineti (Mini App)»</b> tugmasi orqali to'liq quvvatda ishlashingiz mumkin!"
                ),
            )
        except Exception:
            pass


@bot_router.callback_query(F.data.startswith("adm_toggle:"))
async def cb_admin_quick_toggle(call: CallbackQuery):
    """SuperAdmin Telegramning o'zidan markazni bloklashi yoki yoqishi."""
    center_id = int(call.data.split(":")[1])
    async with AsyncSessionLocal() as db:
        center = (
            await db.execute(select(Center).where(Center.id == center_id))
        ).scalar_one_or_none()
        if not center:
            await call.answer("Markaz topilmadi!", show_alert=True)
            return

        center.is_active = not center.is_active
        state_txt = "FAOLLASHTIRILDI 🔓" if center.is_active else "BLOKLANDI 🔒"
        await db.commit()

    await call.answer(f"{center.name}: {state_txt}", show_alert=True)


# ==================== 3. OTA-ONA BO'LIMI ====================


async def _send_parent_guide(message: Message):
    text = (
        "👨‍👩‍👧 <b>OTA-ONALAR UCHUN ULANISH YO'RIQNOMASI:</b>\n\n"
        "Farzandingizning har bir test natijasi va <b>«Bilim Rentgeni» PDF</b> tahlilnomasini olib turish juda oson:\n\n"
        "1️⃣ Farzandingiz o'qiydigan ustozdan <b>5 xonali shaxsiy PIN-kodni</b> so'rang.\n"
        "2️⃣ O'sha <b>5 xonali raqamni</b> (masalan: <code>10001</code>) xuddi shu chatga yozib yuboring.\n\n"
        "✅ <i>Bot sizni darhol farzandingiz profiliga ulaydi va barcha natijalarni PDF shaklida yuborib turadi!</i>"
    )
    await message.answer(text, reply_markup=get_main_reply_keyboard())


@bot_router.message(F.text == "👨‍👩‍👧 Ota-ona ulanishi")
async def msg_parent_guide(message: Message):
    await _send_parent_guide(message)


@bot_router.callback_query(F.data == "menu_parent")
async def cb_parent_guide(call: CallbackQuery):
    await call.answer()
    if call.message:
        await _send_parent_guide(call.message)


@bot_router.message(F.text == "📊 Farzandim natijasi")
async def msg_my_child_results(message: Message):
    tg_id = message.from_user.id
    async with AsyncSessionLocal() as db:
        students = (
            await db.execute(select(Student).where(Student.parent_telegram_id == tg_id))
        ).scalars().all()

        if not students:
            await message.answer(
                "ℹ️ <b>Siz hali hech qaysi o'quvchiga ulanmagansiz!</b>\n\n"
                "Farzandingiz ustozidan <b>5 xonali PIN-kodni</b> olib, shu yerga yozib yuboring (Masalan: <code>10001</code>).",
                reply_markup=get_main_reply_keyboard(),
            )
            return

        sent_any = False
        for st in students:
            ok = await send_latest_student_pdf(tg_id, st, db)
            if ok:
                sent_any = True

        if not sent_any:
            names = ", ".join(s.full_name for s in students)
            await message.answer(
                f"👨‍🎓 Siz <b>{names}</b> profiliga ulangansiz.\n"
                f"⏳ Hozircha tekshirilgan test natijalari mavjud emas. Ustoz yangi test tekshirishi bilan PDF hisobot shu yerga keladi!"
            )


@bot_router.message(F.text.regexp(r"^\d{5}$"))
async def msg_pin_code_handler(message: Message):
    pin = (message.text or "").strip()
    await _link_parent_by_pin(message, pin)


@bot_router.message()
async def fallback_handler(message: Message):
    await message.answer(
        "👇 Quyidagi menyudan kerakli bo'limni tanlang yoki farzandingizning <b>5 xonali PIN-kodini</b> yuboring:",
        reply_markup=get_main_reply_keyboard(),
    )