import logging
import time
from pathlib import Path
from typing import Dict, Tuple, Type
from pydantic import BaseModel
from google import genai
from google.genai import types

from src.core.schemas import get_schema_for_type, clean_genai_schema

logger = logging.getLogger(__name__)


class QuotaExhaustedError(RuntimeError):
    """Raised when Gemini API quota or rate limit is completely exhausted (HTTP 429)."""
    pass


class GeminiClient:
    def __init__(self, api_key: str):
        if not api_key:
            raise ValueError("GEMINI_API_KEY must be provided.")
        self.api_key = api_key
        self.client = genai.Client(api_key=self.api_key)
        self._template_cache: Dict[str, str] = {}
        self._schema_cache: Dict[str, Tuple[Type[BaseModel], types.Schema]] = {}

    def _load_template(self, template_path: str) -> str:
        if template_path in self._template_cache:
            return self._template_cache[template_path]

        p_path = Path(template_path)
        if not p_path.is_absolute():
            project_root = Path(__file__).resolve().parent.parent.parent
            p_path = project_root / template_path

        if not p_path.exists():
            raise FileNotFoundError(f"Prompt template file not found: {p_path}")

        content = p_path.read_text(encoding="utf-8")
        self._template_cache[template_path] = content
        return content

    def _get_compiled_schema(self, schema_type: str) -> Tuple[Type[BaseModel], types.Schema]:
        if schema_type in self._schema_cache:
            return self._schema_cache[schema_type]

        schema_class = get_schema_for_type(schema_type)
        cleaned_json_schema = clean_genai_schema(schema_class.model_json_schema())
        genai_schema = types.Schema.model_validate(cleaned_json_schema)
        self._schema_cache[schema_type] = (schema_class, genai_schema)
        return schema_class, genai_schema

    def extract_structured_content(
        self,
        template_path: str,
        subject: str,
        body: str,
        schema_type: str,
        model_name: str = "gemini-2.5-flash",
        max_retries: int = 3,
        language: str = "en",
    ) -> BaseModel:
        template_content = self._load_template(template_path)
        schema_class, genai_schema = self._get_compiled_schema(schema_type)

        norm_lang = (language or "original").strip().lower()

        if norm_lang == "original":
            lang_directive = (
                "\n\n# MANDATORY OUTPUT LANGUAGE DIRECTIVE\n"
                "You MUST generate all output fields (headlines, summaries, takeaways, narratives, table cells) strictly in the ORIGINAL language of the source email (e.g. English for English emails, Italian for Italian emails).\n"
                "Do NOT translate the content into another language. Preserve the source vocabulary, definitions, and exact terminology."
            )
        else:
            lang_names = {
                "it": "Italian",
                "en": "English",
                "es": "Spanish",
                "fr": "French",
                "de": "German",
            }
            target_lang = lang_names.get(norm_lang, "English")
            lang_directive = (
                f"\n\n# MANDATORY OUTPUT LANGUAGE DIRECTIVE\n"
                f"You MUST generate all output fields (headlines, summaries, takeaways, narratives, table cells) strictly in {target_lang}.\n"
                f"Preserve standard international technology, finance, and business terms in English (e.g., 'pricing power', 'leverage', 'framework', 'system design', 'trade-off', 'inflows')."
            )

        full_prompt = f"""{template_content}{lang_directive}

# INPUT EMAIL DATA
Subject: {subject}

{body}
"""

        attempts = 0
        backoff = 3.0

        while attempts < max_retries:
            attempts += 1
            try:
                logger.info(
                    f"Invoking Gemini ({model_name}) with schema '{schema_type}' (Attempt {attempts}/{max_retries})..."
                )

                response = self.client.models.generate_content(
                    model=model_name,
                    contents=full_prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=genai_schema,
                    ),
                )

                if not response.text:
                    raise ValueError("Gemini returned an empty response body.")
                raw_text = response.text.strip()
                logger.debug(f"Raw Gemini response length: {len(raw_text)} chars")

                # Parse and validate with Pydantic
                parsed_data = schema_class.model_validate_json(raw_text)
                return parsed_data

            except Exception as e:
                err_str = str(e)
                status_code = getattr(e, "code", None)

                # ── 1. FAIL-FAST SU QUOTA ESAURITA (HTTP 429) ──
                is_429 = (
                    status_code == 429
                    or "429" in err_str
                    or "RESOURCE_EXHAUSTED" in err_str
                    or "quota" in err_str.lower()
                )
                if is_429:
                    logger.critical(
                        f"[QUOTA EXHAUSTED 429] Quota Gemini esaurita: {e}. "
                        "Terminazione immediata del processo (nessun retry a vuoto)."
                    )
                    raise QuotaExhaustedError(
                        f"Quota API Gemini terminata (HTTP 429). Processo interrotto per salvaguardare lo stato: {e}"
                    )

                # ── 2. SERVICE UNAVAILABLE / TRANSIENT SERVER ERROR (HTTP 503 / 500) ──
                is_503 = (
                    status_code in (500, 502, 503, 504)
                    or "503" in err_str
                    or "UNAVAILABLE" in err_str
                    or "overloaded" in err_str.lower()
                )
                if is_503:
                    logger.warning(
                        f"[TRANSIENT 503] Servizio Gemini temporaneamente non disponibile (Attempt {attempts}/{max_retries}). "
                        f"Retry fra {backoff}s..."
                    )
                    if attempts >= max_retries:
                        logger.error(f"[TRANSIENT 503] Esauriti tutti i {max_retries} tentativi per errore server: {e}")
                        raise
                    time.sleep(backoff)
                    backoff *= 2.0
                    continue

                # ── 3. AUTH / CLIENT NON-RETRYABLE ERRORS (HTTP 401, 403, 400) ──
                if status_code in (400, 401, 403) or "API_KEY_INVALID" in err_str:
                    logger.critical(f"[NON-RETRYABLE] Errore fatale client {status_code}: {e}")
                    raise

                # ── 4. GENERIC TRANSIENT ERROR FALLBACK ──
                logger.warning(f"Errore imprevisto durante estrazione Gemini (Attempt {attempts}/{max_retries}): {e}")
                if attempts >= max_retries:
                    logger.error(f"Esauriti tutti i {max_retries} tentativi: {e}")
                    raise
                time.sleep(backoff)
                backoff *= 2.0

        raise RuntimeError("Failed to extract structured content from Gemini after retries.")
