from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str
    jwt_secret: str
    jwt_expire_minutes: int = 60
    timezone: str = "Europe/Kyiv"
    llm_provider: str = "local"
    llm_api_key: str = ""
    llm_model: str = "gemini-flash-lite-latest"
    llm_timeout_seconds: int = 30

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()