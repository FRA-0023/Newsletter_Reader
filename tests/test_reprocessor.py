from src.core.reprocessor import NewsletterReprocessor


def test_reprocessor_get_records(tmp_path):
    from config.settings import EnvSettings, load_yaml_config
    from src.adapters.sqlite_store import SQLiteStore

    db_path = tmp_path / "test_reprocess.db"
    store = SQLiteStore(str(db_path))

    store.record_processed(
        message_id="<msg-1@test.com>",
        domain_id="alpha_strategy",
        subject="Test Strategy",
        notion_page_id="page-uuid-1",
        headline="Italian Headline",
    )
    store.record_processed(
        message_id="<msg-2@test.com>",
        domain_id="crypto",
        subject="Italian Crypto",
        notion_page_id="page-uuid-2",
        headline="Italian Crypto Headline",
    )
    store.record_processed(
        message_id="<msg-3@test.com>",
        domain_id="beta_research",
        subject="Engineering Leadership",
        notion_page_id="page-uuid-3",
        headline="Titolo Italiano",
    )

    yaml_config = load_yaml_config()
    for d in yaml_config.domains:
        d.ai.reprocessable = False
    if yaml_config.domains:
        yaml_config.domains[0].id = "alpha_strategy"
        yaml_config.domains[0].ai.reprocessable = True
    if len(yaml_config.domains) > 1:
        yaml_config.domains[1].id = "beta_research"
        yaml_config.domains[1].ai.reprocessable = True

    env = EnvSettings()
    reprocessor = NewsletterReprocessor(yaml_config, env, store)

    # When domain is 'all', only domains flagged reprocessable in YAML are returned.
    records = reprocessor.get_reprocessable_records(domain_id="all")
    assert len(records) == 2
    ids = [r["message_id"] for r in records]
    assert "<msg-1@test.com>" in ids
    assert "<msg-3@test.com>" in ids
    assert "<msg-2@test.com>" not in ids

    # When targeting a specific domain.
    alpha_records = reprocessor.get_reprocessable_records(domain_id="alpha_strategy")
    assert len(alpha_records) == 1
    assert alpha_records[0]["message_id"] == "<msg-1@test.com>"

    store.close()


def test_reprocessor_uses_yaml_reprocessable_flag(tmp_path):
    from config.settings import EnvSettings, load_yaml_config
    from src.adapters.sqlite_store import SQLiteStore

    store = SQLiteStore(str(tmp_path / "test_reprocess_flag.db"))
    store.record_processed(
        message_id="<msg-crypto@test.com>",
        domain_id="crypto",
        subject="Crypto",
        notion_page_id="page-crypto",
    )

    yaml_config = load_yaml_config()
    for d in yaml_config.domains:
        d.ai.reprocessable = d.id == "crypto"

    reprocessor = NewsletterReprocessor(yaml_config, EnvSettings(), store)
    records = reprocessor.get_reprocessable_records(domain_id="all")
    assert len(records) == 1
    assert records[0]["domain_id"] == "crypto"
    store.close()

