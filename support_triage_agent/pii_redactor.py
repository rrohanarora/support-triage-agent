"""Active PII scrubbing for logs and memory pipelines (local regex + optional Cloud DLP)."""

import os
import re
from typing import Any

# Applied in order: secrets & emails first, then 13-19 digit cards, SSNs, and phones.
_API_KEY_RE = re.compile(r"\b(?:AIza[0-9A-Za-z_-]{20,}|sk-[0-9A-Za-z]{20,})\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_CARD_RE = re.compile(r"\b(?:\d{4}[-\s]?){3}\d{4}\b|\b\d{13,19}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+?1[-.\s]?)?(?:\(\d{3}\)|\d{3})[-.\s]\d{3}[-.\s]\d{4}\b"
)

_SENSITIVE_KEY_WORDS = ("api_key", "password", "passwd", "secret", "token", "authorization")


def _redact_local_regex(text: str) -> str:
    """Fast, deterministic local PII scrubber (works offline with zero dependencies)."""
    scrubbed = _API_KEY_RE.sub("[REDACTED_SECRET]", text)
    scrubbed = _EMAIL_RE.sub("[REDACTED_EMAIL]", scrubbed)
    scrubbed = _CARD_RE.sub("[REDACTED_CARD]", scrubbed)
    scrubbed = _SSN_RE.sub("[REDACTED_SSN]", scrubbed)
    scrubbed = _PHONE_RE.sub("[REDACTED_PHONE]", scrubbed)
    return scrubbed


def _redact_with_cloud_dlp(text: str, project_id: str) -> str:
    """Optional Google Cloud Sensitive Data Protection (DLP) API redaction."""
    try:
        from google.cloud import dlp_v2  # type: ignore[import-not-found]
    except ImportError:
        return _redact_local_regex(text)

    try:
        client = dlp_v2.DlpServiceClient()
        parent = f"projects/{project_id}"
        inspect_config = {
            "info_types": [
                {"name": "EMAIL_ADDRESS"},
                {"name": "PHONE_NUMBER"},
                {"name": "CREDIT_CARD_NUMBER"},
                {"name": "US_SOCIAL_SECURITY_NUMBER"},
                {"name": "STREET_ADDRESS"},
            ]
        }
        deidentify_config = {
            "info_type_transformations": {
                "transformations": [
                    {"primitive_transformation": {"replace_with_info_type_config": {}}}
                ]
            }
        }
        response = client.deidentify_content(
            request={
                "parent": parent,
                "inspect_config": inspect_config,
                "deidentify_config": deidentify_config,
                "item": {"value": text},
            }
        )
        return response.item.value
    except Exception:
        # Fail safe: if Cloud DLP is unreachable, always fall back to local scrubbing.
        return _redact_local_regex(text)


def redact_text(text: str, *, use_cloud_dlp: bool | None = None) -> str:
    """Scrub sensitive PII and secrets from a string before logging or storage."""
    if not text:
        return text

    dlp_enabled = (
        use_cloud_dlp
        if use_cloud_dlp is not None
        else os.getenv("USE_CLOUD_DLP", "false").strip().lower() in {"1", "true", "yes"}
    )
    project_id = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()

    scrubbed = text
    if dlp_enabled and project_id:
        scrubbed = _redact_with_cloud_dlp(scrubbed, project_id)
    # Always apply local regex as defense-in-depth (also catches API keys).
    return _redact_local_regex(scrubbed)


def redact_value(value: Any) -> Any:
    """Recursively redact PII inside strings, dicts, lists, and tuples."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        cleaned: dict[Any, Any] = {}
        for key, item in value.items():
            key_lower = str(key).lower()
            if any(word in key_lower for word in _SENSITIVE_KEY_WORDS):
                cleaned[key] = "[REDACTED_SECRET]"
            else:
                cleaned[key] = redact_value(item)
        return cleaned
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in value)
    return value
