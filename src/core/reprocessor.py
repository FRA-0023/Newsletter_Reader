import logging
import time
from typing import Optional, List, Dict, Any
from config.settings import YamlConfig, EnvSettings
from src.core.ports import EmailSource, ContentExtractor, KnowledgeStore, StateStore
from src.adapters.imap_client import ImapClient
from src.adapters.gemini_client import GeminiClient, QuotaExhaustedError
from src.adapters.notion_client import NotionClientAdapter

logger = logging.getLogger(__name__)

DEFAULT_REPROCESSABLE_DOMAINS = ["world_population", "david_cohen", "tristan_burns"]


class NewsletterReprocessor:
    def __init__(
        self,
        yaml_config: YamlConfig,
        env_settings: EnvSettings,
        store: StateStore,
        imap_client: Optional[EmailSource] = None,
        gemini_client: Optional[ContentExtractor] = None,
        notion_client: Optional[KnowledgeStore] = None,
    ):
        self.config = yaml_config
        self.env = env_settings
        self.store = store

        self.imap_client: EmailSource = imap_client or ImapClient(
            username=self.env.GMAIL_USER,
            password=self.env.GMAIL_APP_PASSWORD,
            host=self.config.global_.imap_server,
            port=self.config.global_.imap_port,
        )
        self.gemini_client: Optional[ContentExtractor] = (
            gemini_client
            if gemini_client is not None
            else (GeminiClient(api_key=self.env.GEMINI_API_KEY) if self.env.GEMINI_API_KEY else None)
        )
        self.notion_client: Optional[KnowledgeStore] = (
            notion_client
            if notion_client is not None
            else (NotionClientAdapter(token=self.env.NOTION_TOKEN) if self.env.NOTION_TOKEN else None)
        )

    def _resolve_default_domains(self) -> List[str]:
        configured = [d.id for d in self.config.domains if d.ai.reprocessable]
        return configured if configured else list(DEFAULT_REPROCESSABLE_DOMAINS)

    def get_reprocessable_records(
        self,
        domain_id: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        default_domains = None if (domain_id and domain_id != "all") else self._resolve_default_domains()
        return self.store.get_reprocessable_records(
            domain_id=domain_id,
            default_domains=default_domains,
            limit=limit,
        )

    def update_record_in_db(
        self,
        message_id: str,
        headline: str,
        bullet_1: str,
        bullet_2: str,
        bullet_3: str,
        language: str = "en",
    ) -> None:
        self.store.update_reprocessed_record(
            message_id=message_id,
            headline=headline,
            bullet_1=bullet_1,
            bullet_2=bullet_2,
            bullet_3=bullet_3,
            language=language,
        )

    def reprocess_records(
        self,
        domain_id: Optional[str] = None,
        limit: Optional[int] = None,
        dry_run: bool = True,
        delay_seconds: float = 4.0,
    ) -> int:
        records = self.get_reprocessable_records(domain_id=domain_id, limit=limit)
        if not records:
            logger.info("No matching historical records found for reprocessing.")
            return 0

        if not self.gemini_client:
            logger.error("GEMINI_API_KEY is not configured. Cannot reprocess records.")
            return 0

        logger.info(f"Found {len(records)} record(s) to reprocess (dry_run={dry_run}).")
        domains_map = {d.id: d for d in self.config.domains}
        success_count = 0

        with self.imap_client as imap:
            for idx, record in enumerate(records):
                mid = record["message_id"]
                dom_id = record["domain_id"]
                notion_page_id = record["notion_page_id"]
                subject = record["subject"]
                dom_cfg = domains_map.get(dom_id)

                if not dom_cfg:
                    logger.warning(f"Domain config not found for '{dom_id}'. Skipping record {mid}.")
                    continue

                logger.info(f"[{idx + 1}/{len(records)}] Reprocessing '{subject}' (Domain: {dom_id}, Page: {notion_page_id})")

                raw_email = imap.fetch_by_message_id(
                    message_id=mid,
                    stop_string=dom_cfg.filter.stop_string,
                )
                if not raw_email or not raw_email.body:
                    logger.warning(f"Could not retrieve email body from IMAP for Message-ID: {mid}. Skipping.")
                    continue

                target_lang = dom_cfg.ai.language or "en"
                try:
                    extraction_result = self.gemini_client.extract_structured_content(
                        template_path=dom_cfg.ai.prompt_template,
                        subject=raw_email.subject,
                        body=raw_email.body,
                        schema_type=dom_cfg.ai.schema_type,
                        model_name=dom_cfg.ai.model,
                        max_retries=self.config.global_.max_retries,
                        language=target_lang,
                    )
                except QuotaExhaustedError as e:
                    logger.critical(f"Aborting reprocessing due to Gemini quota exhaustion: {e}")
                    raise
                except Exception as e:
                    logger.error(f"Gemini extraction failed for record '{subject}': {e}", exc_info=True)
                    continue

                digest = extraction_result.digest
                notion_data = extraction_result.notion_data

                logger.info(f"Extracted English headline: '{digest.headline}'")
                logger.debug(f"Bullet 1: {digest.bullet_1}")

                if dry_run:
                    logger.info(f"[DRY-RUN] Record {idx + 1} extracted successfully. Skipping Notion and SQLite updates.")
                    success_count += 1
                else:
                    notion_updated = False
                    if self.notion_client and notion_page_id:
                        try:
                            notion_updated = self.notion_client.update_page(
                                page_id=notion_page_id,
                                subject=raw_email.subject,
                                layout_type=dom_cfg.notion.layout_type,
                                notion_data=notion_data,
                                domain_id=dom_id,
                            )
                        except Exception as e:
                            logger.error(f"Failed to update Notion page {notion_page_id}: {e}", exc_info=True)

                    self.update_record_in_db(
                        message_id=mid,
                        headline=digest.headline,
                        bullet_1=digest.bullet_1,
                        bullet_2=digest.bullet_2,
                        bullet_3=digest.bullet_3,
                        language=target_lang,
                    )
                    logger.info(f"Updated SQLite record for '{mid}' (Notion synced: {notion_updated}).")
                    success_count += 1

                if idx < len(records) - 1 and delay_seconds > 0:
                    time.sleep(delay_seconds)

        logger.info(f"Reprocessing completed. Total records processed: {success_count}/{len(records)}.")
        return success_count
