import email
import email.message
import email.utils
import imaplib
import logging
import re
from email.header import decode_header
from typing import List, Optional

import html2text
from src.core.models import RawEmail

logger = logging.getLogger(__name__)


class ImapClient:
    def __init__(
        self,
        username: str,
        password: str,
        host: str = "imap.gmail.com",
        port: int = 993,
        timeout: float = 30.0,
    ):
        self.username = username
        self.password = password
        self.host = host
        self.port = port
        self.timeout = timeout
        self.mail: Optional[imaplib.IMAP4_SSL] = None
        self._h2t = html2text.HTML2Text()
        self._h2t.ignore_links = True
        self._h2t.ignore_images = True
        self._h2t.body_width = 0

    @staticmethod
    def _sanitize_search_term(value: str) -> str:
        """Strips quotes, backslashes, and line breaks so untrusted values cannot break IMAP SEARCH syntax."""
        return value.replace("\\", "").replace('"', "").replace("\r", "").replace("\n", "").strip()

    def __enter__(self) -> "ImapClient":
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.disconnect()

    def connect(self) -> None:
        logger.info(f"Connecting to IMAP {self.host}:{self.port} as {self.username}...")
        self.mail = imaplib.IMAP4_SSL(self.host, self.port, timeout=self.timeout)
        try:
            self.mail.login(self.username, self.password)
            self.mail.select("inbox")
        except Exception:
            self.disconnect()
            raise
        logger.info("IMAP connected successfully and inbox selected.")

    def disconnect(self) -> None:
        if self.mail:
            try:
                self.mail.close()
            except Exception:
                pass
            try:
                self.mail.logout()
            except Exception:
                pass
            self.mail = None
            logger.debug("IMAP session closed.")

    def fetch_unread(
        self,
        sender_filter: str,
        subject_filter: str = "",
        stop_string: Optional[str] = None,
        include_seen: bool = False,
        limit: Optional[int] = None,
    ) -> List[RawEmail]:
        if not self.mail:
            raise RuntimeError("IMAP client is not connected.")

        safe_sender = self._sanitize_search_term(sender_filter)
        search_criteria = f'(FROM "{safe_sender}")' if include_seen else f'(UNSEEN FROM "{safe_sender}")'
        logger.info(f"Searching IMAP inbox with criteria: {search_criteria}")
        # Use UIDs rather than volatile sequence numbers so identifiers remain valid across reconnects
        status, data = self.mail.uid("search", None, search_criteria)  # type: ignore[arg-type]

        if status != "OK" or not data or not data[0]:
            logger.info("No matching emails found.")
            return []

        email_ids = data[0].split()
        if limit and limit > 0:
            email_ids = email_ids[-limit:]

        logger.info(f"Found {len(email_ids)} email(s) for sender: {sender_filter}")
        eids = [eid_bytes.decode("utf-8") for eid_bytes in email_ids]
        results: List[RawEmail] = []

        if len(eids) == 1:
            status, msg_data = self.mail.uid("fetch", eids[0], "(BODY.PEEK[])")
            if status != "OK" or not msg_data or not isinstance(msg_data[0], tuple) or len(msg_data[0]) < 2:
                return []
            parsed = self._parse_raw_email(
                eids[0],
                msg_data[0][1],
                subject_filter=subject_filter,
                stop_string=stop_string,
            )
            return [parsed] if parsed else []

        # Batch-fetch all matching UIDs in one IMAP round-trip to avoid N sequential TLS waits.
        status, msg_data = self.mail.uid("fetch", ",".join(eids), "(BODY.PEEK[])")
        if status != "OK" or not msg_data:
            return []

        positional_idx = 0
        for item in msg_data:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            header_bytes, raw_email = item[0], item[1]
            uid_match = re.search(rb"\bUID\s+(\d+)\b", header_bytes) if isinstance(header_bytes, bytes) else None
            eid = uid_match.group(1).decode("utf-8") if uid_match else eids[min(positional_idx, len(eids) - 1)]
            positional_idx += 1
            parsed = self._parse_raw_email(
                eid,
                raw_email,
                subject_filter=subject_filter,
                stop_string=stop_string,
            )
            if parsed:
                results.append(parsed)

        return results

    def _parse_raw_email(
        self,
        eid: str,
        raw_email: bytes,
        subject_filter: str = "",
        stop_string: Optional[str] = None,
        fallback_message_id: Optional[str] = None,
    ) -> Optional[RawEmail]:
        msg = email.message_from_bytes(raw_email)

        subject = self._decode_header(msg.get("Subject", "Senza Titolo"))
        sender = self._decode_header(msg.get("From", ""))
        date_str = msg.get("Date", "")
        default_mid = fallback_message_id if fallback_message_id is not None else f"fallback-{eid}-{date_str}"
        message_id = msg.get("Message-ID", default_mid).strip()

        if subject_filter and subject_filter.lower() not in subject.lower():
            logger.info(f"Skipping email '{subject}' (does not match subject filter '{subject_filter}')")
            return None

        body = self._extract_body(msg)

        if stop_string and stop_string in body:
            logger.info(f"Truncating email body at stop string: '{stop_string}'")
            body = body.split(stop_string)[0].strip()

        return RawEmail(
            eid=eid,
            message_id=message_id,
            sender=sender,
            subject=subject,
            date_str=date_str,
            body=body,
        )

    def mark_as_read(self, eid: str) -> None:
        if not self.mail:
            self.connect()

        # Reconnect and retry once if Gmail closed the idle SSL socket during AI/Notion processing
        for attempt in range(2):
            try:
                assert self.mail is not None
                status, _ = self.mail.uid("store", eid, "+FLAGS", "\\Seen")
                if status != "OK":
                    raise imaplib.IMAP4.error(f"UID STORE returned status {status}")
                logger.info(f"Flagged email UID {eid} as \\Seen on Gmail.")
                return
            except Exception as exc:
                if attempt == 0:
                    logger.info(f"IMAP socket interrupted while flagging UID {eid} ({exc}). Reconnecting...")
                    self.disconnect()
                    self.connect()
                else:
                    raise

    def fetch_by_message_id(
        self, message_id: str, stop_string: Optional[str] = None
    ) -> Optional[RawEmail]:
        if not self.mail:
            raise RuntimeError("IMAP client is not connected.")

        clean_mid = self._sanitize_search_term(message_id)
        status, data = self.mail.uid("search", None, f'HEADER Message-ID "{clean_mid}"')  # type: ignore[arg-type]
        if status != "OK" or not data or not data[0]:
            return None

        email_ids = data[0].split()
        if not email_ids:
            return None

        eid = email_ids[0].decode("utf-8")
        status, msg_data = self.mail.uid("fetch", eid, "(BODY.PEEK[])")
        if status != "OK" or not msg_data or not isinstance(msg_data[0], tuple) or len(msg_data[0]) < 2:
            return None

        return self._parse_raw_email(
            eid,
            msg_data[0][1],
            stop_string=stop_string,
            fallback_message_id=clean_mid,
        )

    def _decode_header(self, raw_header: Optional[str]) -> str:
        if not raw_header:
            return ""
        decoded_parts = decode_header(raw_header)
        result = []
        for content, enc in decoded_parts:
            if isinstance(content, bytes):
                result.append(content.decode(enc or "utf-8", errors="ignore"))
            else:
                result.append(str(content))
        return "".join(result).strip()

    @staticmethod
    def _decode_payload(part: email.message.Message) -> str:
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes) or not payload:
            return ""
        charset = part.get_content_charset() or "utf-8"
        try:
            return payload.decode(charset, errors="ignore")
        except LookupError:
            return payload.decode("utf-8", errors="ignore")

    def _extract_body(self, msg: email.message.Message) -> str:
        plain_text = ""
        html_text = ""

        if msg.is_multipart():
            for part in msg.walk():
                ct = part.get_content_type()
                if ct == "text/plain" and not plain_text:
                    plain_text = self._decode_payload(part)
                elif ct == "text/html" and not html_text:
                    html_text = self._decode_payload(part)
        else:
            ct = msg.get_content_type()
            text = self._decode_payload(msg)
            if ct == "text/html":
                html_text = text
            else:
                plain_text = text

        if plain_text:
            return plain_text.strip()
        if html_text:
            return self._h2t.handle(html_text).strip()
        return ""
