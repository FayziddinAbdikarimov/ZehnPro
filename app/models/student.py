from typing import TYPE_CHECKING, List, Optional
from sqlalchemy import BigInteger, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.center import Center
    from app.models.submission import Submission


class Student(Base, TimestampMixin):
    __tablename__ = "students"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    center_id: Mapped[int] = mapped_column(
        ForeignKey("centers.id", ondelete="CASCADE"), nullable=False, index=True
    )

    # 5 xonali maxsus kod (Masalan: "84920") - Speed-Pad va Bot orqali tezkor topish uchun
    unique_pin: Mapped[str] = mapped_column(
        String(15), unique=True, index=True, nullable=False
    )
    full_name: Mapped[str] = mapped_column(String(150), nullable=False)
    group_name: Mapped[str] = mapped_column(String(80), default="Umumiy", index=True)

    # Ota-ona va o'quvchi Telegram ID'lari (Avto-hisobot yuborish uchun)
    parent_telegram_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, index=True, nullable=True
    )
    student_telegram_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, index=True, nullable=True
    )

    # Bog'lanishlar
    center: Mapped["Center"] = relationship("Center", back_populates="students")
    submissions: Mapped[List["Submission"]] = relationship(
        "Submission", back_populates="student", cascade="all, delete-orphan"
    )