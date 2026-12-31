import concurrent.futures
import email.utils
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, cast

from notion_client import Client
from src.core.schemas import (
    BusinessFrameworkPayload,
    DailyBriefingOutput,
    JournalisticEditorialPayload,
    QuantitativeMetricsPayload,
)
from src.core.text_utils import normalize_http_url

logger = logging.getLogger(__name__)


class NotionClientAdapter:
    def __init__(self, token: str):
        if not token:
            raise ValueError("NOTION_TOKEN must be provided.")
        self.client = Client(auth=token)
        self._schema_cache: Dict[str, tuple[str, Optional[str], Dict[str, Any]]] = {}

    def _resolve_db_schema(self, database_id: str) -> tuple[str, Optional[str], Dict[str, Any]]:
        """
        Resolves the title property name and date property name for a Notion database.
        Returns (title_prop_name, date_prop_name).
        Caches results per database_id to avoid redundant network calls.
        """
        # Cache schema as (title_prop, date_prop, props)
        if database_id in self._schema_cache:
            return self._schema_cache[database_id]

        title_prop = "Name"
        date_prop: Optional[str] = "Received"
        props: Dict[str, Any] = {}
        retrieved_ok = False

        try:
            db = cast(Dict[str, Any], self.client.databases.retrieve(database_id=database_id))
            props = db.get("properties") or {}
            if not props:
                ds = db.get("data_sources", [])
                if ds:
                    ds_data = cast(Dict[str, Any], self.client.request(path=f"data_sources/{ds[0]['id']}", method="GET"))
                    props = ds_data.get("properties", {})

            if props:
                found_title = next(
                    (k for k, v in props.items() if isinstance(v, dict) and v.get("type") == "title"),
                    None,
                )
                if found_title:
                    title_prop = found_title
                found_date = next(
                    (k for k, v in props.items() if isinstance(v, dict) and v.get("type") == "date"),
                    None,
                )
                date_prop = found_date
            retrieved_ok = True
        except Exception as e:
            logger.warning(
                f"Could not inspect schema for database {database_id}: {e}. Falling back to default properties."
            )

        # Skip caching on transient retrieval errors so a single timeout does not poison future writes.
        if retrieved_ok:
            self._schema_cache[database_id] = (title_prop, date_prop, props or {})
        return title_prop, date_prop, props or {}

    def _build_page_content(
        self,
        subject: str,
        layout_type: str,
        notion_data: Any,
        domain_id: Optional[str] = None,
    ) -> tuple[str, List[Dict[str, Any]]]:
        """Builds Notion page title and block list from the domain layout type."""
        if layout_type == "bullet_metrics":
            page_title, blocks = self._build_bullet_metrics(subject, notion_data)
        elif layout_type == "editorial_sections":
            page_title, blocks = self._build_editorial_sections(subject, notion_data)
        elif layout_type == "framework_table":
            page_title, blocks = self._build_framework_table(subject, notion_data)
        else:
            raise ValueError(f"Unknown Notion layout_type: {layout_type}")

        return page_title, blocks

    def _append_remaining_blocks(self, page_id: str, blocks: List[Dict[str, Any]]) -> None:
        """Appends blocks beyond Notion's 100-block limit on pages.create."""
        if not page_id or len(blocks) <= 100:
            return
        for chunk_idx in range(100, len(blocks), 100):
            chunk = blocks[chunk_idx : chunk_idx + 100]
            self.client.blocks.children.append(block_id=page_id, children=chunk)

    def save_page(
        self,
        database_id: str,
        subject: str,
        date_str: str,
        layout_type: str,
        notion_data: Any,
        domain_id: Optional[str] = None,
    ) -> str:
        if not database_id:
            raise ValueError("Database ID must not be empty.")

        iso_date = self._parse_date_to_iso(date_str)
        page_title, blocks = self._build_page_content(
            subject=subject,
            layout_type=layout_type,
            notion_data=notion_data,
            domain_id=domain_id,
        )

        title_prop, date_prop, db_props = self._resolve_db_schema(database_id)
        properties: Dict[str, Any] = {
            title_prop: {
                "title": [{"text": {"content": page_title[:100]}}]
            }
        }
        if date_prop:
            properties[date_prop] = {
                "date": {"start": iso_date}
            }

        # Match optional 'Format' status against display_name or domain_id when present in schema.
        if "Format" in db_props and db_props["Format"].get("type") == "status" and domain_id:
            fmt_options = [o.get("name") for o in db_props["Format"].get("status", {}).get("options", [])]
            normalized = domain_id.replace("_", " ").lower()
            matched_fmt = next(
                (opt for opt in fmt_options if isinstance(opt, str) and opt.lower() == normalized),
                None,
            )
            if matched_fmt:
                properties["Format"] = {"status": {"name": matched_fmt}}

        # 2. Colonna 'Content' (select): assegna la categoria estratta (es. 'Mentality', 'Sales', 'Strategy')
        if "Content" in db_props and db_props["Content"].get("type") == "select":
            category = getattr(notion_data, "category", None)
            if isinstance(category, str) and category:
                valid_opts = [
                    opt
                    for o in db_props["Content"].get("select", {}).get("options", [])
                    if isinstance(opt := o.get("name"), str)
                ]
                matched_opt = next((opt for opt in valid_opts if opt.lower() == category.lower()), None)
                if matched_opt:
                    properties["Content"] = {"select": {"name": matched_opt}}
                elif valid_opts:
                    logger.warning(f"Category '{category}' non tra le opzioni valide {valid_opts}. Fallback su '{valid_opts[0]}'.")
                    properties["Content"] = {"select": {"name": valid_opts[0]}}

        logger.info(f"Creating Notion page in DB {database_id[:8]}... with {len(blocks)} blocks (props: {list(properties.keys())})")

        response = self.client.pages.create(
            parent={"database_id": database_id},
            properties=properties,
            children=blocks[:100],  # Notion accepts up to 100 children in create
        )

        page_id = cast(Dict[str, Any], response).get("id", "")
        self._append_remaining_blocks(page_id, blocks)
        logger.info(f"Notion page created successfully. ID: {page_id}")
        return page_id

    def update_page(
        self,
        page_id: str,
        subject: str,
        layout_type: str,
        notion_data: Any,
        domain_id: Optional[str] = None,
    ) -> bool:
        """
        Updates the content and title of an existing Notion page in-place.
        Deletes existing child blocks and appends new blocks to ensure clean layout
        without duplicating content or altering original page creation date/URL.
        """
        if not page_id:
            raise ValueError("Page ID must not be empty.")

        page_title, blocks = self._build_page_content(
            subject=subject,
            layout_type=layout_type,
            notion_data=notion_data,
            domain_id=domain_id,
        )

        try:
            page = cast(Dict[str, Any], self.client.pages.retrieve(page_id=page_id))
        except Exception as e:
            logger.error(f"Failed to retrieve Notion page {page_id}: {e}")
            return False

        props = page.get("properties", {})
        title_prop = next(
            (k for k, v in props.items() if isinstance(v, dict) and v.get("type") == "title"),
            "Name",
        )

        update_props: Dict[str, Any] = {
            title_prop: {
                "title": [{"text": {"content": page_title[:100]}}]
            }
        }

        if "Content" in props and props["Content"].get("type") == "select":
            category = getattr(notion_data, "category", None)
            if isinstance(category, str) and category:
                valid_opts = [
                    opt
                    for o in props["Content"].get("select", {}).get("options", [])
                    if isinstance(opt := o.get("name"), str)
                ]
                matched_opt = next((opt for opt in valid_opts if opt.lower() == category.lower()), None)
                if matched_opt:
                    update_props["Content"] = {"select": {"name": matched_opt}}

        try:
            self.client.pages.update(page_id=page_id, properties=update_props)
        except Exception as e:
            logger.error(f"Failed to update title for Notion page {page_id}: {e}")
            return False

        existing_children: List[Dict[str, Any]] = []
        cursor = None
        while True:
            res = cast(Dict[str, Any], self.client.blocks.children.list(block_id=page_id, start_cursor=cursor))
            existing_children.extend(res.get("results", []))
            if not res.get("has_more"):
                break
            cursor = res.get("next_cursor")

        def _delete_single_block(child_id: str) -> None:
            try:
                self.client.blocks.delete(block_id=child_id)
            except Exception as exc:
                logger.warning(f"Could not delete block {child_id} in page {page_id}: {exc}")

        if existing_children:
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
                list(executor.map(_delete_single_block, [c["id"] for c in existing_children]))

        for chunk_idx in range(0, len(blocks), 100):
            chunk = blocks[chunk_idx : chunk_idx + 100]
            self.client.blocks.children.append(block_id=page_id, children=chunk)

        logger.info(f"Notion page {page_id} updated successfully ({len(blocks)} blocks replaced).")
        return True

    def _parse_date_to_iso(self, date_str: str) -> str:
        try:
            parsed = email.utils.parsedate_to_datetime(date_str)
            return parsed.strftime("%Y-%m-%d")
        except Exception:
            return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _build_bullet_metrics(
        self, fallback_title: str, data: QuantitativeMetricsPayload
    ) -> tuple[str, List[Dict[str, Any]]]:
        title = f"{data.macro_topic}: {fallback_title}"
        blocks: List[Dict[str, Any]] = [
            {
                "object": "block",
                "type": "heading_2",
                "heading_2": {
                    "rich_text": [{"type": "text", "text": {"content": data.macro_topic[:2000]}}]
                },
            }
        ]

        for pt in data.data_points:
            blocks.append(
                {
                    "object": "block",
                    "type": "bulleted_list_item",
                    "bulleted_list_item": {
                        "rich_text": [{"type": "text", "text": {"content": pt[:2000]}}]
                    },
                }
            )

        return title, blocks

    def _build_editorial_sections(
        self, fallback_title: str, data: JournalisticEditorialPayload
    ) -> tuple[str, List[Dict[str, Any]]]:
        title = data.headline or fallback_title
        blocks: List[Dict[str, Any]] = []

        sections = [
            data.section_whale,
            data.section_focus,
            data.section_technical,
        ]

        for sec in sections:
            blocks.append(
                {
                    "object": "block",
                    "type": "heading_2",
                    "heading_2": {
                        "rich_text": [{"type": "text", "text": {"content": sec.title[:2000]}}]
                    },
                }
            )
            for line in sec.body_lines:
                blocks.append(
                    {
                        "object": "block",
                        "type": "paragraph",
                        "paragraph": {
                            "rich_text": [{"type": "text", "text": {"content": line[:2000]}}]
                        },
                    }
                )

        # Bottom line
        if data.bottom_line:
            blocks.append(
                {
                    "object": "block",
                    "type": "heading_3",
                    "heading_3": {
                        "rich_text": [{"type": "text", "text": {"content": "🎯 Bottom Line"}}]
                    },
                }
            )
            for bl_line in data.bottom_line:
                blocks.append(
                    {
                        "object": "block",
                        "type": "callout",
                        "callout": {
                            "icon": {"emoji": "📌"},
                            "rich_text": [{"type": "text", "text": {"content": bl_line[:2000]}}],
                        },
                    }
                )

        return title, blocks

    def _build_framework_table(
        self, fallback_title: str, data: BusinessFrameworkPayload
    ) -> tuple[str, List[Dict[str, Any]]]:
        title = data.punchy_title or fallback_title
        blocks: List[Dict[str, Any]] = []

        if data.intro:
            blocks.append(
                {
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [{"type": "text", "text": {"content": data.intro[:2000]}}]
                    },
                }
            )

        # Core Principle
        blocks.append(
            {
                "object": "block",
                "type": "heading_3",
                "heading_3": {
                    "rich_text": [{"type": "text", "text": {"content": "💡 The Core Principle"}}]
                },
            }
        )
        blocks.append(
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [{"type": "text", "text": {"content": data.core_principle[:2000]}}]
                },
            }
        )

        # Framework Steps
        if data.framework_steps:
            blocks.append(
                {
                    "object": "block",
                    "type": "heading_3",
                    "heading_3": {
                        "rich_text": [{"type": "text", "text": {"content": "🛠️ The Framework / Method"}}]
                    },
                }
            )
            for step in data.framework_steps:
                blocks.append(
                    {
                        "object": "block",
                        "type": "bulleted_list_item",
                        "bulleted_list_item": {
                            "rich_text": [{"type": "text", "text": {"content": step[:2000]}}]
                        },
                    }
                )

        # Strategy Table
        if data.strategy_table:
            blocks.append(
                {
                    "object": "block",
                    "type": "heading_3",
                    "heading_3": {
                        "rich_text": [{"type": "text", "text": {"content": "📊 Strategy & Application"}}]
                    },
                }
            )
            # Create table block
            table_rows = [
                {
                    "type": "table_row",
                    "table_row": {
                        "cells": [
                            [{"type": "text", "text": {"content": "Scenario"}}],
                            [{"type": "text", "text": {"content": "Strategic Move"}}],
                        ]
                    },
                }
            ]
            for row in data.strategy_table:
                table_rows.append(
                    {
                        "type": "table_row",
                        "table_row": {
                            "cells": [
                                [{"type": "text", "text": {"content": row.scenario[:1000]}}],
                                [{"type": "text", "text": {"content": row.strategic_move[:1000]}}],
                            ]
                        },
                    }
                )
            blocks.append(
                {
                    "object": "block",
                    "type": "table",
                    "table": {
                        "table_width": 2,
                        "has_column_header": True,
                        "has_row_header": False,
                        "children": table_rows[:90],
                    },
                }
            )

        # Case Lesson
        if data.case_lesson:
            blocks.append(
                {
                    "object": "block",
                    "type": "heading_3",
                    "heading_3": {
                        "rich_text": [{"type": "text", "text": {"content": "🧠 The Lesson"}}]
                    },
                }
            )
            blocks.append(
                {
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [{"type": "text", "text": {"content": data.case_lesson[:2000]}}]
                    },
                }
            )

        # Bottom Line
        if data.bottom_line:
            blocks.append(
                {
                    "object": "block",
                    "type": "callout",
                    "callout": {
                        "icon": {"emoji": "🎯"},
                        "rich_text": [{"type": "text", "text": {"content": data.bottom_line[:2000]}}],
                    },
                }
            )

        return title, blocks

    def save_daily_briefing_page(
        self,
        database_id: str,
        date_str: str,
        data: DailyBriefingOutput,
        language: str = "en",
    ) -> str:
        """
        Creates a consolidated executive briefing page in the user's dedicated Daily Briefings Notion database.

        Trade-off: Rather than flattening the daily summary into raw text, we generate structured Notion blocks
        (overview callout, thematic domain headings, key takeaway bullets, and direct back-links to each
        underlying newsletter page). This elevates Notion into an interactive executive knowledge repository.
        """
        if not database_id:
            raise ValueError("Database ID must not be empty.")

        iso_date = self._parse_date_to_iso(date_str)
        is_it = language.lower() == "it"

        blocks: List[Dict[str, Any]] = []

        # 1. Macro Overview Callout Block
        # ARCHITETTURA: Allineiamo la nomenclatura del blocco callout di Notion a 'Radar Esecutivo',
        # rispecchiando l'eliminazione delle narrazioni olistiche artificiali.
        overview_title = "Radar Esecutivo: " if is_it else "Executive Radar: "
        blocks.append(
            {
                "object": "block",
                "type": "callout",
                "callout": {
                    "icon": {"emoji": "☕"},
                    "color": "blue_background",
                    "rich_text": [
                        {"type": "text", "text": {"content": overview_title, "annotations": {"bold": True}}},
                        {"type": "text", "text": {"content": data.macro_narrative[:1800]}},
                    ],
                },
            }
        )

        # 2. Section Heading
        section_heading = "I Punti Salienti di Oggi" if is_it else "Today's Intelligence Breakdown"
        blocks.append(
            {
                "object": "block",
                "type": "heading_2",
                "heading_2": {
                    "rich_text": [{"type": "text", "text": {"content": section_heading}}],
                },
            }
        )

        # 3. Domain Cards
        for d in data.domain_breakdowns:
            blocks.append(
                {
                    "object": "block",
                    "type": "heading_3",
                    "heading_3": {
                        "rich_text": [{"type": "text", "text": {"content": d.domain_name}}],
                    },
                }
            )
            if d.core_thesis:
                blocks.append(
                    {
                        "object": "block",
                        "type": "paragraph",
                        "paragraph": {
                            "rich_text": [
                                {"type": "text", "text": {"content": d.core_thesis[:2000], "annotations": {"italic": True}}}
                            ],
                        },
                    }
                )
            for bullet in d.key_takeaways:
                blocks.append(
                    {
                        "object": "block",
                        "type": "bulleted_list_item",
                        "bulleted_list_item": {
                            "rich_text": [{"type": "text", "text": {"content": bullet[:2000]}}],
                        },
                    }
                )
            safe_notion_url = normalize_http_url(d.notion_url) if d.notion_url else ""
            if safe_notion_url:
                link_text = "🔗 Apri approfondimento completo su Notion" if is_it else "🔗 Open full deep-dive note in Notion"
                blocks.append(
                    {
                        "object": "block",
                        "type": "paragraph",
                        "paragraph": {
                            "rich_text": [
                                {
                                    "type": "text",
                                    "text": {"content": link_text, "link": {"url": safe_notion_url}},
                                }
                            ],
                        },
                    }
                )

        # 4. Actionable Priority Callout
        priority_label = "🎯 Spunto per Domani: " if is_it else "🎯 Actionable Priority for Tomorrow: "
        blocks.append(
            {
                "object": "block",
                "type": "callout",
                "callout": {
                    "icon": {"emoji": "🎯"},
                    "color": "green_background",
                    "rich_text": [
                        {"type": "text", "text": {"content": priority_label, "annotations": {"bold": True}}},
                        {"type": "text", "text": {"content": data.actionable_priority[:1800]}},
                    ],
                },
            }
        )

        logger.info(f"Creating Notion Daily Briefing page in DB {database_id[:8]}... with {len(blocks)} blocks")

        title_prop, date_prop, _ = self._resolve_db_schema(database_id)
        properties: Dict[str, Any] = {
            title_prop: {
                "title": [{"text": {"content": data.executive_title[:100]}}]
            }
        }
        if date_prop:
            properties[date_prop] = {
                "date": {"start": iso_date}
            }

        response = self.client.pages.create(
            parent={"database_id": database_id},
            properties=properties,
            children=blocks[:100],
        )

        page_id = cast(Dict[str, Any], response).get("id", "")
        self._append_remaining_blocks(page_id, blocks)
        logger.info(f"Notion Daily Briefing page successfully created with ID: {page_id}")
        return page_id
