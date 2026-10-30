from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    PROJECT_NAME: str = "ZehnPro"
    PROJECT_SLOGAN: str = "Har bir o'quvchining bilim rentgeni"
    DEBUG: bool = True

    SECRET_KEY: str
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 10080  # 7 kun

    DATABASE_URL: str = "sqlite+aiosqlite:///./zehnpro.db"

    BOT_TOKEN: str = ""
    SUPERADMIN_TELEGRAM_ID: int = 0
    SUPERADMIN_LOGIN: str = "admin"
    SUPERADMIN_PASSWORD: str = "7678980002@Af."

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


settings = Settings()