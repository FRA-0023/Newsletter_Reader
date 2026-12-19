from config.settings import PROJECT_ROOT, load_yaml_config


def test_load_yaml_config():
    config = load_yaml_config()
    assert config.version == "1.0"
    assert len(config.domains) >= 3


def test_templates_exist():
    config = load_yaml_config()
    for domain in config.domains:
        template_file = PROJECT_ROOT / domain.ai.prompt_template
        if template_file.exists():
            content = template_file.read_text(encoding="utf-8")
            assert len(content) > 20


def test_resolve_notion_db_id_dynamic_env(monkeypatch):
    from config.settings import (
        AIConfig,
        DomainConfig,
        EnvSettings,
        FilterConfig,
        NotionConfig,
        ScheduleConfig,
        resolve_notion_db_id,
    )

    monkeypatch.setenv("NOTION_DB_CUSTOM_DYNAMIC", "dyn-db-999")
    env = EnvSettings()
    domain = DomainConfig(
        id="custom_dom",
        display_name="Custom",
        schedule=ScheduleConfig(cron="0 9 * * *"),
        filter=FilterConfig(sender="a@b.com"),
        ai=AIConfig(prompt_template="templates/crypto.md", schema_type="business_framework"),
        notion=NotionConfig(database_env_key="NOTION_DB_CUSTOM_DYNAMIC", layout_type="framework_table"),
    )
    assert resolve_notion_db_id(env, domain) == "dyn-db-999"


def test_resolve_notion_db_id_from_dotenv_file(tmp_path, monkeypatch):
    import config.settings as settings

    fake_env = tmp_path / ".env"
    fake_env.write_text("NOTION_DB_UNDECLARED=dotenv-db-777\n", encoding="utf-8")
    monkeypatch.setattr(settings, "PROJECT_ROOT", tmp_path)
    settings._load_dotenv_map.cache_clear()

    env = settings.EnvSettings(_env_file=str(fake_env))
    domain = settings.DomainConfig(
        id="dotenv_dom",
        display_name="Dotenv",
        schedule=settings.ScheduleConfig(cron="0 9 * * *"),
        filter=settings.FilterConfig(sender="a@b.com"),
        ai=settings.AIConfig(prompt_template="templates/crypto.md", schema_type="business_framework"),
        notion=settings.NotionConfig(database_env_key="NOTION_DB_UNDECLARED", layout_type="framework_table"),
    )
    assert settings.resolve_notion_db_id(env, domain) == "dotenv-db-777"
    settings._load_dotenv_map.cache_clear()


