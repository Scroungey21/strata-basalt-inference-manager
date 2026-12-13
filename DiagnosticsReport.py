# FILE: DiagnosticsReport.py
# WHAT: Builds the shareable diagnostic report with tokens, keys and personal paths redacted.
# ROLE: services
# TALKS TO: nothing
# EDIT HERE: redaction patterns at the top
"""Support-ready diagnostic reports with credentials and personal paths redacted.

Pure functions only: nothing here reads the network or the registry. The manager
supplies its sections; every string and every sensitive key is scrubbed before the
report is returned, so a report can be shared without leaking secrets.
"""
# ===== 1. SETUP: imports, settings, connections, tools =====
from __future__ import annotations

import functools
import os
import pathlib
import platform
import re
import sys
import time
from typing import Any, Iterable

SENSITIVE_KEYS = re.compile(r"(?i)(token|secret|passw|api[_-]?key|authorization|credential|cookie|session)")
SECRET_WORD = r"(?:api[_-]?key|token|secret|passw(?:or)?d|authorization)"
QUOTED_OR_PLAIN_VALUE = r"""("[^"\n]*"|'[^'\n]*'|[^\s,;'"]+)"""
REDACTION_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"hf_[A-Za-z0-9]{20,}"), "[REDACTED-HF-TOKEN]"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "[REDACTED-GITHUB-TOKEN]"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED-GITHUB-TOKEN]"),
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), "[REDACTED-API-KEY]"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=\-]+"), "Bearer [REDACTED]"),
    # key=value, key: value, "key": "value", 'key'='value' (the value may be quoted and may hold spaces)
    (re.compile(r"(?i)(" + SECRET_WORD + r"""["']?\s*[:=]\s*)(?:(?:bearer|basic)\s+)?""" + QUOTED_OR_PLAIN_VALUE), r"\1[REDACTED]"),
    # command lines: --api-key X, --hf-token X, --token=X
    (re.compile(r"(?i)(--[\w-]*" + SECRET_WORD + r"(?:\s+|=))" + QUOTED_OR_PLAIN_VALUE), r"\1[REDACTED]"),
]
SENSITIVE_FLAG = re.compile(r"(?i)^--?[\w-]*" + SECRET_WORD + "$")
# Any drive's Users folder: the user name is personal even when it is not this machine's own.
ANY_USER_FOLDER = re.compile(r"""[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s"']+""", re.IGNORECASE)


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====

def default_home_paths() -> list[tuple[str, str]]:
    """Personal roots that must never appear in a shared report, with their placeholders."""
    pairs: list[tuple[str, str]] = []
    candidates = [
        (str(pathlib.Path.home()), "%USERPROFILE%"),
        (os.environ.get("USERPROFILE", ""), "%USERPROFILE%"),
        (os.environ.get("LOCALAPPDATA", ""), "%LOCALAPPDATA%"),
        (os.environ.get("APPDATA", ""), "%APPDATA%"),
    ]
    for raw, label in candidates:
        if raw and len(raw) > 3:
            pairs.append((raw, label))
    return sorted(set(pairs), key=lambda pair: len(pair[0]), reverse=True)


@functools.lru_cache(maxsize=64)
def path_pattern(raw: str) -> re.Pattern[str]:
    """Match a folder whatever the case, whichever slash, and with doubled backslashes (JSON-escaped text)."""
    parts = [re.escape(part) for part in re.split(r"[\\/]+", raw.strip()) if part]
    leading = r"[\\/]+" if raw.strip()[:1] in {"\\", "/"} else ""
    return re.compile(leading + r"[\\/]+".join(parts) + r"(?![A-Za-z0-9_])", re.IGNORECASE)


def redact_text(text: str, home_paths: Iterable[tuple[str, str]] = ()) -> str:
    out = str(text)
    for raw, label in home_paths:
        if raw.strip():
            out = path_pattern(raw).sub(lambda _match, label=label: label, out)
    out = ANY_USER_FOLDER.sub("%USERPROFILE%", out)
    for pattern, replacement in REDACTION_PATTERNS:
        out = pattern.sub(replacement, out)
    return out


def redact_value(value: Any, home_paths: list[tuple[str, str]]) -> Any:
    if isinstance(value, dict):
        result: dict[Any, Any] = {}
        for k, v in value.items():
            # A sensitive key hides its whole value, whatever it holds; True/False flags such as "tokenConfigured" are status, not secrets.
            hidden = SENSITIVE_KEYS.search(str(k)) and not isinstance(v, bool) and v not in (None, "", [], {}, ())
            clean_key = redact_text(k, home_paths) if isinstance(k, str) else k
            result[clean_key] = "[REDACTED]" if hidden else redact_value(v, home_paths)
        return result
    if isinstance(value, (list, tuple)):
        items: list[Any] = []
        after_secret_flag = False
        for item in value:
            # ["--api-key", "abc"]: the argument after a secret flag is the secret.
            items.append("[REDACTED]" if after_secret_flag and not str(item).startswith("-") else redact_value(item, home_paths))
            after_secret_flag = isinstance(item, str) and bool(SENSITIVE_FLAG.match(item))
        return items
    if isinstance(value, str):
        return redact_text(value, home_paths)
    return value

def build_report(app: dict[str, Any], sections: dict[str, Any], log_lines: list[str],
                 home_paths: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    homes = default_home_paths() if home_paths is None else home_paths
    body = {
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "app": app,
        "system": {"python": platform.python_version(), "platform": platform.platform(),
                   "interpreter": pathlib.Path(sys.executable).name},
        "sections": sections,
        "log": log_lines,
        "notice": "Credentials, tokens, API keys, session values and user-profile paths are redacted. Review before sharing.",
    }
    return redact_value(body, homes)


# ===== 3. RUN: what executes when this file is used =====
# (none: this module is imported by StrataManager.py and starts nothing on its own)
