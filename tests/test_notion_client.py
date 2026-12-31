from unittest.mock import MagicMock, patch

from src.adapters.notion_client import NotionClientAdapter
from src.core.schemas import DailyBriefingOutput, DomainBriefingEntry, QuantitativeMetricsPayload


def test_save_daily_briefing_page_handles_none_core_thesis_and_schema_unpacking():
    with patch("src.adapters.notion_client.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.databases.retrieve.return_value = {
            "properties": {
                "Title": {"type": "title"},
                "Date": {"type": "date"},
            }
        }
        mock_client.pages.create.return_value = {"id": "briefing-page-123"}
        mock_client_cls.return_value = mock_client

        adapter = NotionClientAdapter(token="secret-token")
        data = DailyBriefingOutput(
            executive_title="Sintesi Mercati",
            macro_narrative="Panoramica sintetica.",
            domain_breakdowns=[
                DomainBriefingEntry(
                    domain_name="Crypto",
                    core_thesis=None,
                    key_takeaways=["Punto 1", "Punto 2", "Punto 3"],
                    notion_url="https://notion.so/page1",
                )
            ],
            actionable_priority="Verificare i flussi.",
        )

        page_id = adapter.save_daily_briefing_page(
            database_id="db-12345678",
            date_str="2026-12-11",
            data=data,
            language="it",
        )

        assert page_id == "briefing-page-123"
        mock_client.pages.create.assert_called_once()


def test_save_page_appends_blocks_beyond_100():
    with patch("src.adapters.notion_client.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.databases.retrieve.return_value = {
            "properties": {"Name": {"type": "title"}}
        }
        mock_client.pages.create.return_value = {"id": "page-105"}
        mock_client_cls.return_value = mock_client

        adapter = NotionClientAdapter(token="secret-token")
        payload = QuantitativeMetricsPayload(
            macro_topic="Macro",
            data_points=[f"Point {i}" for i in range(105)],
        )

        page_id = adapter.save_page(
            database_id="db-12345678",
            subject="Many Points",
            date_str="Fri, 11 Dec 2026 10:00:00 +0000",
            layout_type="bullet_metrics",
            notion_data=payload,
        )

        assert page_id == "page-105"
        assert len(mock_client.pages.create.call_args[1]["children"]) == 100
        mock_client.blocks.children.append.assert_called_once()
        assert len(mock_client.blocks.children.append.call_args[1]["children"]) == 6


def test_save_daily_briefing_page_filters_invalid_notion_urls():
    with patch("src.adapters.notion_client.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.databases.retrieve.return_value = {
            "properties": {"Title": {"type": "title"}, "Date": {"type": "date"}}
        }
        mock_client.pages.create.return_value = {"id": "briefing-page-456"}
        mock_client_cls.return_value = mock_client

        adapter = NotionClientAdapter(token="secret-token")
        data = DailyBriefingOutput(
            executive_title="Sintesi",
            macro_narrative="Panoramica.",
            domain_breakdowns=[
                DomainBriefingEntry(
                    domain_name="Missing Notion",
                    key_takeaways=["Punto 1"],
                    notion_url="N/A",
                ),
                DomainBriefingEntry(
                    domain_name="Unsafe Link",
                    key_takeaways=["Punto 2"],
                    notion_url="javascript:alert(1)",
                ),
                DomainBriefingEntry(
                    domain_name="Valid Link",
                    key_takeaways=["Punto 3"],
                    notion_url="  https://notion.so/valid123  ",
                ),
            ],
            actionable_priority="Azione.",
        )

        adapter.save_daily_briefing_page(
            database_id="db-12345678",
            date_str="2026-12-11",
            data=data,
            language="it",
        )

        children = mock_client.pages.create.call_args[1]["children"]
        linked_urls = [
            rt["text"]["link"]["url"]
            for block in children
            if block.get("type") == "paragraph"
            for rt in block["paragraph"]["rich_text"]
            if rt.get("text", {}).get("link")
        ]
        assert linked_urls == ["https://notion.so/valid123"]


def test_resolve_db_schema_does_not_cache_transient_failure():
    with patch("src.adapters.notion_client.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.databases.retrieve.side_effect = [
            TimeoutError("transient timeout"),
            {"properties": {"CustomTitle": {"type": "title"}, "Published": {"type": "date"}}},
        ]
        mock_client.pages.create.return_value = {"id": "page-1"}
        mock_client_cls.return_value = mock_client

        adapter = NotionClientAdapter(token="secret-token")
        payload = QuantitativeMetricsPayload(macro_topic="Macro", data_points=["P1"])

        adapter.save_page("db-retry-test", "Subj 1", "Fri, 11 Dec 2026 10:00:00 +0000", "bullet_metrics", payload)
        first_props = mock_client.pages.create.call_args[1]["properties"]
        assert "Name" in first_props

        adapter.save_page("db-retry-test", "Subj 2", "Fri, 11 Dec 2026 10:00:00 +0000", "bullet_metrics", payload)
        second_props = mock_client.pages.create.call_args[1]["properties"]
        assert "CustomTitle" in second_props
        assert "Published" in second_props


def test_save_page_ignores_none_select_option_names():
    from src.core.schemas import BusinessFrameworkPayload, FrameworkTableEntry

    with patch("src.adapters.notion_client.Client") as mock_client_cls:
        mock_client = MagicMock()
        mock_client.databases.retrieve.return_value = {
            "properties": {
                "Name": {"type": "title"},
                "Content": {
                    "type": "select",
                    "select": {"options": [{"name": None}, {"name": "Strategy"}]},
                },
            }
        }
        mock_client.pages.create.return_value = {"id": "page-none-opt"}
        mock_client_cls.return_value = mock_client

        adapter = NotionClientAdapter(token="secret-token")
        payload = BusinessFrameworkPayload(
            category="Strategy",
            punchy_title="Title",
            intro="Intro",
            core_principle="Principle",
            framework_steps=["Step 1"],
            strategy_table=[FrameworkTableEntry(scenario="S", strategic_move="M")],
            case_lesson="Lesson",
            bottom_line="Bottom",
        )
        page_id = adapter.save_page("db-opt", "Subj", "Fri, 11 Dec 2026 10:00:00 +0000", "framework_table", payload)
        assert page_id == "page-none-opt"
        assert mock_client.pages.create.call_args[1]["properties"]["Content"] == {"select": {"name": "Strategy"}}
