"""Helpers that keep secrets and personal data out of logs."""

from __future__ import annotations

import re

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+")
_TOKEN_PARAM_RE = re.compile(r"(?i)((?:token|password|secret|pat|api_key)\s*[=:]\s*)[^\s&,;]+")


def mask_sensitive(text: str) -> str:
    """Mask e-mail addresses and tokens in free text before it is logged."""
    text = _EMAIL_RE.sub("***@***", text)
    text = _BEARER_RE.sub(r"\1***", text)
    return _TOKEN_PARAM_RE.sub(r"\1***", text)
