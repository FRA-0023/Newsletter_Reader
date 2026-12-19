import logging
import time
from typing import Any, Optional

from config.settings import (
    DomainConfig,
    EnvSettings,
    GlobalRuntimeConfig,
    resolve_language,
    resolve_notion_db_id,
)
from src.adapters.email_notifier import EmailNotifier
from src.adapters.gemini_client import GeminiClient, QuotaExhaustedError
from src.adapters.imap_client import ImapClient
from src.adapters.notion_client import NotionClientAdapter
from src.core.ports import ContentExtractor, EmailSource, KnowledgeStore, Notifier, StateStore

logger = logging.getLogger(__name__)


class NewsletterEngine:
    def __init__(
        self,
        global_config: GlobalRuntimeConfig,
        env_settings: EnvSettings,
        store: StateStore,
        imap_client: Optional[EmailSource] = None,
        gemini_client: Optional[ContentExtractor] = None,
        notion_client: Optional[KnowledgeStore] = None,
        email_notifier: Optional[Notifier] = None,
    ):
        self.global_config = global_config
        self.env = env_settings
        self.store = store

        self.imap_client: EmailSource = imap_client or ImapClient(
            username=self.env.GMAIL_USER,
            password=self.env.GMAIL_APP_PASSWORD,
            host=self.global_config.imap_server,
            port=self.global_config.imap_port,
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
        self.email_notifier: Notifier = email_notifier or EmailNotifier(
            username=self.env.GMAIL_USER,
            password=self.env.GMAIL_APP_PASSWORD,
            smtp_server=self.global_config.smtp_server,
            smtp_port=self.global_config.smtp_port,
        )

    def process_domain(
        self,
        domain: DomainConfig,
        dry_run: bool = False,
        include_seen: bool = False,
        limit: Optional[int] = None,
    ) -> int:
        logger.info(f"=== Starting processing for domain: [{domain.id}] '{domain.display_name}' ===")

        if not domain.enabled:
            logger.info(f"Domain '{domain.id}' is disabled in configuration. Skipping.")
            return 0

        db_id = resolve_notion_db_id(self.env, domain)

        if not db_id and not dry_run:
            logger.error(
                f"Missing Notion database ID for domain '{domain.id}'. Check {domain.notion.database_env_key} in .env or domains.yaml."
            )
            return 0

        processed_count = 0

        with self.imap_client as imap:
            emails = imap.fetch_unread(
                sender_filter=domain.filter.sender,
                subject_filter=domain.filter.subject_contains,
                stop_string=domain.filter.stop_string,
                include_seen=include_seen,
                limit=limit,
            )

            if not emails:
                logger.info(f"No emails found matching criteria for domain '{domain.id}'.")
                return 0

            logger.info(f"Discovered {len(emails)} email(s) for domain '{domain.id}'.")

            for i, email_item in enumerate(emails):
                mid = email_item.message_id
                if self.store.is_processed(mid):
                    logger.info(f"Skipping already processed email [MID: {mid}] Subject: '{email_item.subject}'")
                    # ARCHITETTURA / IDEMPOTENZA: Se il messaggio è già stato elaborato e salvato in SQLite
                    # ma è rimasto \Unseen sul server IMAP (es. interruzione di rete o disconnessione socket
                    # prima del flag), impostiamo il flag \Seen. Questo evita che ad ogni ciclo orario di cron
                    # il client IMAP continui a riscaricare e processare l'header di una mail già archiviata.
                    if not dry_run and not include_seen:
                        try:
                            imap.mark_as_read(email_item.eid)
                        except Exception as e:
                            logger.warning(f"Could not sync \\Seen flag for already-processed email {email_item.eid}: {e}")
                    continue

                logger.info(f"Processing ({i + 1}/{len(emails)}): '{email_item.subject}'")

                if not self.gemini_client:
                    logger.error("GEMINI_API_KEY is not configured.")
                    break

                # ARCHITETTURA: Risoluzione della lingua con gerarchia a cascata:
                # domain.ai.language (override specifico) > LANGUAGE (.env) > global.language (domains.yaml)
                target_lang = resolve_language(
                    self.env.LANGUAGE,
                    getattr(self.global_config, "language", "original"),
                    domain.ai.language,
                )
                try:
                    extraction_result = self.gemini_client.extract_structured_content(
                        template_path=domain.ai.prompt_template,
                        subject=email_item.subject,
                        body=email_item.body,
                        schema_type=domain.ai.schema_type,
                        model_name=domain.ai.model,
                        max_retries=self.global_config.max_retries,
                        language=target_lang,
                    )
                except QuotaExhaustedError as e:
                    logger.critical(f"Aborting domain processing due to Gemini quota exhaustion: {e}")
                    raise
                except Exception as e:
                    logger.error(f"Gemini synthesis failed for '{email_item.subject}': {e}", exc_info=True)
                    continue

                payload: Any = extraction_result
                digest = payload.digest
                notion_data = payload.notion_data

                if dry_run:
                    logger.info("[DRY-RUN] Extraction succeeded:")
                    logger.info(f"  Headline: {digest.headline}")
                    logger.info(f"  Bullet 1: {digest.bullet_1}")
                    logger.info(f"  Bullet 2: {digest.bullet_2}")
                    logger.info(f"  Bullet 3: {digest.bullet_3}")
                    logger.info(f"  Notion Data: {notion_data}")
                    processed_count += 1
                    continue

                # 1. Save to Notion
                notion_page_id = None
                try:
                    if self.notion_client and db_id:
                        notion_page_id = self.notion_client.save_page(
                            database_id=db_id,
                            subject=email_item.subject,
                            date_str=email_item.date_str,
                            layout_type=domain.notion.layout_type,
                            notion_data=notion_data,
                            domain_id=domain.id,
                        )
                except Exception as e:
                    logger.error(f"Notion save failed for '{email_item.subject}': {e}", exc_info=True)
                    continue

                # 2. Push Email Digest (3-Bullet Executive Memo)
                digest_sent = False
                if domain.digest.enabled:
                    raw_recipient = domain.digest.recipient or self.env.DIGEST_RECIPIENT or self.env.GMAIL_USER
                    recipient = self.env.GMAIL_USER if raw_recipient in ("your_email@gmail.com", "your_email@example.com", "") else raw_recipient
                    digest_sent = self.email_notifier.send_executive_digest(
                        recipient=recipient,
                        display_name=domain.display_name,
                        subject_prefix=domain.digest.subject_prefix,
                        digest=digest,
                        date_str=email_item.date_str,
                        notion_page_id=notion_page_id,
                    )

                # 3. Commit persistent state & flag on mail server
                self.store.record_processed(
                    message_id=mid,
                    domain_id=domain.id,
                    subject=email_item.subject,
                    notion_page_id=notion_page_id,
                    digest_sent=digest_sent,
                    headline=digest.headline,
                    bullet_1=digest.bullet_1,
                    bullet_2=digest.bullet_2,
                    bullet_3=digest.bullet_3,
                    language=target_lang,
                )

                try:
                    imap.mark_as_read(email_item.eid)
                except Exception as e:
                    logger.warning(f"Failed to flag email {email_item.eid} as read on IMAP: {e}")

                processed_count += 1
                logger.info(f"Successfully finished processing for '{email_item.subject}'.")

                if i < len(emails) - 1 and self.global_config.inter_email_delay_seconds > 0:
                    time.sleep(self.global_config.inter_email_delay_seconds)

        return processed_count
