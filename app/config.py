from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/tomato_live"
    redis_url: str = "redis://localhost:6379/0"
    rate_limit_enabled: bool = True

    jwt_secret: str = "dev-only-insecure-secret-change-me"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 1440

    payment_webhook_secret: str = ""
    enable_eval_hooks: bool = False

    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:1.5b"

    # Optional free-tier cloud LLM (Groq) used when GROQ_API_KEY is set
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-20b"


settings = Settings()
