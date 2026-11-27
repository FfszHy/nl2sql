from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


DEFAULT_READINESS_TIMEOUT_SECONDS = 2.0


def _https_url(value: str) -> str:
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment:
        raise ValueError("a trusted HTTPS URL is required")
    return value


def _model_base_url(value: str) -> str:
    _https_url(value)
    if "?" in value:
        raise ValueError("a model base URL must not contain a query string")
    return value.rstrip("/")


class DeploymentSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EDA_", env_file=".env.enterprise", env_ignore_empty=True,
                                      extra="ignore", hide_input_in_errors=True, str_strip_whitespace=True)


class MigrationSettings(DeploymentSettings):
    metadata_dsn: SecretStr
    checkpoint_dsn: SecretStr
    migration_dsn: SecretStr | None = None
    checkpoint_migration_dsn: SecretStr | None = None


class EmbeddingSettings(DeploymentSettings):
    embedding_base_url: str | None = None
    embedding_api_key: SecretStr | None = Field(default=None, min_length=1)
    embedding_model: str | None = Field(default=None, min_length=1)
    embedding_batch_size: int = Field(default=10, ge=1, le=128)
    embedding_request_dimensions: bool = False

    @field_validator("embedding_base_url")
    @classmethod
    def embedding_url(cls, value: str | None) -> str | None:
        return _model_base_url(value) if value is not None else None

    @model_validator(mode="after")
    def embedding_provider_settings(self) -> "EmbeddingSettings":
        fields = (self.embedding_base_url, self.embedding_api_key, self.embedding_model)
        if any(value is not None for value in fields) and not all(value is not None for value in fields):
            raise ValueError("Configure EDA_EMBEDDING_BASE_URL, EDA_EMBEDDING_MODEL and EDA_EMBEDDING_API_KEY together.")
        return self

    @property
    def has_embeddings(self) -> bool:
        return self.embedding_base_url is not None


class Settings(MigrationSettings, EmbeddingSettings):
    business_dsn: SecretStr
    executor_role: str = Field(default="agent_ro_executor", pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
    pg_cost_limit: int = Field(default=500_000, ge=1)
    pg_large_relation_rows: int = Field(default=1_000_000, ge=1)
    pg_nested_loop_rows: int = Field(default=10_000_000, ge=1)
    oidc_issuer: str
    oidc_jwks_url: str
    oidc_audience: str = Field(min_length=1)
    oidc_algorithm: Literal["RS256", "ES256"] = "RS256"
    oidc_roles_claim: str = "roles"
    oidc_orgs_claim: str = "allowed_org_ids"
    oidc_client_id: str | None = None
    oidc_authorization_endpoint: str | None = None
    oidc_token_endpoint: str | None = None
    oidc_scope: str = "openid profile"
    chat_base_url: str
    chat_api_key: SecretStr = Field(min_length=1)
    chat_model: str = Field(min_length=1)
    chat_max_tokens: int | None = Field(default=None, ge=1)
    chat_temperature: float | None = Field(default=None, ge=0, le=2)
    chat_read_timeout_seconds: int = Field(default=35, ge=1, le=600)
    chat_thinking: Literal["enabled", "disabled"] | None = None
    chat_reasoning_effort: str | None = Field(default=None, min_length=1, max_length=80)
    data_key: SecretStr
    readiness_timeout_seconds: float = Field(default=DEFAULT_READINESS_TIMEOUT_SECONDS, gt=0, le=30)
    result_ttl_seconds: int = Field(default=900, ge=60, le=86_400)
    max_query_seconds: int = Field(default=180, ge=15, le=600)
    max_concurrent_queries: int = Field(default=5, ge=1, le=8)
    strict_model_results: bool = True

    @field_validator("oidc_issuer", "oidc_jwks_url", "oidc_authorization_endpoint", "oidc_token_endpoint")
    @classmethod
    def https_url(cls, value: str | None) -> str | None:
        return _https_url(value) if value is not None else None

    @field_validator("chat_base_url")
    @classmethod
    def chat_url(cls, value: str) -> str:
        return _model_base_url(value)

    @model_validator(mode="after")
    def chat_reasoning_settings(self) -> "Settings":
        if self.chat_thinking == "disabled" and self.chat_reasoning_effort is not None:
            raise ValueError("Remove EDA_CHAT_REASONING_EFFORT when EDA_CHAT_THINKING is disabled.")
        return self

    @model_validator(mode="after")
    def browser_oidc_settings(self) -> "Settings":
        settings = (self.oidc_client_id, self.oidc_authorization_endpoint, self.oidc_token_endpoint)
        if any(settings) and not all(settings):
            raise ValueError("Configure all three browser OIDC settings together")
        return self
