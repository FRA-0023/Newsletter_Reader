import html
import re
from urllib.parse import urlparse


def clean_plain_text(text: str) -> str:
    """Cleans markdown symbols and heals broken bold markers for plain-text email fallbacks."""
    if not text:
        return ""
    cleaned = re.sub(r"^[•\-\s]+", "", text.strip())
    cleaned = re.sub(r"^\*(?!\*)\s+", "", cleaned)
    cleaned = re.sub(r"(?<!\*)\*([A-Za-z0-9À-ÿ\s\-_/]+):\*\*", r"**\1:**", cleaned)
    return cleaned


def clean_html_markdown(text: str) -> str:
    """
    Escapes raw HTML and converts LLM markdown tokens into styled HTML tags.

    Escaping before regex substitution prevents HTML/XSS injection from untrusted
    newsletter content while keeping markdown bold/italic/code rendering intact.
    """
    if not text:
        return ""
    cleaned = clean_plain_text(text)
    escaped = html.escape(cleaned, quote=True)
    escaped = re.sub(
        r"\*\*(.*?)\*\*",
        r'<strong style="color: #0f172a; font-weight: 700;">\1</strong>',
        escaped,
    )
    escaped = re.sub(r"(?<!\*)\*(?!\*)(.*?)(?<!\*)\*(?!\*)", r"<em>\1</em>", escaped)
    escaped = re.sub(
        r"`(.*?)`",
        r'<code style="background: #f1f5f9; padding: 2px 4px; border-radius: 4px; font-size: 12px;">\1</code>',
        escaped,
    )
    return escaped


def normalize_http_url(url: str) -> str:
    """Returns a stripped http/https URL without whitespace if valid, otherwise an empty string."""
    if not url:
        return ""
    cleaned = url.strip()
    if any(ch.isspace() for ch in cleaned):
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return cleaned


def sanitize_http_url(url: str) -> str:
    """Allows only http/https URLs and escapes attribute characters."""
    normalized = normalize_http_url(url)
    if not normalized:
        return ""
    return html.escape(normalized, quote=True)


def sanitize_email_header(value: str) -> str:
    """Removes CR/LF characters to prevent SMTP header injection and MIME encoding errors."""
    if not value:
        return ""
    return value.replace("\r", " ").replace("\n", " ").strip()
