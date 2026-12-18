"""Tests for RunLogger and secret redaction (task 5.1, design decision 10)."""

import json
import re
from pathlib import Path

import pytest

from mcteam.log import RECORD_TYPES, RunLogger


def test_record_types_match_design_decision_10():
    expected = {
        "run_start", "intent", "tool_call", "tool_result", "refusal",
        "chat", "whisper", "game_event", "ladder", "position", "explored",
        "llm_call", "drift", "recovery", "sim", "summary", "stuck",
    }
    assert RECORD_TYPES == expected


def test_logger_writes_append_only_jsonl_with_ts_and_type(tmp_path: Path):
    log_path = tmp_path / "run.jsonl"
    logger = RunLogger(log_path)
    logger.log("run_start", model="Qwen3.8-Flash")
    logger.log("intent", player="Gunther", kind="action", rationale="Chop wood")
    logger.close()

    # Re-opening appends instead of truncating.
    logger2 = RunLogger(log_path)
    logger2.log("summary", end_reason="time_box")
    logger2.close()

    lines = log_path.read_text().splitlines()
    assert len(lines) == 3
    records = [json.loads(line) for line in lines]
    assert [r["type"] for r in records] == ["run_start", "intent", "summary"]
    assert all("ts" in r and isinstance(r["ts"], str) for r in records)
    assert records[1]["player"] == "Gunther"
    assert records[1]["rationale"] == "Chop wood"


def test_logger_rejects_unknown_record_type(tmp_path: Path):
    logger = RunLogger(tmp_path / "run.jsonl")
    with pytest.raises(ValueError, match="unknown record type"):
        logger.log("not_a_real_type", foo="bar")
    logger.close()


def test_logger_redacts_secrets_and_auth_headers_recursively(tmp_path: Path):
    log_path = tmp_path / "run.jsonl"
    api_key = "lehmus-secret-12345"
    rcon_pw = "rcon-pass-67890"
    logger = RunLogger(log_path, secrets=[api_key, rcon_pw, ""])

    logger.log(
        "llm_call",
        agent="Gunther",
        error=f"HTTP 401 with key={api_key} and Bearer tok_abc.123-xyz",
        nested={
            "Authorization": "Bearer secret-header-token",
            "details": [f"rcon={rcon_pw}", {"authorization": "Basic dXNlcjpwYXNz"}],
        },
        headers={"Proxy-Authorization": "Basic cHJveHk=", "X-Api-Key": "rotated-key-1", "access_token": "at-2"},
        usage={"prompt_tokens": 120, "completion_tokens": 30},
    )
    logger.close()

    raw = log_path.read_text()
    assert api_key not in raw
    assert rcon_pw not in raw
    assert "tok_abc.123-xyz" not in raw
    assert "secret-header-token" not in raw
    assert "dXNlcjpwYXNz" not in raw

    rec = json.loads(raw.strip())
    assert rec["nested"]["Authorization"] == "[REDACTED]"
    assert rec["nested"]["details"][1]["authorization"] == "[REDACTED]"
    assert "[REDACTED]" in rec["error"]
    assert set(rec["headers"].values()) == {"[REDACTED]"}
    assert rec["usage"] == {"prompt_tokens": 120, "completion_tokens": 30}


def test_logger_redacts_non_string_objects_and_quoted_auth_headers(tmp_path: Path):
    log_path = tmp_path / "run.jsonl"
    api_key = "lehmus-secret-12345"
    logger = RunLogger(log_path, secrets=[api_key])

    exc = RuntimeError(f"HTTP 401 key={api_key} Authorization: Bearer tok_exc_999")
    logger.log(
        "llm_call",
        error=exc,
        headers_repr="{'Authorization': 'Basic dXNlcjpwYXNz'}",
    )
    logger.close()

    raw = log_path.read_text()
    assert api_key not in raw
    assert "tok_exc_999" not in raw
    assert "dXNlcjpwYXNz" not in raw
    rec = json.loads(raw.strip())
    assert "[REDACTED]" in rec["error"]
    assert "[REDACTED]" in rec["headers_repr"]


def test_run_log_docs_list_every_record_type():
    doc = (Path(__file__).parent.parent / "docs" / "run-log.md").read_text(encoding="utf-8")
    documented = set(re.findall(r"^### `(\w+)`$", doc, flags=re.MULTILINE))
    assert documented == RECORD_TYPES
