import math
from typing import Any, Dict, List


class GradingEngine:
    """
    ZehnPro Diagnostika va Baholash Dvigateli:
    1. Standart baholash (har bir savol teng kuchli)
    2. DTM standarti (Bloklar bo'yicha 3.1, 2.1, 1.1 ball)
    3. Rash modeli / Milliy Sertifikat (Guruhning javoblariga qarab savol qiyinligini dinamik hisoblash)
    4. Mavzular Rentgeni (X-Ray Analysis)
    """

    @staticmethod
    def normalize_answer(ans: Any) -> str:
        if not ans:
            return ""
        return str(ans).strip().upper()

    @classmethod
    def evaluate_submission(
        cls,
        answer_key: Dict[str, Any],
        student_answers: Dict[str, str],
        scoring_type: str = "standard",
        total_questions: int = 30,
    ) -> Dict[str, Any]:
        """
        Bitta o'quvchining javoblarini tekshiradi va Bilim Rentgeni hisobotini qaytaradi.
        """
        correct_count = 0
        wrong_count = 0
        total_score = 0.0
        max_possible_score = 0.0

        topics_stats: Dict[str, Dict[str, Any]] = {}
        question_breakdown: Dict[str, Dict[str, Any]] = {}

        for q_num in range(1, total_questions + 1):
            q_key = str(q_num)
            key_info = answer_key.get(q_key, {})

            # Kalit oddiy harf ("A") yoki dict ({"ans": "A", "topic": "Logarifm", "points": 3.1}) bo'lishi mumkin
            if isinstance(key_info, str):
                correct_ans = cls.normalize_answer(key_info)
                topic = "Umumiy mavzular"
                custom_points = None
            else:
                correct_ans = cls.normalize_answer(key_info.get("ans", ""))
                topic = (key_info.get("topic") or "Umumiy mavzular").strip()
                custom_points = key_info.get("points")

            student_ans = cls.normalize_answer(student_answers.get(q_key, ""))
            is_correct = bool(correct_ans and student_ans == correct_ans)

            # Savol balini aniqlash
            if custom_points is not None:
                q_points = float(custom_points)
            elif scoring_type == "dtm":
                # Standart 30 talik yoki 90 talik DTM mantiqi
                if q_num <= 10:
                    q_points = 3.1
                elif q_num <= 20:
                    q_points = 2.1
                else:
                    q_points = 1.1
            else:
                q_points = 1.0

            max_possible_score += q_points

            if is_correct:
                correct_count += 1
                total_score += q_points
            else:
                wrong_count += 1

            # Mavzular Rentgeni uchun yig'ish
            if topic not in topics_stats:
                topics_stats[topic] = {"total": 0, "correct": 0, "wrong_questions": []}

            topics_stats[topic]["total"] += 1
            if is_correct:
                topics_stats[topic]["correct"] += 1
            else:
                topics_stats[topic]["wrong_questions"].append(q_num)

            question_breakdown[q_key] = {
                "student_ans": student_ans or "-",
                "correct_ans": correct_ans,
                "is_correct": is_correct,
                "topic": topic,
                "points": round(q_points if is_correct else 0.0, 2),
            }

        # Mavzular bo'yicha svetofor statusini hisoblash
        topic_analysis: Dict[str, Any] = {}
        for topic_name, stat in topics_stats.items():
            t_total = stat["total"]
            t_corr = stat["correct"]
            pct = round((t_corr / t_total) * 100, 1) if t_total > 0 else 0.0

            if pct >= 80.0:
                status = "strong"    # Yashil: A'lo o'zlashtirilgan
                label = "A'lo"
            elif pct >= 50.0:
                status = "warning"   # Sariq: O'rtacha, mustahkamlash kerak
                label = "O'rtacha"
            else:
                status = "critical"  # Qizil: Qayta o'qish shart!
                label = "SOS (Bo'shliq)"

            topic_analysis[topic_name] = {
                "total": t_total,
                "correct": t_corr,
                "percent": pct,
                "status": status,
                "label": label,
                "wrong_questions": stat["wrong_questions"],
            }

        percentage = (
            round((correct_count / total_questions) * 100, 1)
            if total_questions > 0
            else 0.0
        )

        # Agar oddiy standart rejim bo'lsa, ballni 100 ballik shkala yoki to'g'ri javoblar sonida beramiz
        final_score = (
            round(total_score, 2)
            if scoring_type in ("dtm", "rash")
            else float(correct_count)
        )

        return {
            "correct_count": correct_count,
            "wrong_count": wrong_count,
            "score": final_score,
            "max_score": round(max_possible_score, 2),
            "percentage": percentage,
            "topic_analysis": topic_analysis,
            "question_breakdown": question_breakdown,
        }

    @classmethod
    def recalculate_rash_scores(
        cls,
        answer_key: Dict[str, Any],
        all_submissions_answers: List[Dict[str, Any]],
        total_questions: int = 30,
    ) -> Dict[int, float]:
        """
        Milliy Sertifikat (Rash modeli) algoritmi:
        Guruhdagi barcha o'quvchilarning javoblariga qarab har bir savolning qiyinlik
        og'irligini (Logit weight) hisoblaydi. Hamma topgan savol kamroq ball,
        kamchilik topgan qiyin savol ko'proq ball beradi (75–100 ballik shkala).
        """
        num_students = len(all_submissions_answers)
        if num_students == 0:
            return {}

        question_weights: Dict[str, float] = {}
        total_weight = 0.0

        for q_num in range(1, total_questions + 1):
            q_key = str(q_num)
            key_info = answer_key.get(q_key, {})
            correct_ans = cls.normalize_answer(
                key_info if isinstance(key_info, str) else key_info.get("ans", "")
            )

            solved_count = 0
            for sub in all_submissions_answers:
                s_ans = cls.normalize_answer(sub["answers"].get(q_key, ""))
                if correct_ans and s_ans == correct_ans:
                    solved_count += 1

            # Savolni yechish ehtimoli (0.05 va 0.95 oralig'ida silliqlangan)
            p_correct = (solved_count + 0.5) / (num_students + 1.0)
            # Logit qiyinlik koeffitsiyenti (1.0 dan 3.5 gacha og'irlik)
            difficulty_weight = 1.5 + math.log((1.0 - p_correct) / p_correct) * 0.45
            difficulty_weight = max(0.8, min(3.5, difficulty_weight))

            question_weights[q_key] = difficulty_weight
            total_weight += difficulty_weight

        # Har bir o'quvchining Rash balini (100 ballik shkalada) hisoblash
        rash_scores: Dict[int, float] = {}
        for sub in all_submissions_answers:
            sub_id = sub["submission_id"]
            raw_weighted = 0.0
            for q_num in range(1, total_questions + 1):
                q_key = str(q_num)
                key_info = answer_key.get(q_key, {})
                correct_ans = cls.normalize_answer(
                    key_info if isinstance(key_info, str) else key_info.get("ans", "")
                )
                s_ans = cls.normalize_answer(sub["answers"].get(q_key, ""))
                if correct_ans and s_ans == correct_ans:
                    raw_weighted += question_weights[q_key]

            scaled_score = (raw_weighted / total_weight) * 100.0 if total_weight > 0 else 0.0
            rash_scores[sub_id] = round(scaled_score, 2)

        return rash_scores