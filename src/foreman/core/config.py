"""Settings, loaded from the environment.

Two properties matter here. The defaults are the zero-cost path, so a clean
clone with no ``.env`` runs entirely on the mock provider with no network. And
every credential is a :class:`~pydantic.SecretStr`, so it cannot reach a repr, a
log line or a traceback.

See ``docs/operations.md`` section 3.
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from typing import Final, Literal

from pydantic import Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from foreman.core.types import Money

__all__ = ["KEYLESS_PROVIDERS", "KNOWN_PROVIDERS", "Settings", "get_settings"]

Environment = Literal["dev", "test", "prod"]
RuntimeKind = Literal["native", "langgraph"]
PatternKind = Literal["react", "plan_execute", "reflect", "route"]

#: Every provider the registry knows how to build. A name outside this set is a
#: typo, not a provider that happens to be unconfigured, so it fails loudly.
KNOWN_PROVIDERS: Final[frozenset[str]] = frozenset(
    {"mock", "ollama", "openai", "anthropic", "google", "groq", "openrouter"}
)

#: Providers that need no credential. They are always available, which is what
#: lets a chain fall through to something that always works.
KEYLESS_PROVIDERS: Final[frozenset[str]] = frozenset({"mock", "ollama"})


class Settings(BaseSettings):
    """Runtime configuration. Every field has a working default."""

    model_config = SettingsConfigDict(
        env_prefix="FOREMAN_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: Environment = "dev"

    # --- Providers -----------------------------------------------------------
    # A tier resolves to an ordered chain. A provider with no key is skipped,
    # which is why these default to the mock and work with no .env at all.
    tier_small: list[str] = Field(default=["mock"])
    tier_large: list[str] = Field(default=["mock"])

    #: Exact models, where the ones in ``pricing.toml`` are not wanted:
    #: ``{"anthropic": {"small": "claude-haiku-5-5", "large": "claude-sonnet-5-6"}}``.
    models: dict[str, dict[Literal["small", "large"], str]] = Field(default={})
    #: A line worth more than this, in its own currency, gets the large model.
    large_model_above: Money = Field(default=Decimal(10_000), ge=0)
    #: How long the same question gets the same answer. 0 asks again every time.
    cache_seconds: int = Field(default=3600, ge=0)
    #: Also answer a question that only means the same. For explanations, never for writes.
    semantic_cache: bool = False

    ollama_base_url: str = "http://localhost:11434"
    #: A local model for the document index. Without one, matching is by letters.
    embedding_model: str | None = None
    openai_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    google_api_key: SecretStr | None = None
    groq_api_key: SecretStr | None = None
    openrouter_api_key: SecretStr | None = None

    # --- Runtime -------------------------------------------------------------
    runtime: RuntimeKind = "native"
    pattern: PatternKind = "react"
    max_steps: int = Field(default=12, gt=0)
    max_tokens_per_run: int = Field(default=40_000, gt=0)

    # --- Budget --------------------------------------------------------------
    # Checked before a call, never after. A budget found after the spend is a
    # report, not a control.
    max_cost_per_run_cents: int = Field(default=10, ge=0)
    max_cost_per_day_cents: int = Field(default=100, ge=0)
    kill_switch: bool = False

    # --- Service --------------------------------------------------------------
    #: Whether callers must prove who they are. Left out, it is on in ``prod`` only.
    #: While it is off, the service answers this machine and nobody else.
    auth_required: bool | None = None
    #: Who an unauthenticated local caller is taken to be, while ``auth_required`` is off.
    dev_role: str = "manager"
    #: Browser origins that may call the service. Everything else is refused.
    allowed_origins: list[str] = Field(default=["http://localhost:8000", "http://127.0.0.1:8000"])
    #: OAuth 2.1 access tokens. All three are needed to accept any.
    oauth_issuer: str | None = None
    oauth_audience: str | None = None
    oauth_jwks_url: str | None = None
    #: The public URL of the MCP endpoint. Tokens for it must name it as their audience.
    mcp_resource_url: str = "http://localhost:8000/mcp"

    requests_per_minute: int = Field(default=120, gt=0)
    tool_calls_per_minute: int = Field(default=1200, gt=0)
    max_concurrent_runs: int = Field(default=20, gt=0)
    max_runs_per_tenant: int = Field(default=10, gt=0)
    max_queued_runs: int = Field(default=100, ge=0)
    max_tokens_per_day: int = Field(default=2_000_000, ge=0)

    #: Where to announce a line that needs a person. Off without a URL.
    webhook_url: str | None = None
    webhook_secret: SecretStr | None = None

    # --- Optional services ---------------------------------------------------
    # Each is off by default and has a tested in-process fallback.
    enable_graph_store: bool = False
    enable_pgvector: bool = False
    enable_langfuse: bool = False

    # --- Storage -------------------------------------------------------------
    run_store_url: str = "sqlite:///./foreman.db"
    trace_dir: str = "./traces"
    warehouse_dir: str = "./warehouse"
    audit_log: str = "./audit.jsonl"
    #: A folder with an ``index.toml``. Without one, the demo's own contracts are used.
    documents_dir: str | None = None

    # --- Connections for the optional services --------------------------------
    pgvector_url: SecretStr | None = None
    neo4j_url: str = "bolt://localhost:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: SecretStr | None = None
    langfuse_host: str = "http://localhost:3000"
    langfuse_public_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None

    @field_validator("tier_small", "tier_large")
    @classmethod
    def _reject_unknown_providers(cls, chain: list[str], info: ValidationInfo) -> list[str]:
        """Fail at startup on a provider name that does not exist.

        A missing credential and a misspelled name look identical once you are
        only asking "is this configured?" — both answer no. The first is normal
        and should be skipped; the second is a mistake that would otherwise
        silently shorten the chain. Catching it here means the process refuses
        to start rather than quietly running on a fallback nobody chose.
        """
        unknown = [name for name in chain if name not in KNOWN_PROVIDERS]
        if unknown:
            raise ValueError(
                f"{info.field_name}: unknown provider(s) {sorted(unknown)}. "
                f"Known providers are {sorted(KNOWN_PROVIDERS)}."
            )
        if not chain:
            raise ValueError(f"{info.field_name}: a provider chain cannot be empty.")
        return chain

    @field_validator("models")
    @classmethod
    def _models_come_in_pairs(
        cls, models: dict[str, dict[Literal["small", "large"], str]]
    ) -> dict[str, dict[Literal["small", "large"], str]]:
        for name, picked in models.items():
            if name not in KNOWN_PROVIDERS - {"mock"}:
                raise ValueError(f"models: unknown provider {name!r}")
            if len(picked) != 2:
                raise ValueError(f"models: {name} needs both a small and a large model")
        return models

    @model_validator(mode="after")
    def _services_that_are_on_can_be_reached(self) -> Settings:
        """A service switched on without its address would fail on first use, not now."""
        if self.enable_pgvector and self.pgvector_url is None:
            raise ValueError("enable_pgvector needs pgvector_url")
        if self.enable_graph_store and self.neo4j_password is None:
            raise ValueError("enable_graph_store needs neo4j_password")
        if self.enable_langfuse and not (self.langfuse_public_key and self.langfuse_secret_key):
            raise ValueError("enable_langfuse needs langfuse_public_key and langfuse_secret_key")
        return self

    @property
    def needs_auth(self) -> bool:
        return self.env == "prod" if self.auth_required is None else self.auth_required

    @model_validator(mode="after")
    def _refuse_an_open_or_unsigned_service(self) -> Settings:
        """Mistakes that would only be noticed after they had been used."""
        if self.env == "prod" and self.auth_required is False:
            raise ValueError("auth_required cannot be off in prod")
        given = [self.oauth_issuer, self.oauth_audience, self.oauth_jwks_url]
        if any(given) and not all(given):
            raise ValueError("oauth_issuer, oauth_audience and oauth_jwks_url go together")
        if self.webhook_url and not self.webhook_secret:
            raise ValueError("webhook_url needs webhook_secret: an unsigned webhook proves nothing")
        if self.env == "prod":
            for name in ("webhook_url", "oauth_jwks_url"):
                url = getattr(self, name)
                if url and not url.startswith("https://"):
                    raise ValueError(f"{name} must use https in prod")
        return self

    def provider_configured(self, name: str) -> bool:
        """Whether a provider has what it needs to run.

        The registry uses this to *skip* a provider rather than fail on it,
        which is what lets a chain fall through to the mock. That behaviour is
        only safe for names that exist, so an unknown one raises instead of
        quietly reporting "not configured".
        """
        if name not in KNOWN_PROVIDERS:
            raise ValueError(
                f"Unknown provider {name!r}. Known providers are {sorted(KNOWN_PROVIDERS)}."
            )
        if name in KEYLESS_PROVIDERS:
            return True
        key: SecretStr | None = getattr(self, f"{name}_api_key", None)
        return key is not None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """The single load point for configuration. Cached for the process."""
    return Settings()
