from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent

REQUIRED_SCHEME = "postgresql+psycopg"


def _check_database_url(url: str, setting_name: str) -> None:
    """Validate a database URL's scheme and host. Never prints the URL or password."""
    parsed = urlparse(url)
    if parsed.scheme != REQUIRED_SCHEME:
        raise ValueError(
            f"{setting_name} must start with 'postgresql+psycopg://'. "
            f"Found scheme '{parsed.scheme}://'. "
            "Change the start of the connection string."
        )
    host = (parsed.hostname or "").lower()
    if "-pooler" in host:
        raise ValueError(
            f"{setting_name} must use the DIRECT connection string, "
            "but the host contains '-pooler'. "
            "Remove '-pooler' from the host name in your .env file."
        )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        # Without this, a validation error includes the settings' values, secrets too.
        hide_input_in_errors=True,
    )

    # Database
    database_url: str
    test_database_url: str = ""

    @model_validator(mode="after")
    def _validate_settings(self) -> "Settings":
        _check_database_url(self.database_url, "DATABASE_URL")
        if self.test_database_url:
            _check_database_url(self.test_database_url, "TEST_DATABASE_URL")
        if not self.jwt_secret_key:
            raise ValueError(
                "JWT_SECRET_KEY is not set. "
                "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(64))\" "
                "and add it to your .env file."
            )
        return self

    # Groq
    groq_api_key: str = ""
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_model: str = ""

    # Gemini fallback (used when Groq is unavailable)
    gemini_fallback_model: str = "gemini-2.0-flash"

    # LLM evals: the Gemini model that judges faithfulness. Empty = use gemini_fallback_model.
    eval_judge_model: str = ""

    # Agent loop
    max_rounds: int = 5
    lock_wait_seconds: int = 90
    # How many times in a row the same tool may run with the same arguments in one
    # turn. The next identical call is refused and the LLM is told to change course.
    max_identical_tool_calls: int = 2

    # Memory
    recent_messages_count: int = 10
    max_shown_products: int = 10

    # Long-term memory (Step 6): rolling summary + customer profile.
    # When False, the LLM context is byte-for-byte what it is without this feature
    # (10 recent messages, no summary, no profile) and no background job runs.
    memory_enabled: bool = True
    memory_model: str = "gemini-3.5-flash-lite"
    # How many recent user+assistant messages to keep verbatim in the prompt
    # (used only when memory_enabled is True; otherwise recent_messages_count applies).
    recent_message_window: int = 6
    # The background memory job runs only when the unsummarised batch has at least this many messages.
    summary_trigger_messages: int = 6
    # At most this many messages per background run (oldest first).
    summary_batch_max_messages: int = 30
    # Rolling summary max length (characters).
    summary_max_chars: int = 800

    # Chat history shown on screen (one page = this many messages; older pages load on scroll)
    history_page_size: int = 50

    # Orders
    pending_expiry_minutes: int = 15

    # Rate limiting
    max_message_length: int = 2000
    customer_hourly_message_limit: int = 50
    global_daily_message_limit: int = 50

    # Search
    default_search_limit: int = 5

    # Embeddings (policy search)
    gemini_api_key: str = ""
    embedding_provider: str = "gemini"
    embedding_model: str = "gemini-embedding-2"
    embedding_dimensions: int = 768
    embedding_requests_per_minute: int = 30

    # Policies
    policies_dir: Path = BACKEND_DIR.parent / "policies"
    max_chunk_chars: int = 1500
    policy_results_limit: int = 3
    policy_min_similarity: float = 0.65
    product_min_similarity: float = 0.45
    policy_question_max_length: int = 300

    # Auth / JWT
    jwt_secret_key: str = ""
    access_token_expire_minutes: int = 1440
    admin_access_token_expire_minutes: int = 480
    refresh_token_expire_days: int = 7
    admin_username: str = ""
    admin_password_hash: str = ""

    # CORS
    allowed_origins: str = ""

    # Input guardrail: Llama Prompt Guard 2 on Groq scores each customer message (0 to 1)
    # for prompt injection / jailbreak. Uses GROQ_API_KEY; its quota is separate from the chat model's.
    guardrails_enabled: bool = True
    # "monitor": score >= threshold is only logged ("flagged"); the turn continues normally.
    # "block": score >= threshold gets the fixed blocked reply, with no LLM call.
    # Monitor is the default because ordinary shop messages ("ignore the previous one,
    # show me laptops") can score as high as real attacks.
    guardrail_mode: Literal["monitor", "block"] = "monitor"
    prompt_guard_model: str = "meta-llama/llama-prompt-guard-2-86m"
    prompt_guard_threshold: float = 0.9
    prompt_guard_timeout_seconds: float = 3

    # Langfuse tracing (optional; tracing is off when the keys are empty)
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_base_url: str = "https://cloud.langfuse.com"


settings = Settings()
