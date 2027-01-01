from functools import lru_cache
from typing import Literal, Self

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ADBANDIT_", env_file=".env", extra="ignore")

    environment: Literal["development", "production"] = "development"
    database_url: str = "postgresql+psycopg://adbandit_owner:dev@localhost:5432/adbandit"

    # Comma-separated Fernet keys. The first encrypts; all of them can decrypt, so keys can rotate.
    token_keys: str = ""

    # Hosted sign-in service. Access tokens are checked against its published keys.
    auth_jwks_url: str = ""
    auth_issuer: str = ""
    auth_audience: str = "adbandit"
    # Development only: accept tokens signed with this shared secret.
    auth_dev_secret: str = ""

    enable_simulated_network: bool = True

    # Networks may spend more than a daily budget on a busy day, so forecasts add this margin.
    overspend_margin: float = 0.10
    # Largest move automation may make to one campaign's budget in 24 hours.
    automation_max_daily_move: float = 0.20
    # Networks revise conversions after the fact, so this many recent days are read again.
    metrics_lookback_days: int = 7

    @model_validator(mode="after")
    def _production_is_locked_down(self) -> Self:
        if self.environment == "production":
            problems = []
            if not self.token_keys:
                problems.append("ADBANDIT_TOKEN_KEYS is required")
            if not (self.auth_jwks_url and self.auth_issuer):
                problems.append("ADBANDIT_AUTH_JWKS_URL and ADBANDIT_AUTH_ISSUER are required")
            if self.auth_dev_secret:
                problems.append("ADBANDIT_AUTH_DEV_SECRET must not be set")
            if self.enable_simulated_network:
                problems.append("ADBANDIT_ENABLE_SIMULATED_NETWORK must be false")
            if problems:
                raise ValueError("unsafe production settings: " + "; ".join(problems))
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
