from typing import TYPE_CHECKING, Any, Dict
from sqlalchemy import Boolean, Float, ForeignKey, Integer, JSON, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.exam import Exam
    from app.models.student import Student


class Submission(Base, TimestampMixin):
    __tablename__ = "submissions"
    __table_args__ = (
        # Bitta o'quvchi bitta imtihonga faqat 1 marta natija kiritishi uchun himoya
        UniqueConstraint("exam_id", "student_id", name="uq_exam_student"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    exam_id: Mapped[int] = mapped_column(
        ForeignKey("exams.id", ondelete="CASCADE"), nullable=False, index=True
    )
    student_id: Mapped[int] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True
    )

    # O'quvchi belgilagan javoblar: {"1": "A", "2": "B", "3": "D", ...}
    student_answers: Mapped[Dict[str, str]] = mapped_column(
        JSON, default=dict, nullable=False
    )

    correct_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    wrong_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    score: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    percentage: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    # "Bilim Rentgeni" tahlili:
    # {"Logarifm": {"total": 5, "correct": 4, "percent": 80.0, "status": "good"}, ...}
    topic_analysis: Mapped[Dict[str, Any]] = mapped_column(
        JSON, default=dict, nullable=False
    )

    # Kim tekshirdi: "speedpad" (O'qituvchi) yoki "student_self" (O'quvchi uydan)
    checked_by: Mapped[str] = mapped_column(String(30), default="speedpad", nullable=False)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Bog'lanishlar
    exam: Mapped["Exam"] = relationship("Exam", back_populates="submissions")
    student: Mapped["Student"] = relationship("Student", back_populates="submissions")