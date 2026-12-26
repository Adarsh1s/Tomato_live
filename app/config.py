from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+asyncpg://tomato:tomato@localhost:5432/tomato"

    @field_validator("database_url", mode="before")
    @classmethod
    def normalize_database_url(cls, v: str) -> str:
        if isinstance(v, str):
            if v.startswith("postgres://"):
                return "postgresql+asyncpg://" + v[len("postgres://") :]
            if v.startswith("postgresql://"):
                return "postgresql+asyncpg://" + v[len("postgresql://") :]
        return v
    redis_url: str = "redis://localhost:6379/0"

    jwt_secret: str = "dev-secret-change-in-prod"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60

    admin_email: str = "admin@tomato.live"
    admin_password: str = "adminpass"

    webhook_secret: str = "whsec_aiopen_r2_test"
    enable_eval: bool = False

    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_base_url: str = "https://api.openai.com/v1"

    rate_limit_enabled: bool = True

    # Dispatch & ETA constants
    dispatch_radius_km: float = 5.0
    dispatch_offer_ttl_seconds: int = 30
    dispatch_cooldown_seconds: int = 120
    dispatch_retry_delay_seconds: int = 3
    rider_offline_seconds: int = 60
    prep_time_minutes: int = 15
    assumed_pickup_minutes: int = 5
    rider_speed_kmh: float = 20.0
    road_detour_factor: float = 1.3


settings = Settings()
