from pathlib import Path

from src.adapters.sqlite_store import SQLiteStore
from src.core.schemas import DailyBriefingOutput, get_schema_for_type


def test_daily_briefing_schema():
    payload = {
        "executive_title": "Divergenza Macro e Accelerazione Istituzionale",
        "macro_narrative": "La giornata evidenzia una biforcazione tra metriche demografiche in calo strutturale in Europa e una vigorosa riallocazione di capitale verso asset alternativi e modelli operativi scalabili.",
        "domain_breakdowns": [
            {
                "domain_name": "The Crypto Gateway",
                "core_thesis": "Inflow record su ETF spot BTC guidati da desk istituzionali.",
                "key_takeaways": [
                    "+$420M di volumi netti in ingresso.",
                    "Pressione di vendita assorbita su mercati OTC.",
                ],
                "notion_url": "https://notion.so/test-page-1",
            },
            {
                "domain_name": "Tristan Burns Newsletter",
                "core_thesis": "Focalizzazione sul 'Job to be Done' per evitare obsolescenza del software.",
                "key_takeaways": [
                    "Non ottimizzare l'output ma l'outcome decisionale.",
                    "Evitare la trappola del ghiacciaio (Frederic Tudor case).",
                ],
                "notion_url": "https://notion.so/test-page-2",
            }
        ],
        "actionable_priority": "Riallocare il 20% del budget tecnico sui flussi a maggior ritorno decisionale.",
    }
    schema_cls = get_schema_for_type("daily_briefing")
    obj = schema_cls.model_validate(payload)
    assert isinstance(obj, DailyBriefingOutput)
    assert len(obj.domain_breakdowns) == 2
    assert obj.executive_title == "Divergenza Macro e Accelerazione Istituzionale"


def test_sqlite_daily_records(tmp_path: Path):
    db_file = tmp_path / "test_briefing.db"
    store = SQLiteStore(str(db_file))

    # Record 2 items today
    store.record_processed(
        message_id="mid-1",
        domain_id="crypto",
        subject="Crypto Week",
        headline="Record ETF Inflows",
        bullet_1="+$400M inflows",
        bullet_2="OTC absorbing sales",
        bullet_3="Watch $65k level",
        notion_page_id="notion-111",
        digest_sent=True,
    )
    store.record_processed(
        message_id="mid-2",
        domain_id="strategy_brief",
        subject="Strategy Offers",
        headline="10x Value Rule",
        bullet_1="Value 10x price",
        bullet_2="Done-for-you delivery",
        bullet_3="Double prices",
        notion_page_id="notion-222",
        digest_sent=True,
    )

    records = store.get_records_by_date()
    assert len(records) == 2
    assert records[0]["domain_id"] == "crypto"
    assert records[0]["headline"] == "Record ETF Inflows"
    assert records[1]["domain_id"] == "strategy_brief"
    assert records[1]["bullet_1"] == "Value 10x price"

    # Test daily_briefings dedicated table persistence and retrieval
    store.record_daily_briefing(
        date_str="2026-10-03",
        executive_title="Divergenza Macro e Accelerazione",
        macro_narrative="Sintesi panoramica delle dinamiche di giornata.",
        actionable_priority="Testare pricing dinamico domani mattina.",
        domain_count=2,
        raw_json='{"status": "ok"}',
        notion_page_id="notion-page-daily-briefing-123",
    )

    briefing = store.get_daily_briefing("2026-10-03")
    assert briefing is not None
    assert briefing["executive_title"] == "Divergenza Macro e Accelerazione"
    assert briefing["domain_count"] == 2
    assert briefing["notion_page_id"] == "notion-page-daily-briefing-123"

    store.close()


def test_markdown_cleaning_and_bullets():
    from src.core.daily_briefing import _clean_html_markdown, _clean_plain_text

    cases = [
        ("**Principio:** I prodotti e i dati", '<strong style="color: #0f172a; font-weight: 700;">Principio:</strong> I prodotti e i dati'),
        ("• **Risk:** Delivering only requested data", '<strong style="color: #0f172a; font-weight: 700;">Risk:</strong> Delivering only requested data'),
        ("•*Risk:** Delivering only requested data", '<strong style="color: #0f172a; font-weight: 700;">Risk:</strong> Delivering only requested data'),
        ("*Risk:** Delivering only requested data", '<strong style="color: #0f172a; font-weight: 700;">Risk:</strong> Delivering only requested data'),
        ("- **Action:** Diagnostic questions", '<strong style="color: #0f172a; font-weight: 700;">Action:</strong> Diagnostic questions'),
        ("* **Action:** Diagnostic questions", '<strong style="color: #0f172a; font-weight: 700;">Action:</strong> Diagnostic questions'),
    ]

    for raw, expected in cases:
        assert _clean_html_markdown(raw) == expected

    # Plain text cleaning
    assert _clean_plain_text("•*Risk:** Delivering data") == "**Risk:** Delivering data"
    assert _clean_plain_text("• **Risk:** Delivering data") == "**Risk:** Delivering data"
    assert _clean_plain_text("- **Action:** Test") == "**Action:** Test"


def test_clean_executive_title():
    from src.core.daily_briefing import _clean_executive_title

    assert _clean_executive_title("Radar Odierno: Armonizzazione Marketing e Finanza") == "Armonizzazione Marketing e Finanza"
    assert _clean_executive_title("Radar: Focus Demografia") == "Focus Demografia"
    assert _clean_executive_title("Focus Odierno: Macro Economia") == "Macro Economia"
    assert _clean_executive_title("Sintesi: Strategie di Pricing") == "Strategie di Pricing"
    assert _clean_executive_title("Briefing: Analisi Dati") == "Analisi Dati"
    assert _clean_executive_title("Divergenza Macro e Accelerazione") == "Divergenza Macro e Accelerazione"


def test_html_xss_and_url_sanitization():
    from src.core.text_utils import clean_html_markdown, sanitize_email_header, sanitize_http_url

    assert "<script>" not in clean_html_markdown("**Alert:** <script>alert(1)</script>")
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in clean_html_markdown("**Alert:** <script>alert(1)</script>")
    assert sanitize_http_url("javascript:alert(1)") == ""
    assert sanitize_http_url("https://notion.so/abc-123") == "https://notion.so/abc-123"
    assert sanitize_email_header("Hello\r\nBcc: evil@example.com") == "Hello  Bcc: evil@example.com"


def test_daily_briefing_propagates_quota_exhausted_and_escapes_date(tmp_path: Path):
    from unittest.mock import MagicMock

    import pytest
    from config.settings import EnvSettings, GlobalRuntimeConfig, YamlConfig
    from src.adapters.gemini_client import QuotaExhaustedError
    from src.core.daily_briefing import DailyBriefingService
    from src.core.schemas import DomainBriefingEntry

    store = SQLiteStore(str(tmp_path / "briefing_quota.db"))
    store.record_processed(
        message_id="mid-q1",
        domain_id="macro",
        subject="Macro",
        headline="H",
        bullet_1="b1",
        bullet_2="b2",
        bullet_3="b3",
    )
    mock_gemini = MagicMock()
    mock_gemini.extract_structured_content.side_effect = QuotaExhaustedError("429 quota exceeded")

    svc = DailyBriefingService(
        global_config=GlobalRuntimeConfig(),
        env_settings=EnvSettings(),
        store=store,
        yaml_config=YamlConfig(),
        gemini_client=mock_gemini,
        notion_client=MagicMock(),
        email_notifier=MagicMock(),
    )

    with pytest.raises(QuotaExhaustedError):
        svc.generate_and_send()

    _, body_html = svc._render_email(
        date_str="<script>alert(1)</script>",
        data=DailyBriefingOutput(
            executive_title="Title\r\nInjected",
            macro_narrative="Narrative",
            domain_breakdowns=[DomainBriefingEntry(domain_name="Macro", key_takeaways=["k1"])],
            actionable_priority="Act",
        ),
        notion_page_id="page-123",
        language="it",
    )
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body_html
    assert "https://notion.so/page123" in body_html
    store.close()



