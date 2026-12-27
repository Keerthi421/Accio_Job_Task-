"""All settings come from environment variables (or a local .env file)."""
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)

    database_url: str
    redis_url: str
    # No default on purpose: a guessable signing key would let anyone forge an admin token.
    jwt_secret: str = Field(min_length=32)
    jwt_ttl_hours: int = 24
    payment_webhook_secret: str = Field(min_length=8)
    webhook_tolerance_seconds: int = 300
    # Creates test users without a login, so it is off unless switched on.
    eval_hooks_enabled: bool = False
    # When set, one demo login per role is created at startup with this password.
    demo_password: str | None = None
    # Used when a client sends an item without a price (there is no menu service).
    default_item_price: int = 100

    rider_offline_seconds: int = 60
    offer_seconds: float = 30
    dispatch_radius_m: int = 5000
    rate_limits_enabled: bool = True

    # Optional. Without a key, support answers come from fixed templates.
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-opus-5-6"
    port: int = 8000


@lru_cache
def get_settings() -> Settings:
    return Settings()
