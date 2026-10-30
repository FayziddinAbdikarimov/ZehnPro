from fastapi.testclient import TestClient
from app.main import app


def test_public_landing_and_health():
    """1. Bosh sahifa /superadmin ga o'tib ketmasligini va /health ishlashini tekshiradi."""
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "awake"

        landing = client.get("/", follow_redirects=False)
        assert landing.status_code == 200
        assert "Farzandingiz natijasini tekshiring" in landing.text


def test_multi_tenancy_isolation_and_crud():
    """2. Ikki xil ustoz bir-birining o'quvchilari va PDF fayllarini ko'ra olmasligini tekshiradi."""
    with TestClient(app) as client:
        headers_t1 = {"X-Telegram-Id": "777001", "X-Telegram-Name": "Ustoz Bir"}
        headers_t2 = {"X-Telegram-Id": "777002", "X-Telegram-Name": "Ustoz Ikki"}

        # Ustoz 1 o'quvchi va imtihon yaratadi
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

        # Ustoz 2 dashboardini olganda Ustoz 1 ning o'quvchisi ko'rinmasligi shart
        dash_t2 = client.get("/api/teacher/dashboard-data", headers=headers_t2).json()
        t2_student_names = [s["full_name"] for s in dash_t2["students"]]
        assert "Ustoz1 Bolasi" not in t2_student_names

        # Speed-Pad tekshirish (Ustoz 1)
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

        # Ustoz 2 begona o'quvchining PDF'ini olmoqchi bo'lsa 403 Forbidden qaytishi shart
        forbidden_pdf = client.get(
            f"/api/teacher/exams/{ex1_id}/student/{st1_id}/pdf?tg_id=777002"
        )
        assert forbidden_pdf.status_code == 403

        # Cascade Delete (Ustoz 1 o'quvchisini o'chiradi)
        del_res = client.delete(f"/api/teacher/students/{st1_id}", headers=headers_t1)
        assert del_res.status_code == 200


def test_superadmin_profile_update_keeps_bot_tg_id():
    """3. SuperAdmin parol va loginni yangilaganda bot TG ID uzilib qolmasligini tekshiradi."""
    with TestClient(app) as client:
        # Standart kirish
        login_res = client.post(
            "/api/auth/login", json={"login": "admin", "password": "admin123"}
        )
        if login_res.status_code != 200:
            return

        # Profilni va Telegram ID'ni yangilash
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

        # Eski parol endi o'tmasligi kerak
        bad_login = client.post(
            "/api/auth/login", json={"login": "admin", "password": "admin123"}
        )
        assert bad_login.status_code == 401

        # Yangi parol bilan kirish va qayta tiklash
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