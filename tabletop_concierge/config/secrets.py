"""Secure credential loading via Google Cloud Secret Manager with local .env fallback."""

from __future__ import annotations

import os
from typing import Protocol

from .settings import AppSettings


class SecretClientProtocol(Protocol):
    """Minimal protocol for Secret Manager clients (enables clean testing without mocks)."""

    def access_secret_version(self, *, request: dict[str, str]) -> object: ...


def fetch_secret_from_gcp(
    secret_resource_name: str,
    client: SecretClientProtocol | None = None,
) -> str:
    """Fetch a secret payload from Google Cloud Secret Manager."""
    if not secret_resource_name or "/secrets/" not in secret_resource_name:
        raise ValueError(
            "GEMINI_API_KEY_SECRET_NAME must be a full Secret Manager version path like "
            "'projects/<project>/secrets/<name>/versions/latest'."
        )

    if client is None:
        try:
            from google.cloud import secretmanager  # type: ignore[import-untyped]
        except ImportError as exc:
            raise RuntimeError(
                "google-cloud-secret-manager is not installed. Install with "
                "`uv sync --extra gcp` or provide GEMINI_API_KEY via local .env."
            ) from exc
        client = secretmanager.SecretManagerServiceClient()

    response = client.access_secret_version(request={"name": secret_resource_name})
    payload = getattr(response, "payload", None)
    raw_bytes = getattr(payload, "data", None)
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise RuntimeError("Secret Manager returned an unexpected response without payload.data.")

    secret_value = raw_bytes.decode("utf-8").strip()
    if not secret_value:
        raise ValueError(f"Secret {secret_resource_name!r} resolved to an empty string.")
    return secret_value


def _guard_against_ambient_google_api_key(resolved_key: str) -> None:
    """Fail closed if ambient GOOGLE_API_KEY would silently override GEMINI_API_KEY."""
    ambient = os.environ.get("GOOGLE_API_KEY", "").strip()
    if ambient and ambient != resolved_key:
        raise RuntimeError(
            "Ambient GOOGLE_API_KEY conflicts with configured GEMINI_API_KEY / "
            "GEMINI_API_KEY_SECRET_NAME (google-genai prioritizes GOOGLE_API_KEY). "
            "Unset GOOGLE_API_KEY before running."
        )


def resolve_gemini_api_key(
    settings: AppSettings,
    secret_client: SecretClientProtocol | None = None,
) -> str | None:
    """Resolve the Gemini API key securely and sync runtime auth env vars.

    Resolution order:
    1. If Vertex AI mode is enabled (`GOOGLE_GENAI_USE_VERTEXAI=true`), sync Vertex AI
       project/location env vars and return None so google-genai uses ADC.
    2. If `GEMINI_API_KEY_SECRET_NAME` is configured, load from Google Cloud Secret Manager.
    3. Otherwise fall back to `GEMINI_API_KEY` from the local environment.
    """
    if settings.google_genai_use_vertexai:
        if not settings.google_cloud_project:
            raise RuntimeError(
                "GOOGLE_GENAI_USE_VERTEXAI=true requires GOOGLE_CLOUD_PROJECT to be set."
            )
        os.environ["GOOGLE_GENAI_USE_VERTEXAI"] = "true"
        os.environ["GOOGLE_CLOUD_PROJECT"] = settings.google_cloud_project
        os.environ["GOOGLE_CLOUD_LOCATION"] = settings.google_cloud_location
        return None

    if settings.gemini_api_key_secret_name:
        key = fetch_secret_from_gcp(settings.gemini_api_key_secret_name, client=secret_client)
        _guard_against_ambient_google_api_key(key)
        os.environ["GOOGLE_GENAI_USE_VERTEXAI"] = "false"
        os.environ["GEMINI_API_KEY"] = key
        return key

    if settings.gemini_api_key:
        _guard_against_ambient_google_api_key(settings.gemini_api_key)
        os.environ["GOOGLE_GENAI_USE_VERTEXAI"] = "false"
        os.environ["GEMINI_API_KEY"] = settings.gemini_api_key
        return settings.gemini_api_key

    raise RuntimeError(
        "No Gemini authentication configured. Set GOOGLE_GENAI_USE_VERTEXAI=true with "
        "GOOGLE_CLOUD_PROJECT (for ADC), set GEMINI_API_KEY_SECRET_NAME (Secret Manager), "
        "or set GEMINI_API_KEY in a local .env file."
    )


def validate_auth_configuration(
    settings: AppSettings,
    secret_client: SecretClientProtocol | None = None,
) -> str:
    """Validate startup auth mode and return a safe non-secret summary label."""
    if settings.google_genai_use_vertexai:
        resolve_gemini_api_key(settings)
        return f"vertex_ai_adc(project={settings.google_cloud_project})"
    if settings.gemini_api_key_secret_name:
        resolve_gemini_api_key(settings, secret_client=secret_client)
        return "gcp_secret_manager"
    resolve_gemini_api_key(settings)
    return "local_env_api_key"
