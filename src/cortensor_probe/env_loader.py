"""Environment loading and secret-safe redaction helpers."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

_SECRET_ENV_SUBSTRINGS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE)
_KEY_VALUE_SECRET_RE = re.compile(
    r'("?(?:api[_-]?key|authorization|token|secret)"?\s*[:=]\s*"?)([A-Za-z0-9._\-+/=]{12,})("?)',
    re.IGNORECASE,
)


def load_dotenv(env_path: Path | str = ".env", *, override: bool = False) -> dict[str, str]:
    """Load key=value pairs from a local .env file without third-party deps."""
    path = Path(env_path)
    loaded: dict[str, str] = {}
    if not path.is_file():
        return loaded
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not key:
            continue
        if override or key not in os.environ:
            os.environ[key] = value
            loaded[key] = value
    return loaded


def redact_secrets(text: str, extra_secrets: list[str] | None = None) -> str:
    """Scrub API keys, bearer tokens, and secret env values from diagnostic text."""
    result = _BEARER_RE.sub(r"\1[REDACTED]", text)
    result = _KEY_VALUE_SECRET_RE.sub(r"\1[REDACTED]\3", result)
    secrets: list[str] = list(extra_secrets or [])
    for env_name, env_val in os.environ.items():
        if len(env_val) >= 10 and any(tok in env_name.upper() for tok in _SECRET_ENV_SUBSTRINGS):
            secrets.append(env_val)
    for secret in secrets:
        if secret and len(secret) >= 8:
            result = result.replace(secret, "[REDACTED]")
    return result


def redact_mapping(data: Any) -> Any:
    """Recursively redact secret values inside JSON-like structures."""
    if isinstance(data, str):
        return redact_secrets(data)
    if isinstance(data, list):
        return [redact_mapping(item) for item in data]
    if isinstance(data, dict):
        cleaned: dict[str, Any] = {}
        for k, v in data.items():
            key_upper = str(k).upper()
            if (
                isinstance(v, str)
                and v
                and any(tok in key_upper for tok in _SECRET_ENV_SUBSTRINGS)
                and not key_upper.endswith("_ENV")
            ):
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = redact_mapping(v)
        return cleaned
    return data
