"""Central configuration, read from environment variables or the .env file."""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://collection:collection@localhost:5433/collection"
    # Kept apart so fixtures never roll through a developer's data; empty means database_url.
    test_database_url: str = ""

    # Baked in at image build and reported by /health.
    app_version: str = "dev"

    # Empty disables telemetry.
    otel_exporter_otlp_endpoint: str = ""
    deployment_environment: str = "dev"

    # Defaults are docker-compose's MinIO. Empty endpoint and keys mean AWS with the instance role.
    s3_endpoint_url: str = "http://localhost:9000"
    s3_bucket: str = "collection"
    s3_access_key: str = "collection"
    s3_secret_key: str = "collection-secret"  # noqa: S105  local MinIO, docker-compose.yml
    aws_region: str = "us-east-1"

    # The dimension is fixed in the pgvector schema; changing it needs a migration.
    embedding_model: str = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    embedding_dimensions: int = 384

    data_source: str = "synthetic"
    synthetic_seed: int = 42
    synthetic_n_customers: int = 1200
    synthetic_n_invoices: int = 12000

    anonymization_salt: str = "change-this-salt"
    erp_database_url: str = ""

    # Off: no chat routes, and the landing page and queue stop linking to the chat and the call.
    chat_enabled: bool = True
    # Off: the chat stays, but nothing links to the voice call, whose server is not deployed.
    call_enabled: bool = True
    # The widget is cross-origin by design; narrow this once customers are identified.
    chat_allowed_origins: str = "*"
    # Demo only: fabricates contacts for fixture customers. Env, because serve imports by string.
    chat_seed_demo: bool = False
    # Empty runs the chat on the in-memory store. The key is public and never authorises.
    default_tenant_key: str = ""
    # Fallback when the key is unknown, since it is minted by `tenant seed`.
    default_tenant_slug: str = ""

    llm_provider: str = "anthropic"
    llm_model: str = "claude-sonnet-5-5"
    anthropic_api_key: str = ""
    # Any OpenAI-protocol server; the long timeout is for a local model on CPU.
    llm_base_url: str = "http://localhost:11434/v1"
    llm_api_key: str = ""
    llm_timeout: float = 180.0
    # LLM tokens one chat visitor (a browser cookie) may spend per UTC day; 0 is no limit.
    # A message costs a few thousand: the prompt carries the retrieved passages.
    chat_daily_tokens_per_visitor: int = 100_000

    n_jobs: int = -1

    # LGPD art. 15-16: six months covers the complaint window, then the words go.
    transcript_retention_days: int = 180

    # LiveKit --dev defaults; recordings are biometric data and live under the uncommitted data/.
    livekit_url: str = "ws://127.0.0.1:7880"
    livekit_api_key: str = "devkey"
    livekit_api_secret: str = "secret"  # noqa: S105  LiveKit --dev mode pair
    turn_domain: str = ""
    # Cross-server redirects for local dev; in production Caddy routes both on one host.
    api_public_url: str = "http://127.0.0.1:8000"
    call_public_url: str = "http://127.0.0.1:8100"
    dir_calls: Path = ROOT / "data" / "calls"
    dir_voices: Path = ROOT / "data" / "voices"

    # Download cache for public datasets; pipeline output lives in object storage.
    dir_raw: Path = ROOT / "data" / "raw"
    dir_docs: Path = ROOT / "docs"
    dir_knowledge: Path = ROOT / "knowledge"

    @property
    def chat_origins(self) -> list[str]:
        return [origin.strip() for origin in self.chat_allowed_origins.split(",") if origin.strip()]

    def prepare_directories(self) -> None:
        for d in (self.dir_raw, self.dir_docs / "eda"):
            d.mkdir(parents=True, exist_ok=True)


settings = Settings()
