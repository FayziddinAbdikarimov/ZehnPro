from typing import Optional
from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import settings
from app.models.base import Base, TimestampMixin


class StudentFinance(Base):
    """O'quvchining joriy oylik tarifi va qarzdorlik holati."""

    __tablename__ = "student_finances"
    __table_args__ = {"extend_existing": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    center_id: Mapped[int] = mapped_column(
        ForeignKey("centers.id", ondelete="CASCADE"), index=True, nullable=False
    )
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"),
        unique=True,
        index=True,
        nullable=False,
    )
    monthly_fee: Mapped[int] = mapped_column(
        Integer, default=settings.DEFAULT_MONTHLY_FEE, nullable=False
    )
    debt_amount: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_payment_amount: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_payment_date: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class PaymentTransaction(Base, TimestampMixin):
    """Haqiqiy kassa va to'lovlar tarixi."""

    __tablename__ = "payment_transactions"
    __table_args__ = {"extend_existing": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    center_id: Mapped[int] = mapped_column(
        ForeignKey("centers.id", ondelete="CASCADE"), index=True, nullable=False
    )
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    amount: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tx_type: Mapped[str] = mapped_column(
        String(24), default="pay", index=True, nullable=False
    )
    note: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)


class AttendanceRecord(Base):
    """Kunlik davomat jurnali."""

    __tablename__ = "attendance_records"
    __table_args__ = (
        UniqueConstraint("student_id", "att_date", name="uq_student_att_date"),
        {"extend_existing": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    center_id: Mapped[int] = mapped_column(
        ForeignKey("centers.id", ondelete="CASCADE"), index=True, nullable=False
    )
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True, nullable=False
    )
    att_date: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="present", nullable=False)


class SubTeacher(Base):
    """O'quv markaz tarkibidagi fan o'qituvchilari."""

    __tablename__ = "sub_teachers"
    __table_args__ = (
        UniqueConstraint(
            "center_id", "teacher_telegram_id", name="uq_center_sub_teacher"
        ),
        {"extend_existing": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    center_id: Mapped[int] = mapped_column(
        ForeignKey("centers.id", ondelete="CASCADE"), index=True, nullable=False
    )
    teacher_telegram_id: Mapped[int] = mapped_column(
        BigInteger, index=True, nullable=False
    )
    full_name: Mapped[str] = mapped_column(String(128), nullable=False)
    subject: Mapped[str] = mapped_column(String(64), nullable=False)
    salary_percent: Mapped[int] = mapped_column(Integer, default=50, nullable=False)


class BotLead(Base, TimestampMixin):
    """Telegram sotuv voronkasi lidlari va avto-eslatma holati."""

    __tablename__ = "bot_leads"
    __table_args__ = {"extend_existing": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    telegram_id: Mapped[int] = mapped_column(
        BigInteger, unique=True, index=True, nullable=False
    )
    full_name: Mapped[str] = mapped_column(
        String(150), default="Foydalanuvchi", nullable=False
    )
    username: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    # "guest" | "repetitor" | "center" | "parent"
    segment: Mapped[str] = mapped_column(
        String(30), default="guest", index=True, nullable=False
    )
    saw_sample_pdf: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    saw_demo: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    followup_24h_sent: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    trial_reminder_sent: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )


class BotSetting(Base):
    """Botning dinamik sozlamalari (masalan: demo_video_file_id)."""

    __tablename__ = "bot_settings"
    __table_args__ = {"extend_existing": True}

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(500), nullable=False)
