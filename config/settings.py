import os
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class ScheduleConfig(BaseModel):
    cron: str
    timezone: str = "Europe/Rome"


class FilterConfig(BaseModel):
    sender: str
    subject_contains: str = ""
    stop_string: Optional[str] = None


class AIConfig(BaseModel):
    model: str = "gemini-2.5-flash"
    prompt_template: str
    schema_type: str
    language: Optional[str] = None
    reprocessable: bool = False


class NotionConfig(BaseModel):
    database_env_key: Optional[str] = None
    database_id: Optional[str] = None
    layout_type: str


class DigestConfig(BaseModel):
    # ARCHITETTURA / CARICO COGNITIVO: Disabilitato di default. L'unica notifica push
    # via email desiderata è il Daily Briefing serale cumulativo delle 20:00.
    # Le newsletter individuali alimentano unicamente Notion e il database SQLite.
    enabled: bool = False
    subject_prefix: str = "[DIGEST]"
    recipient: Optional[str] = None


class DomainConfig(BaseModel):
    id: str
    display_name: str
    enabled: bool = True
    schedule: ScheduleConfig
    filter: FilterConfig
    ai: AIConfig
    notion: NotionConfig
    digest: DigestConfig = Field(default_factory=DigestConfig)


class GlobalRuntimeConfig(BaseModel):
    imap_server: str = "imap.gmail.com"
    imap_port: int = 993
    smtp_server: str = "smtp.gmail.com"
    smtp_port: int = 465
    max_retries: int = 3
    inter_email_delay_seconds: float = 5.0
    db_path: str = "data/state.db"
    language: str = "original"


class DailyBriefingScheduleConfig(BaseModel):
    enabled: bool = True
    schedule: ScheduleConfig = Field(
        default_factory=lambda: ScheduleConfig(cron="0 20 * * *", timezone="Europe/Rome")
    )
    subject_prefix: str = "[DAILY BRIEFING]"
    prompt_template: str = "templates/daily_briefing.md"
    language: str = "it"


class YamlConfig(BaseModel):
    version: str = "1.0"
    global_: GlobalRuntimeConfig = Field(alias="global", default_factory=GlobalRuntimeConfig)
    daily_briefing: DailyBriefingScheduleConfig = Field(default_factory=DailyBriefingScheduleConfig)
    domains: List[DomainConfig] = Field(default_factory=list)


class EnvSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="allow",
    )

    GMAIL_USER: str = ""
    GMAIL_APP_PASSWORD: str = ""
    GEMINI_API_KEY: str = ""
    NOTION_TOKEN: str = ""

    # Explicit environment localization override (e.g. 'en', 'it', 'es').
    # If omitted from .env, cascades to global.language defined in config/domains.yaml
    LANGUAGE: Optional[str] = None

    # Optional dedicated Notion Database for Evening Daily Intelligence Briefings
    NOTION_DB_DAILY_BRIEFING: Optional[str] = None

    DIGEST_RECIPIENT: str = ""
    DATA_DIR: str = str(PROJECT_ROOT / "data")
    LOG_LEVEL: str = "INFO"


@lru_cache(maxsize=1)
def _load_dotenv_map(env_path: Path) -> Dict[str, Optional[str]]:
    if not env_path.exists():
        return {}
    return dict(dotenv_values(env_path))


def resolve_notion_db_id(env: EnvSettings, domain: DomainConfig) -> Optional[str]:
    """Resolves a domain's Notion database ID from EnvSettings, os.environ, .env file, or YAML fallback."""
    if domain.notion.database_env_key:
        key = domain.notion.database_env_key
        val = (
            getattr(env, key, None)
            or os.environ.get(key)
            or _load_dotenv_map(PROJECT_ROOT / ".env").get(key)
        )
        if val:
            return str(val)
    return domain.notion.database_id or None


def load_yaml_config(config_path: Optional[Path] = None) -> YamlConfig:
    if config_path is None:
        config_path = PROJECT_ROOT / "config" / "domains.yaml"
        if not config_path.exists():
            example_path = PROJECT_ROOT / "config" / "domains.example.yaml"
            if example_path.exists():
                config_path = example_path

    if not config_path.exists():
        raise FileNotFoundError(f"Configuration file not found at: {config_path}")

    with open(config_path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    return YamlConfig.model_validate(raw)


def resolve_language(
    env_lang: Optional[str] = None,
    yaml_lang: Optional[str] = None,
    domain_lang: Optional[str] = None,
) -> str:
    """
    Determines output localization language following strict cascade hierarchy:
    1. Per-domain configuration override (domain.ai.language)
    2. Explicit environment variable override (LANGUAGE in .env)
    3. Global configuration in domains.yaml (global.language)
    4. Canonical fallback: 'original' to preserve the source email's language.
    """
    if domain_lang and domain_lang.strip():
        return domain_lang.strip().lower()
    if env_lang and env_lang.strip():
        return env_lang.strip().lower()
    if yaml_lang and yaml_lang.strip():
        return yaml_lang.strip().lower()
    return "original"

