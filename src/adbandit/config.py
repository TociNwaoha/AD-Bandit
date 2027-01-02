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

    # Optional hosted sign-in service, for API clients. Access tokens are checked against its
    # published keys.
    auth_jwks_url: str = ""
    auth_issuer: str = ""
    auth_audience: str = "adbandit"
    # Development only: accept tokens signed with this shared secret.
    auth_dev_secret: str = ""

    # Who runs this site and how to reach them. Shown in the privacy policy.
    operator_name: str = ""
    contact_email: str = ""

    enable_simulated_network: bool = True

    # Where this API is reached from a browser. Networks send people back here after sign-in.
    public_url: str = "http://localhost:8000"
    # Where to send people once a network is connected. Empty shows a plain page instead.
    web_app_url: str = ""

    google_client_id: str = ""
    google_client_secret: str = ""
    google_ads_version: str = "v26"
    meta_app_id: str = ""
    meta_app_secret: str = ""
    meta_graph_version: str = "v26.0"

    # Networks may spend more than a daily budget on a busy day, so forecasts add this margin.
    overspend_margin: float = 0.10
    # Largest move automation may make to one campaign's budget in 24 hours.
    automation_max_daily_move: float = 0.20
    # Networks revise conversions after the fact, so this many recent days are read again.
    metrics_lookback_days: int = 30
    # How far back the first read of a newly connected account goes.
    first_import_days: int = 90

    @model_validator(mode="after")
    def _production_is_locked_down(self) -> Self:
        if self.environment == "production":
            problems = []
            if not self.token_keys:
                problems.append("ADBANDIT_TOKEN_KEYS is required")
            if bool(self.auth_jwks_url) != bool(self.auth_issuer):
                problems.append("set both ADBANDIT_AUTH_JWKS_URL and ADBANDIT_AUTH_ISSUER, or none")
            if not (self.operator_name and self.contact_email):
                problems.append("ADBANDIT_OPERATOR_NAME and ADBANDIT_CONTACT_EMAIL are required")
            if self.auth_dev_secret:
                problems.append("ADBANDIT_AUTH_DEV_SECRET must not be set")
            if self.enable_simulated_network:
                problems.append("ADBANDIT_ENABLE_SIMULATED_NETWORK must be false")
            if not self.public_url.startswith("https://"):
                problems.append("ADBANDIT_PUBLIC_URL must start with https://")
            if problems:
                raise ValueError("unsafe production settings: " + "; ".join(problems))
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
