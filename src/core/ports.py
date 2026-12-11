from datetime import datetime
from typing import Any, Dict, List, Optional, Protocol

from pydantic import BaseModel

from src.core.models import RawEmail
from src.core.schemas import DailyBriefingOutput


class EmailSource(Protocol):
    def __enter__(self) -> "EmailSource": ...
    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None: ...

    def fetch_unread(
        self,
        sender_filter: str,
        subject_filter: str = "",
        stop_string: Optional[str] = None,
        include_seen: bool = False,
        limit: Optional[int] = None,
    ) -> List[RawEmail]: ...

    def fetch_by_message_id(
        self, message_id: str, stop_string: Optional[str] = None
    ) -> Optional[RawEmail]: ...

    def mark_as_read(self, eid: str) -> None: ...


class ContentExtractor(Protocol):
    def extract_structured_content(
        self,
        template_path: str,
        subject: str,
        body: str,
        schema_type: str,
        model_name: str = "gemini-2.5-flash",
        max_retries: int = 3,
        language: str = "en",
    ) -> BaseModel: ...


class KnowledgeStore(Protocol):
    def save_page(
        self,
        database_id: str,
        subject: str,
        date_str: str,
        layout_type: str,
        notion_data: Any,
        domain_id: Optional[str] = None,
    ) -> str: ...

    def update_page(
        self,
        page_id: str,
        subject: str,
        layout_type: str,
        notion_data: Any,
        domain_id: Optional[str] = None,
    ) -> bool: ...

    def save_daily_briefing_page(
        self,
        database_id: str,
        date_str: str,
        data: DailyBriefingOutput,
        language: str = "en",
    ) -> str: ...


class Notifier(Protocol):
    def send_executive_digest(
        self,
        recipient: str,
        display_name: str,
        subject_prefix: str,
        digest: Any,
        date_str: str,
        notion_page_id: Optional[str] = None,
    ) -> bool: ...

    def send_daily_briefing(
        self,
        recipient: str,
        subject: str,
        body_text: str,
        body_html: Optional[str] = None,
    ) -> bool: ...


class StateStore(Protocol):
    def is_processed(self, message_id: str) -> bool: ...

    def record_processed(
        self,
        message_id: str,
        domain_id: str,
        subject: str,
        notion_page_id: Optional[str] = None,
        digest_sent: bool = False,
        headline: Optional[str] = None,
        bullet_1: Optional[str] = None,
        bullet_2: Optional[str] = None,
        bullet_3: Optional[str] = None,
        language: Optional[str] = None,
    ) -> None: ...

    def get_records_by_date(self, target_date: Optional[str] = None) -> List[Dict[str, Any]]: ...

    def record_daily_briefing(
        self,
        date_str: str,
        executive_title: str,
        macro_narrative: str,
        actionable_priority: str,
        domain_count: int,
        raw_json: str,
        notion_page_id: Optional[str] = None,
    ) -> None: ...

    def get_daily_briefing(self, date_str: str) -> Optional[Dict[str, Any]]: ...

    def record_job_execution(
        self,
        job_id: str,
        status: str = "success",
        error_message: Optional[str] = None,
        run_at: Optional[datetime] = None,
    ) -> None: ...

    def get_last_job_execution(self, job_id: str) -> Optional[Dict[str, Any]]: ...

    def get_reprocessable_records(
        self,
        domain_id: Optional[str] = None,
        default_domains: Optional[List[str]] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]: ...

    def update_reprocessed_record(
        self,
        message_id: str,
        headline: str,
        bullet_1: str,
        bullet_2: str,
        bullet_3: str,
        language: str = "en",
    ) -> None: ...
