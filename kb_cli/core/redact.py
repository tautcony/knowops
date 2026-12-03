"""Deterministic pre-persistence sensitive-data redaction and leak detection."""

from __future__ import annotations

import re
from dataclasses import dataclass

REDACTION_RULES: list[tuple[str, re.Pattern[str], str]] = [
    (
        "PRIVATE_KEY",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            re.MULTILINE,
        ),
        "<REDACTED:PRIVATE_KEY>",
    ),
    (
        "JWT",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
        "<REDACTED:JWT>",
    ),
    (
        "BEARER_TOKEN",
        re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}"),
        r"\1<REDACTED:TOKEN>",
    ),
    (
        "AWS_KEY",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "<REDACTED:AWS_KEY>",
    ),
    (
        "GITHUB_TOKEN",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
        "<REDACTED:TOKEN>",
    ),
    (
        "KV_SECRET",
        re.compile(
            r"(?im)^([ \t]*(?:[A-Z0-9_.-]*(?:PASSWORD|PASSWD|PWD|SECRET|TOKEN|API_KEY|ACCESS_KEY|PRIVATE_KEY|SECRET_KEY))[ \t]*[:=][ \t]*)([\"']?)([^\s\"'#<>\r\n]+)\2"
        ),
        r"\1\2<REDACTED:SECRET>\2",
    ),
    (
        "JDBC_PASSWORD",
        re.compile(r"(?i)(password=)([^&\s;\"']+)"),
        r"\1<REDACTED:SECRET>",
    ),
    (
        "URL_CREDENTIAL",
        re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:/@\s]+:)([^@\s]+)(@)"),
        r"\1<REDACTED:SECRET>\3",
    ),
]


@dataclass
class RedactionFinding:
    rule_type: str
    line_no: int
    snippet: str


def redact_text(text: str) -> tuple[str, int]:
    """Apply all redaction rules to text and return (redacted_text, replacement_count)."""
    total = 0
    current = text
    for _rule_name, pattern, replacement in REDACTION_RULES:
        current, count = pattern.subn(replacement, current)
        total += count
    return current, total


def detect_unredacted_secrets(text: str) -> list[RedactionFinding]:
    """Scan text for any unredacted secret patterns."""
    findings: list[RedactionFinding] = []
    for rule_name, pattern, _ in REDACTION_RULES:
        for match in pattern.finditer(text):
            matched_str = match.group(0)
            if "<REDACTED:" in matched_str:
                continue
            line_no = text.count("\n", 0, match.start()) + 1
            findings.append(
                RedactionFinding(
                    rule_type=rule_name,
                    line_no=line_no,
                    snippet=matched_str[:60],
                )
            )
    return findings
