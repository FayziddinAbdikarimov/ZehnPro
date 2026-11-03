from typing import Optional
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    PROJECT_NAME: str = "ZehnPro"
    PROJECT_SLOGAN: str = "Intellektual Diagnostika va Bilim Rentgeni"

    # Xavfsizlik va JWT
    SECRET_KEY: str = "zehnpro_enterprise_secret_key_2026_change_in_prod"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7

    # Ma'lumotlar bazasi
    DATABASE_URL: str = "sqlite+aiosqlite:///./zehnpro.db"

    # Telegram Bot va Domen sozlamalari
    BOT_TOKEN: Optional[str] = None
    BOT_USERNAME: str = "ZehnProoBot"
    PUBLIC_BASE_URL: str = "https://zehnpro.onrender.com"
    WEBAPP_URL: str = "https://zehnpro.onrender.com/webapp"

    # Boshlang'ich SuperAdmin ma'lumotlari
    ADMIN_LOGIN: str = "admin"
    ADMIN_PASSWORD: str = "admin123"
    ADMIN_PHONE: str = "+998996676497"
    ADMIN_TELEGRAM_ID: Optional[str] = None

    # Tarif narxlari (so'mda) va O'quvchi limitlari
    DEFAULT_MONTHLY_FEE: int = 300000
    TRIAL_DAYS: int = 7
    PRICE_TRIAL: int = 0
    PRICE_PRO: int = 150000
    PRICE_ENTERPRISE: int = 350000

    LIMIT_TRIAL_STUDENTS: int = 25
    LIMIT_PRO_STUDENTS: int = 200
    LIMIT_ENTERPRISE_STUDENTS: int = 999999

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    def get_student_limit(self, plan_type: Optional[str]) -> int:
        plan = (plan_type or "pro").lower()
        if plan == "trial":
            return self.LIMIT_TRIAL_STUDENTS
        if plan == "pro":
            return self.LIMIT_PRO_STUDENTS
        return self.LIMIT_ENTERPRISE_STUDENTS

    def get_plan_price(self, plan_type: Optional[str]) -> int:
        plan = (plan_type or "pro").lower()
        if plan == "trial":
            return self.PRICE_TRIAL
        if plan == "enterprise":
            return self.PRICE_ENTERPRISE
        return self.PRICE_PRO


settings = Settings()