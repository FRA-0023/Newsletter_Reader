from pathlib import Path

from src.adapters.sqlite_store import SQLiteStore


def test_sqlite_store_idempotency(tmp_path: Path):
    db_file = tmp_path / "test_state.db"
    store = SQLiteStore(str(db_file))

    msg_id = "<test-12345@domain.com>"
    assert not store.is_processed(msg_id)

    store.record_processed(
        message_id=msg_id,
        domain_id="crypto",
        subject="Weekly Crypto Digest",
        notion_page_id="notion-uuid-999",
        digest_sent=True,
    )

    assert store.is_processed(msg_id)
    # Check another random id
    assert not store.is_processed("<different-id@domain.com>")

    store.close()


def test_email_notifier_cleaner():
    from src.adapters.email_notifier import _clean_html_markdown, _clean_plain_text

    raw_bullet = "**Principio:** Il valore non dipende dal costo"
    html_cleaned = _clean_html_markdown(raw_bullet)
    assert '<strong style="color: #0f172a; font-weight: 700;">Principio:</strong>' in html_cleaned
    assert not html_cleaned.startswith("*Principio:**")

    plain_cleaned = _clean_plain_text("•*Principio:** Il valore")
    assert plain_cleaned == "**Principio:** Il valore"


def test_language_resolution_cascade():
    from config.settings import resolve_language

    assert resolve_language("it", "en") == "it"
    assert resolve_language(None, "it") == "it"
    assert resolve_language("", "it") == "it"
    assert resolve_language(None, None) == "original"
    assert resolve_language("", "") == "original"
    assert resolve_language("ES", "it") == "es"


def test_engine_dependency_injection_end_to_end(tmp_path: Path):
    from unittest.mock import MagicMock

    from config.settings import (
        AIConfig,
        DomainConfig,
        EnvSettings,
        FilterConfig,
        GlobalRuntimeConfig,
        NotionConfig,
        ScheduleConfig,
    )
    from src.core.engine import NewsletterEngine
    from src.core.models import RawEmail
    from src.core.schemas import ExecutiveDigest, QuantitativeExtractionOutput, QuantitativeMetricsPayload

    store = SQLiteStore(str(tmp_path / "di_test.db"))
    mock_imap = MagicMock()
    mock_imap.__enter__.return_value = mock_imap
    mock_imap.fetch_unread.return_value = [
        RawEmail(
            eid="1",
            message_id="<di-1@example.com>",
            sender="s@example.com",
            subject="Macro Test",
            date_str="Fri, 11 Dec 2026 10:00:00 +0000",
            body="Body content",
        )
    ]

    mock_gemini = MagicMock()
    mock_gemini.extract_structured_content.return_value = QuantitativeExtractionOutput(
        digest=ExecutiveDigest(headline="H", bullet_1="B1", bullet_2="B2", bullet_3="B3"),
        notion_data=QuantitativeMetricsPayload(macro_topic="Macro", data_points=["P1"]),
    )
    mock_notion = MagicMock()
    mock_notion.save_page.return_value = "notion-page-di"

    engine = NewsletterEngine(
        global_config=GlobalRuntimeConfig(inter_email_delay_seconds=0),
        env_settings=EnvSettings(),
        store=store,
        imap_client=mock_imap,
        gemini_client=mock_gemini,
        notion_client=mock_notion,
        email_notifier=MagicMock(),
    )

    domain = DomainConfig(
        id="macro",
        display_name="Macro",
        schedule=ScheduleConfig(cron="0 9 * * *"),
        filter=FilterConfig(sender="s@example.com"),
        ai=AIConfig(prompt_template="templates/crypto.md", schema_type="quantitative_metrics"),
        notion=NotionConfig(database_id="db-123", layout_type="bullet_metrics"),
    )

    count = engine.process_domain(domain)
    assert count == 1
    assert store.is_processed("<di-1@example.com>")
    mock_notion.save_page.assert_called_once()
    mock_imap.mark_as_read.assert_called_once_with("1")
    store.close()


def test_gemini_validation_error_with_quota_text_does_not_raise_quota_exhausted():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    import pytest
    from pydantic import ValidationError
    from src.adapters.gemini_client import GeminiClient

    with patch("src.adapters.gemini_client.genai.Client") as mock_genai_cls:
        mock_client = MagicMock()
        # Invalid JSON matching ValidationError whose payload mentions 'quota' and '429'
        mock_client.models.generate_content.return_value = SimpleNamespace(
            text='{"bad_field": "OPEC quota raised by 429k barrels"}'
        )
        mock_genai_cls.return_value = mock_client

        client = GeminiClient(api_key="test-key")
        with pytest.raises(ValidationError):
            client.extract_structured_content(
                template_path="templates/default.md.example",
                subject="OPEC quota 429",
                body="OPEC quota analysis",
                schema_type="quantitative_metrics",
                max_retries=1,
            )


def test_sqlite_store_concurrent_writes(tmp_path: Path):
    import threading

    store = SQLiteStore(str(tmp_path / "concurrent.db"))
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            for j in range(10):
                mid = f"<t-{idx}-{j}@example.com>"
                store.record_processed(mid, "macro", f"Subject {idx}-{j}")
                assert store.is_processed(mid)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    store.close()


