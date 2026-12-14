"""Secure secret loading via Google Cloud Secret Manager with local env fallback.

Never hardcodes API keys or literal fallback secrets; fails closed in production.
"""

import os
import re

_PROJECT_ID_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
_SECRET_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,255}$")


def fetch_secret_from_gcp(
    project_id: str,
    secret_name: str,
    version: str = "latest",
) -> str:
    """Fetch a UTF-8 secret value from Google Cloud Secret Manager."""
    if not _PROJECT_ID_RE.match(project_id):
        raise ValueError("Invalid GOOGLE_CLOUD_PROJECT format for Secret Manager.")
    if not _SECRET_NAME_RE.match(secret_name):
        raise ValueError("Invalid secret_name format for Secret Manager.")
    if not _SECRET_NAME_RE.match(version):
        raise ValueError("Invalid secret version format for Secret Manager.")

    try:
        from google.cloud import secretmanager  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "google-cloud-secret-manager is required when USE_SECRET_MANAGER=true. "
            "Install optional GCP dependencies with: pip install -e '.[gcp]'"
        ) from exc

    resource = f"projects/{project_id}/secrets/{secret_name}/versions/{version}"
    try:
        client = secretmanager.SecretManagerServiceClient()
        response = client.access_secret_version(request={"name": resource})
        return response.payload.data.decode("utf-8").strip()
    except Exception as exc:
        raise RuntimeError(
            f"Failed to retrieve secret '{secret_name}' from Google Cloud Secret Manager."
        ) from exc


def load_secret(
    *,
    env_var: str,
    secret_name: str,
    required: bool = False,
) -> str | None:
    """Resolve a secret from Secret Manager (when enabled) or environment variables."""
    use_sm = os.getenv("USE_SECRET_MANAGER", "false").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if use_sm:
        project_id = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
        if not project_id:
            raise RuntimeError(
                f"USE_SECRET_MANAGER=true requires GOOGLE_CLOUD_PROJECT to load '{secret_name}'."
            )
        value = fetch_secret_from_gcp(project_id=project_id, secret_name=secret_name)
    else:
        value = os.getenv(env_var, "").strip()

    if value:
        return value
    if required:
        raise RuntimeError(
            f"Required secret '{env_var}' is missing. Set it in your environment "
            "or enable Google Cloud Secret Manager (USE_SECRET_MANAGER=true)."
        )
    return None


def bootstrap_secrets() -> None:
    """Inject runtime API credentials from Secret Manager if enabled (fail closed in prod)."""
    app_env = os.getenv("APP_ENV", "development").strip().lower()
    use_enterprise = os.getenv("GOOGLE_GENAI_USE_ENTERPRISE", "false").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    require_api_key = app_env == "production" and not use_enterprise
    secret_name = os.getenv("GEMINI_API_KEY_SECRET_NAME", "gemini-api-key").strip()

    api_key = load_secret(
        env_var="GOOGLE_API_KEY",
        secret_name=secret_name,
        required=require_api_key,
    )
    if api_key and not os.getenv("GOOGLE_API_KEY"):
        os.environ["GOOGLE_API_KEY"] = api_key
