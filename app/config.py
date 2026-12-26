from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "tomato-live-dispatch"
    debug: bool = False
    eval_mode: bool = False

    database_url: str = "postgresql+asyncpg://postgres:postgres@postgres:5432/dispatch"
    redis_url: str = "redis://redis:6379/0"
    dispatch_queue_name: str = "dispatch:jobs"

    jwt_secret: str = "change-me"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24

    webhook_secret: str = "dev-webhook-secret"
    webhook_tolerance_seconds: int = 300

    rider_online_ttl_seconds: int = 60
    offer_ttl_seconds: int = 30
    rider_geo_key: str = "riders:geo"
    avg_city_speed_kmh: float = 25.0

    openai_api_key: str | None = None
    openai_model: str = "gpt-4o-mini"
    openai_base_url: str = "https://api.openai.com/v1"


settings = Settings()
