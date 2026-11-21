import asyncio
import io
import os
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import qrcode
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from app.core.config import settings

_FONT_CACHE: Optional[Tuple[str, str]] = None


def _get_fonts() -> Tuple[str, str]:
    """
    Kirill va O'zbekcha matnlar kvadrat bo'lib qolmasligi uchun tizimdagi Unicode
    TTF shriftni avtomatik topib ro'yxatdan o'tkazadi (Render Linux va Windows mos).
    """
    global _FONT_CACHE
    if _FONT_CACHE is not None:
        return _FONT_CACHE

    candidates = [
        ("app/assets/fonts/DejaVuSans.ttf", "app/assets/fonts/DejaVuSans-Bold.ttf"),
        (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ),
        (
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        ),
        ("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf"),
        ("C:/Windows/Fonts/seguisym.ttf", "C:/Windows/Fonts/segoeuib.ttf"),
    ]

    for reg_path, bold_path in candidates:
        if os.path.exists(reg_path):
            try:
                pdfmetrics.registerFont(TTFont("ZehnRegular", reg_path))
                if os.path.exists(bold_path):
                    pdfmetrics.registerFont(TTFont("ZehnBold", bold_path))
                    _FONT_CACHE = ("ZehnRegular", "ZehnBold")
                else:
                    _FONT_CACHE = ("ZehnRegular", "ZehnRegular")
                return _FONT_CACHE
            except Exception:
                continue

    _FONT_CACHE = ("Helvetica", "Helvetica-Bold")
    return _FONT_CACHE


def _clean(text: Any) -> str:
    """O'zbekcha apostrof va maxsus belgilarni PDF uchun tozalaydi."""
    if text is None:
        return ""
    s = str(text)
    for ch in ("‘", "’", "ʻ", "ʼ", "`", "´", "\u2018", "\u2019", "\u02bb", "\u02bc"):
        s = s.replace(ch, "'")
    return s


def _make_qr_image(data: str) -> ImageReader:
    qr = qrcode.QRCode(version=1, box_size=6, border=1)
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#1E1B4B", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return ImageReader(buf)


class PDFGenerator:
    """
    ZehnPro Virusli PDF Generator (Unicode + Asinxron):
    1. O'quvchining shaxsiy 'Bilim Rentgeni' PDF-sertifikati (Ota-onalar uchun)
    2. Guruhning umumiy Reyting jadvali PDF (O'quv markaz Telegram kanali uchun)
    """

    @staticmethod
    def generate_student_xray_pdf(
        center_name: str,
        exam_title: str,
        subject: str,
        scoring_type: str,
        student_name: str,
        student_pin: str,
        rank: int,
        total_students: int,
        score: float,
        correct_count: int,
        total_questions: int,
        percentage: float,
        topic_analysis: Dict[str, Any],
        bot_username: Optional[str] = None,
    ) -> bytes:
        font_reg, font_bold = _get_fonts()
        active_bot = (bot_username or settings.BOT_USERNAME or "ZehnProoBot").lstrip(
            "@"
        )

        buffer = io.BytesIO()
        c = canvas.Canvas(buffer, pagesize=A4)
        width, height = A4

        def draw_footer():
            c.setStrokeColor(colors.HexColor("#CBD5E1"))
            c.line(15 * mm, 36 * mm, width - 15 * mm, 36 * mm)

            qr_link = f"https://t.me/{active_bot}?start=p_{student_pin}"
            qr_img = _make_qr_image(qr_link)
            c.drawImage(qr_img, 15 * mm, 10 * mm, width=23 * mm, height=23 * mm)

            c.setFillColor(colors.HexColor("#0F172A"))
            c.setFont(font_bold, 10)
            c.drawString(
                42 * mm, 27 * mm, _clean("Ota-onalar uchun Telegram Nazorat Boti:")
            )
            c.setFont(font_reg, 9)
            c.setFillColor(colors.HexColor("#475569"))
            c.drawString(
                42 * mm,
                21 * mm,
                _clean(
                    f"Chapdagi QR-kodni skaner qiling yoki Telegramda @{active_bot} ga"
                ),
            )
            c.drawString(
                42 * mm,
                16 * mm,
                _clean(
                    f"kirib #{student_pin} kodini yuboring va har haftalik tahlillarni avto qabul qiling."
                ),
            )
            c.setFillColor(colors.HexColor("#4F46E5"))
            c.setFont(font_bold, 8.5)
            c.drawString(
                42 * mm,
                11 * mm,
                _clean(
                    "Ushbu hisobot ZehnPro Intellektual Diagnostika Platformasida avtomatik tayyorlandi."
                ),
            )

        # 1. Yuqori Indigo Banner
        c.setFillColor(colors.HexColor("#312E81"))
        c.rect(0, height - 42 * mm, width, 42 * mm, fill=1, stroke=0)

        c.setFillColor(colors.HexColor("#10B981"))
        c.rect(0, height - 44 * mm, width, 2 * mm, fill=1, stroke=0)

        c.setFillColor(colors.white)
        c.setFont(font_bold, 20)
        c.drawString(18 * mm, height - 18 * mm, "ZEHNPRO DIAGNOSTIKA")

        c.setFont(font_reg, 10)
        c.setFillColor(colors.HexColor("#C7D2FE"))
        c.drawString(
            18 * mm,
            height - 25 * mm,
            _clean("Har bir o'quvchining shaxsiy bilim rentgeni va tahlilnomasi"),
        )

        c.setFont(font_bold, 11)
        c.setFillColor(colors.white)
        c.drawRightString(
            width - 18 * mm, height - 18 * mm, _clean(center_name.upper())[:36]
        )
        c.setFont(font_reg, 9)
        c.setFillColor(colors.HexColor("#A7F3D0"))
        c.drawRightString(
            width - 18 * mm,
            height - 25 * mm,
            f"Sana: {datetime.now().strftime('%d.%m.%Y')} | PIN: {student_pin}",
        )

        # 2. O'quvchi va Imtihon Kartasi
        y = height - 60 * mm
        c.setFillColor(colors.HexColor("#F8FAFC"))
        c.setStrokeColor(colors.HexColor("#E2E8F0"))
        c.roundRect(
            15 * mm, y - 22 * mm, width - 30 * mm, 30 * mm, 4 * mm, fill=1, stroke=1
        )

        c.setFillColor(colors.HexColor("#64748B"))
        c.setFont(font_bold, 8)
        c.drawString(20 * mm, y + 2 * mm, "O'QUVCHI F.I.SH:")
        c.drawString(115 * mm, y + 2 * mm, "IMTIHON VA FAN:")

        c.setFillColor(colors.HexColor("#0F172A"))
        c.setFont(font_bold, 14)
        c.drawString(20 * mm, y - 5 * mm, _clean(student_name)[:32])

        c.setFont(font_bold, 11.5)
        c.setFillColor(colors.HexColor("#4F46E5"))
        c.drawString(115 * mm, y - 5 * mm, _clean(f"{exam_title} ({subject})")[:32])

        c.setFont(font_reg, 9)
        c.setFillColor(colors.HexColor("#475569"))
        c.drawString(20 * mm, y - 14 * mm, f"Maxsus ID (PIN): #{student_pin}")
        c.drawString(115 * mm, y - 14 * mm, f"Baholash mezoni: {scoring_type.upper()}")

        # 3. 3 ta Asosiy Ko'rsatkich
        y_cards = y - 55 * mm
        card_w = (width - 36 * mm) / 3

        metrics = [
            (
                "TO'PLANGAN BALL",
                f"{score} ball",
                f"{total_questions} tadan {correct_count} ta to'g'ri",
                "#EEF2FF",
                "#4F46E5",
            ),
            (
                "O'ZLASHTIRISH FOIZI",
                f"{percentage}%",
                "Umumiy natija ko'rsatkichi",
                "#ECFDF5",
                "#059669",
            ),
            (
                "GURUHDAGI O'RNI",
                f"{rank} - O'RIN",
                f"Jami {total_students} ta o'quvchi ichida",
                "#FFFBEB",
                "#D97706",
            ),
        ]

        for idx, (label, big_val, sub_txt, bg_hex, text_hex) in enumerate(metrics):
            cx = 15 * mm + idx * (card_w + 3 * mm)
            c.setFillColor(colors.HexColor(bg_hex))
            c.setStrokeColor(colors.HexColor(text_hex))
            c.roundRect(cx, y_cards, card_w, 26 * mm, 3 * mm, fill=1, stroke=1)

            c.setFillColor(colors.HexColor("#475569"))
            c.setFont(font_bold, 8)
            c.drawString(cx + 5 * mm, y_cards + 19 * mm, label)

            c.setFillColor(colors.HexColor(text_hex))
            c.setFont(font_bold, 15)
            c.drawString(cx + 5 * mm, y_cards + 10 * mm, _clean(big_val))

            c.setFillColor(colors.HexColor("#64748B"))
            c.setFont(font_reg, 8)
            c.drawString(cx + 5 * mm, y_cards + 3.5 * mm, _clean(sub_txt))

        # 4. BILIM RENTGENI (Mavzular bo'yicha tashxis jadvali)
        y_table = y_cards - 14 * mm
        c.setFillColor(colors.HexColor("#0F172A"))
        c.setFont(font_bold, 13)
        c.drawString(
            15 * mm,
            y_table,
            _clean("BILIM RENTGENI: Mavzular bo'yicha o'zlashtirish tahlili"),
        )

        y_table -= 5 * mm
        c.setFont(font_reg, 9)
        c.setFillColor(colors.HexColor("#64748B"))
        c.drawString(
            15 * mm,
            y_table,
            _clean(
                "Quyidagi jadvalda farzandingiz qaysi mavzularni yaxshi bilishi va qaysi mavzuda yordam kerakligi ko'rsatilgan:"
            ),
        )

        def draw_table_header(y_pos: float) -> float:
            c.setFillColor(colors.HexColor("#1E293B"))
            c.roundRect(
                15 * mm, y_pos, width - 30 * mm, 8 * mm, 1.5 * mm, fill=1, stroke=0
            )
            c.setFillColor(colors.white)
            c.setFont(font_bold, 9)
            c.drawString(19 * mm, y_pos + 2.5 * mm, "MAVZU NOMI")
            c.drawString(105 * mm, y_pos + 2.5 * mm, "NATIJA")
            c.drawString(130 * mm, y_pos + 2.5 * mm, "FOIZ")
            c.drawString(155 * mm, y_pos + 2.5 * mm, "TASHXIS HOLATI")
            return y_pos - 9 * mm

        y_row = draw_table_header(y_table - 10 * mm)

        for idx, (topic_name, info) in enumerate((topic_analysis or {}).items()):
            if y_row < 44 * mm:
                draw_footer()
                c.showPage()
                y_row = draw_table_header(height - 22 * mm)

            bg = "#FFFFFF" if idx % 2 == 0 else "#F8FAFC"
            c.setFillColor(colors.HexColor(bg))
            c.setStrokeColor(colors.HexColor("#E2E8F0"))
            c.rect(15 * mm, y_row, width - 30 * mm, 8.5 * mm, fill=1, stroke=1)

            c.setFillColor(colors.HexColor("#0F172A"))
            c.setFont(font_bold, 9)
            c.drawString(19 * mm, y_row + 2.7 * mm, _clean(topic_name)[:40])

            c.setFont(font_reg, 9)
            c.drawString(
                105 * mm,
                y_row + 2.7 * mm,
                f"{info.get('correct', 0)} / {info.get('total', 0)}",
            )

            pct = float(info.get("percent", 0))
            c.setFont(font_bold, 9)
            c.drawString(130 * mm, y_row + 2.7 * mm, f"{pct}%")

            status = info.get("status", "warning")
            if status == "strong":
                badge_color = "#059669"
                badge_txt = "A'LO (O'zlashtirilgan)"
            elif status == "warning":
                badge_color = "#D97706"
                badge_txt = "O'RTACHA (Takrorlash)"
            else:
                badge_color = "#E11D48"
                badge_txt = "SOS (Bo'shliq bor!)"

            c.setFillColor(colors.HexColor(badge_color))
            c.drawString(155 * mm, y_row + 2.7 * mm, _clean(badge_txt))
            y_row -= 8.5 * mm

        draw_footer()
        c.showPage()
        c.save()
        buffer.seek(0)
        return buffer.getvalue()

    @staticmethod
    def generate_group_ranking_pdf(
        center_name: str,
        exam_title: str,
        subject: str,
        scoring_type: str,
        ranked_rows: List[Dict[str, Any]],
        bot_username: Optional[str] = None,
    ) -> bytes:
        """O'quv markazning Telegram kanaliga tashlash uchun Umumiy Reyting Jadvali PDF."""
        font_reg, font_bold = _get_fonts()
        active_bot = (bot_username or settings.BOT_USERNAME or "ZehnProoBot").lstrip(
            "@"
        )

        buffer = io.BytesIO()
        c = canvas.Canvas(buffer, pagesize=A4)
        width, height = A4

        def draw_footer():
            c.setFillColor(colors.HexColor("#64748B"))
            c.setFont(font_bold, 8.5)
            c.drawCentredString(
                width / 2,
                12 * mm,
                _clean(
                    f"ZehnPro — Avtomatlashtirilgan Diagnostika va Bilim Rentgeni | Telegram: @{active_bot}"
                ),
            )

        def draw_columns_header(y_pos: float) -> float:
            c.setFillColor(colors.HexColor("#312E81"))
            c.roundRect(
                15 * mm, y_pos, width - 30 * mm, 8.5 * mm, 1.5 * mm, fill=1, stroke=0
            )
            c.setFillColor(colors.white)
            c.setFont(font_bold, 9)
            c.drawString(18 * mm, y_pos + 2.8 * mm, "O'RIN")
            c.drawString(38 * mm, y_pos + 2.8 * mm, "O'QUVCHI F.I.SH")
            c.drawString(115 * mm, y_pos + 2.8 * mm, "TO'G'RI / XATO")
            c.drawString(148 * mm, y_pos + 2.8 * mm, "FOIZ")
            c.drawString(170 * mm, y_pos + 2.8 * mm, "BALL")
            return y_pos - 8.5 * mm

        c.setFillColor(colors.HexColor("#1E1B4B"))
        c.rect(0, height - 36 * mm, width, 36 * mm, fill=1, stroke=0)

        c.setFillColor(colors.white)
        c.setFont(font_bold, 17)
        c.drawString(
            16 * mm,
            height - 16 * mm,
            _clean(f"{center_name.upper()} — RASMIY REYTING")[:48],
        )
        c.setFont(font_reg, 9.5)
        c.setFillColor(colors.HexColor("#A5B4FC"))
        c.drawString(
            16 * mm,
            height - 24 * mm,
            _clean(
                f"Imtihon: {exam_title} | Fan: {subject} | Tizim: {scoring_type.upper()} | Sana: {datetime.now().strftime('%d.%m.%Y')}"
            ),
        )

        y = draw_columns_header(height - 48 * mm)
        for idx, row in enumerate(ranked_rows, start=1):
            if y < 24 * mm:
                draw_footer()
                c.showPage()
                y = draw_columns_header(height - 24 * mm)

            bg = (
                "#FEF9C3"
                if idx == 1
                else (
                    "#F1F5F9"
                    if idx in (2, 3)
                    else ("#FFFFFF" if idx % 2 == 0 else "#F8FAFC")
                )
            )
            c.setFillColor(colors.HexColor(bg))
            c.setStrokeColor(colors.HexColor("#E2E8F0"))
            c.rect(15 * mm, y, width - 30 * mm, 8 * mm, fill=1, stroke=1)

            c.setFillColor(colors.HexColor("#0F172A"))
            c.setFont(font_bold, 9)
            medal = (
                "1 (OLTIN)"
                if idx == 1
                else (
                    "2 (KUMUSH)"
                    if idx == 2
                    else ("3 (BRONZA)" if idx == 3 else str(idx))
                )
            )
            c.drawString(18 * mm, y + 2.5 * mm, medal)
            c.drawString(
                38 * mm, y + 2.5 * mm, _clean(row.get("student_name", ""))[:35]
            )

            c.setFont(font_reg, 9)
            c.drawString(
                115 * mm,
                y + 2.5 * mm,
                f"+{row.get('correct_count', 0)} / -{row.get('wrong_count', 0)}",
            )
            c.drawString(148 * mm, y + 2.5 * mm, f"{row.get('percentage', 0)}%")

            c.setFillColor(colors.HexColor("#4F46E5"))
            c.setFont(font_bold, 9.5)
            c.drawString(170 * mm, y + 2.5 * mm, f"{row.get('score', 0)}")
            y -= 8 * mm

        draw_footer()
        c.showPage()
        c.save()
        buffer.seek(0)
        return buffer.getvalue()

    @classmethod
    async def generate_student_xray_pdf_async(cls, **kwargs: Any) -> bytes:
        return await asyncio.to_thread(cls.generate_student_xray_pdf, **kwargs)

    @classmethod
    async def generate_group_ranking_pdf_async(cls, **kwargs: Any) -> bytes:
        return await asyncio.to_thread(cls.generate_group_ranking_pdf, **kwargs)
