"""Append-only JSONL run logger with recursive secret redaction (task 5.1, design decision 10)."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

RECORD_TYPES = frozenset({
    "run_start", "intent", "tool_call", "tool_result", "refusal",
    "chat", "whisper", "game_event", "ladder", "position", "explored",
    "llm_call", "drift", "recovery", "sim", "summary", "stuck",
})

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_AUTH_HEADER_RE = re.compile(
    r"""(?i)(['"]?)\bAuthorization\1\s*:\s*(?:(['"])[^'"]*\2|[^\s,;]+(?:\s+[^\s,;]+)?)"""
)
# Credential-like dict keys. `token` must end the key, so usage counts like `prompt_tokens` stay readable.
_SECRET_KEY_RE = re.compile(r"(?i)(authorization|api[-_]?key|password|secret|(^|[-_])token)$")
REDACTED = "[REDACTED]"


def redact_value(value: Any, secrets: tuple[str, ...]) -> Any:
    """Recursively scrub configured secrets, Bearer tokens, and Authorization headers."""
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, REDACTED)
        value = _BEARER_RE.sub(f"Bearer {REDACTED}", value)
        return _AUTH_HEADER_RE.sub(f"Authorization: {REDACTED}", value)
    if isinstance(value, dict):
        return {
            k: REDACTED if _SECRET_KEY_RE.search(str(k)) else redact_value(v, secrets)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_value(item, secrets) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_value(str(value), secrets)


class RunLogger:
    """Append-only JSONL logger for a single run."""

    def __init__(self, path: Path | str, secrets: Iterable[str] = ()) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._secrets = tuple(sorted({s for s in secrets if s}, key=len, reverse=True))
        self._lock = threading.Lock()
        self._file = self.path.open("a", encoding="utf-8")

    def log(self, record_type: str, **fields: Any) -> dict[str, Any]:
        """Validate record_type, redact secrets, and append one JSON line."""
        if record_type not in RECORD_TYPES:
            raise ValueError(f"unknown record type: {record_type!r}")
        record = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "type": record_type,
            **redact_value(fields, self._secrets),
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            self._file.write(line + "\n")
            self._file.flush()
        return record

    def close(self) -> None:
        with self._lock:
            if not self._file.closed:
                self._file.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
