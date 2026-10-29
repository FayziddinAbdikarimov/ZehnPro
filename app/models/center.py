from datetime import datetime, timezone
from typing import TYPE_CHECKING, List, Optional
from sqlalchemy import BigInteger, Boolean, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.student import Student
    from app.models.exam import Exam


class Center(Base, TimestampMixin):
    __tablename__ = "centers"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    phone: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)

    # Web kirish uchun login va parol xeshi
    login: Mapped[str] = mapped_column(String(50), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)

    # Telegram Mini App avto-login uchun
    owner_telegram_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, unique=True, index=True, nullable=True
    )

    # Tarif va obuna nazorati ("trial", "pro", "enterprise")
    plan_type: Mapped[str] = mapped_column(String(30), default="trial", nullable=False)
    subscription_until: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Bog'lanishlar (Relationships)
    students: Mapped[List["Student"]] = relationship(
        "Student", back_populates="center", cascade="all, delete-orphan"
    )
    exams: Mapped[List["Exam"]] = relationship(
        "Exam", back_populates="center", cascade="all, delete-orphan"
    )

    @property
    def has_valid_subscription(self) -> bool:
        """Markaz obunasi faol ekanligini tekshiradi."""
        if not self.is_active:
            return False
        if self.subscription_until is None:
            return True
        now = datetime.now(timezone.utc)
        sub_end = self.subscription_until
        if sub_end.tzinfo is None:
            sub_end = sub_end.replace(tzinfo=timezone.utc)
        return sub_end >= now