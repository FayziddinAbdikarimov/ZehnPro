import os

os.environ["TESTING"] = "1"
os.environ.setdefault("SECRET_KEY", "test_super_secret_key_2026")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./zehnpro.db")
os.environ.setdefault("BOT_TOKEN", "123456:test_token")

from fastapi.testclient import TestClient
from app.main import app


def test_public_landing_and_health():
    """1. Bosh sahifa (/) va /health tekshiruvi."""
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "awake"

        landing = client.get("/", follow_redirects=False)
        assert landing.status_code == 200
        assert "Farzandingiz natijasini tekshiring" in landing.text


def test_multi_tenancy_isolation_and_crud():
    """2. Ustozlar o'rtasida ma'lumotlar izolyatsiyasi, Speed-Pad va Cascade Delete."""
    with TestClient(app) as client:
        headers_t1 = {"X-Telegram-Id": "777001", "X-Telegram-Name": "Ustoz Bir"}
        headers_t2 = {"X-Telegram-Id": "777002", "X-Telegram-Name": "Ustoz Ikki"}

        st1_res = client.post(
            "/api/teacher/students",
            json={"full_name": "Ustoz1 Bolasi", "group_name": "G1"},
            headers=headers_t1,
        )
        assert st1_res.status_code == 200
        st1_id = st1_res.json()["student"]["id"]

        ex1_res = client.post(
            "/api/teacher/exams",
            json={
                "title": "Ustoz1 Testi",
                "subject": "Matematika",
                "scoring_type": "standard",
                "total_questions": 5,
                "answer_key": {str(i): {"ans": "A", "topic": "Mavzu"} for i in range(1, 6)},
            },
            headers=headers_t1,
        )
        assert ex1_res.status_code == 200
        ex1_id = ex1_res.json()["exam_id"]

        dash_t2 = client.get("/api/teacher/dashboard-data", headers=headers_t2).json()
        t2_student_names = [s["full_name"] for s in dash_t2["students"]]
        assert "Ustoz1 Bolasi" not in t2_student_names

        sub_res = client.post(
            "/api/teacher/speedpad/submit",
            json={
                "exam_id": ex1_id,
                "student_id": st1_id,
                "student_answers": {"1": "A", "2": "A", "3": "B", "4": "A", "5": "A"},
            },
            headers=headers_t1,
        )
        assert sub_res.status_code == 200
        assert sub_res.json()["submission"]["correct_count"] == 4

        forbidden_pdf = client.get(
            f"/api/teacher/exams/{ex1_id}/student/{st1_id}/pdf?tg_id=777002"
        )
        assert forbidden_pdf.status_code == 403

        del_res = client.delete(f"/api/teacher/students/{st1_id}", headers=headers_t1)
        assert del_res.status_code == 200


def test_attendance_and_debt_crm():
    """3. Davomat (Keldi/Kelmadi) va Qarzlar/To'lovlar hisobini tekshirish."""
    with TestClient(app) as client:
        headers = {"X-Telegram-Id": "777009", "X-Telegram-Name": "CRM Ustoz"}

        st_res = client.post(
            "/api/teacher/students",
            json={
                "full_name": "Qarzdor Talaba",
                "group_name": "DTM-1",
                "monthly_fee": 350000,
                "debt_amount": 350000,
            },
            headers=headers,
        )
        assert st_res.status_code == 200
        st_id = st_res.json()["student"]["id"]

        # 1. Davomatni 'absent' (Kelmadi) qilib belgilash
        att_res = client.post(
            "/api/teacher/attendance/mark",
            json={"student_id": st_id, "att_date": "2026-10-30", "status": "absent"},
            headers=headers,
        )
        assert att_res.status_code == 200
        assert att_res.json()["attendance"] == "absent"

        # 2. 200,000 so'm to'lov qabul qilish (qarz 150,000 qolishi kerak)
        pay_res = client.post(
            f"/api/teacher/students/{st_id}/payment",
            json={"action": "pay", "amount": 200000, "monthly_fee": 350000},
            headers=headers,
        )
        assert pay_res.status_code == 200
        assert pay_res.json()["debt_amount"] == 150000

        # 3. Dashboardda qarz va davomat to'g'ri chiqishini tekshirish
        dash = client.get(
            "/api/teacher/dashboard-data?att_date=2026-10-30", headers=headers
        ).json()
        assert dash["finance_summary"]["total_debt"] >= 150000
        st_row = next(s for s in dash["students"] if s["id"] == st_id)
        assert st_row["attendance_today"] == "absent"
        assert st_row["debt_amount"] == 150000

        client.delete(f"/api/teacher/students/{st_id}", headers=headers)


def test_superadmin_profile_update_keeps_bot_tg_id():
    """4. SuperAdmin parol va loginni yangilaganda bot TG ID uzilib qolmasligini tekshiradi."""
    with TestClient(app) as client:
        login_res = client.post(
            "/api/auth/login", json={"login": "admin", "password": "admin123"}
        )
        assert login_res.status_code == 200

        upd = client.put(
            "/api/auth/admin-profile",
            json={
                "name": "Bosh Admin",
                "login": "admin",
                "phone": "+998996676497",
                "owner_telegram_id": "99887766",
                "current_password": "admin123",
                "new_password": "new_secret_password_2026",
            },
        )
        assert upd.status_code == 200
        assert upd.json()["profile"]["owner_telegram_id"] == 99887766

        bad_login = client.post(
            "/api/auth/login", json={"login": "admin", "password": "admin123"}
        )
        assert bad_login.status_code == 401

        good_login = client.post(
            "/api/auth/login",
            json={"login": "admin", "password": "new_secret_password_2026"},
        )
        assert good_login.status_code == 200

        client.put(
            "/api/auth/admin-profile",
            json={
                "name": "SuperAdmin",
                "login": "admin",
                "phone": "+998996676497",
                "owner_telegram_id": "99887766",
                "current_password": "new_secret_password_2026",
                "new_password": "admin123",
            },
        )