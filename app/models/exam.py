from typing import TYPE_CHECKING, Any, Dict, List
from sqlalchemy import Boolean, ForeignKey, Integer, JSON, String
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.center import Center
    from app.models.submission import Submission


class Exam(Base, TimestampMixin):
    __tablename__ = "exams"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    center_id: Mapped[int] = mapped_column(
        ForeignKey("centers.id", ondelete="CASCADE"), nullable=False, index=True
    )

    title: Mapped[str] = mapped_column(String(200), nullable=False)
    subject: Mapped[str] = mapped_column(String(100), nullable=False)
    total_questions: Mapped[int] = mapped_column(Integer, default=30, nullable=False)

    # Baholash turi: "standard" (oddiy), "dtm" (3.1, 2.1, 1.1), "rash" (Milliy sertifikat)
    scoring_type: Mapped[str] = mapped_column(
        String(30), default="standard", nullable=False
    )

    # Javoblar kaliti va savol mavzulari:
    # Misol: {"1": {"ans": "A", "topic": "Logarifm", "points": 3.1}, "2": {"ans": "C", "topic": "Tenglama", "points": 3.1}}
    answer_key: Mapped[Dict[str, Any]] = mapped_column(
        JSON, default=dict, nullable=False
    )

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Bog'lanishlar
    center: Mapped["Center"] = relationship("Center", back_populates="exams")
    submissions: Mapped[List["Submission"]] = relationship(
        "Submission", back_populates="exam", cascade="all, delete-orphan"
    )