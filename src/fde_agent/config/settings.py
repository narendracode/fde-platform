from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Database
    database_url: str = "postgresql+asyncpg://fde:fdepass@localhost:5432/fde_agent"
    database_url_sync: str = "postgresql://fde:fdepass@localhost:5432/fde_agent"

    # Read-only MySQL mirror source (Propguru inventory sync — Phase 1, see
    # docs/propguru-inventory-evaluation-design.md §3.3). Must only ever be used
    # for SELECT — src/fde_agent/db/mysql_session.py is the only module that
    # should import this.
    mysql_url: str = "mysql+aiomysql://fde_reader:fde_reader_pass@localhost:3306/fde_dev"

    # Redis / Celery
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"

    # LLM providers
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    tavily_api_key: str = ""
    # Gemini key, used ONLY for Google Search grounding (design doc §52) — a
    # Gemini-exclusive capability (the model searches Google and reads the
    # indexed pages itself, inside one API call) that gave measurably more
    # accurate Propguru enrichment results than the DuckDuckGo/Tavily search
    # tool path. Optional — grounding is skipped entirely (fails open to the
    # existing OpenAI-agent search path) when unset.
    google_api_key: str = ""

    # Google Maps Platform key (Geocoding API + Places API "New") — used by
    # propguru_geo.py for property geocoding and POI/proximity search
    # (proximity-accuracy fix). Deliberately a SEPARATE credential from
    # google_api_key above — Maps Platform is a different Google Cloud
    # product with its own billing/quota, on its own project, so it can be
    # created, restricted, and rotated independently of whatever project
    # backs Gemini. See docs/google-maps-api-setup.md for how to create
    # this key. Optional — fails open (falls through to the free Nominatim/
    # Overpass/Mappls path) when unset, same graceful-degradation pattern
    # as every other optional provider in this codebase.
    google_maps_api_key: str = ""

    # Object storage for unit floor plan / society layout plan documents
    # (design doc §54) — MinIO in this POC, real S3 in production (only
    # minio_endpoint_url changes; boto3's S3 API is identical either way).
    minio_endpoint_url: str = "http://localhost:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"
    minio_bucket: str = "propguru-documents"

    # LangSmith
    langchain_tracing_v2: bool = False
    langchain_api_key: str = ""
    langchain_project: str = "fde-agent-poc"

    # API security
    api_key: str = "dev-secret-key-change-in-prod"
    # Base URL the platform uses when executing approval_action HTTP calls.
    # In Docker the API calls itself via loopback; workers call via service name.
    api_base_url: str = "http://localhost:8000"

    # App
    log_level: str = "info"
    agents_config_dir: str = "agents/configs"

    # UI feature flags — comma-separated string: "sandhar,fundly,propguru" (empty = platform only)
    companies_to_show: str = "sandhar,fundly,propguru"

    # OpenTelemetry
    otel_enabled: bool = False
    otel_service_name: str = "fde-agent"
    otel_exporter_otlp_endpoint: str = "http://jaeger:4318"
    jaeger_ui_url: str = "http://localhost:16686"


settings = Settings()
