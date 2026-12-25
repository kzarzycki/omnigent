"""Lightweight secret-value scrubber for cloud ACP session and tool output.

Masks secret-looking environment variable assignments, structured auth JSON
values, PEM private keys, URL passwords, and known bearer/API token prefixes
before tool output or streamed text is emitted and persisted in the session
transcript. Designed to preserve normal non-secret output (short values,
filesystem paths, placeholders, and non-secret JSON fields).
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"
MIN_GENERIC_SECRET_LEN = 8

_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")

_NON_SECRET_KEYS = frozenset(
    {
        "PRIMARY_KEY",
        "FOREIGN_KEY",
        "PARTITION_KEY",
        "SORT_KEY",
        "CACHE_KEY",
        "PUBLIC_KEY",
        "SSH_PUBLIC_KEY",
        "HOT_KEY",
        "SHORTCUT_KEY",
        "MAP_KEY",
        "INDEX_KEY",
        "TOKEN_TYPE",
        "TOKEN_COUNT",
        "TOKEN_LIMIT",
        "TOKEN_USAGE",
        "INPUT_TOKENS",
        "OUTPUT_TOKENS",
        "TOTAL_TOKENS",
        "MAX_TOKENS",
        "CACHE_READ_TOKENS",
        "CACHE_CREATION_TOKENS",
    }
)

_NON_SECRET_SUFFIXES = (
    "_PUBLIC_KEY",
    "_FILE",
    "_PATH",
    "_DIR",
    "_URL",
    "_URI",
    "_HOST",
    "_ENDPOINT",
    "_ID",
    "_NAME",
    "_COUNT",
    "_LIMIT",
    "_TYPE",
    "_TTL",
    "_EXPIRY",
    "_EXPIRES_IN",
    "_EXPIRES_AT",
)

_SENSITIVE_EXACT_KEYS = frozenset(
    {
        "AUTHORIZATION",
        "TOKEN",
        "SECRET",
        "KEY",
        "APIKEY",
        "PASSWORD",
        "PASSWD",
        "PASSPHRASE",
        "AUTH_JSON",
        "COOKIE",
    }
)

_SENSITIVE_SUFFIXES = (
    "_AUTHORIZATION",
    "_TOKEN",
    "_TOKENS",
    "_SECRET",
    "_SECRETS",
    "_KEY",
    "_APIKEY",
    "_PASSWORD",
    "_PASSWD",
    "_PASSPHRASE",
    "_AUTH_JSON",
    "_COOKIE",
)

_NON_SECRET_VALUES = frozenset(
    {
        "true",
        "false",
        "null",
        "none",
        "undefined",
        "localhost",
        "disabled",
        "enabled",
        "default",
        "redacted",
        "[redacted]",
        "<redacted>",
    }
)

_PLACEHOLDER_RE = re.compile(
    r"^(?:\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|\$\([^)]+\)|%[A-Za-z_][A-Za-z0-9_]*%|\*{3,}|\.{3,})$"
)

_FILE_PATH_RE = re.compile(r"^(?:~|\.\.?|[A-Za-z]:)?(?:/|\\)(?:[\w.@+-]+(?:/|\\))*[\w.@+-]+/?$")

_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:\\n|[\s\S])*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)

_KNOWN_TOKEN_RE = re.compile(
    r"(?:"
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"
    r"|\bsk-[A-Za-z0-9_-]{16,}\b"
    r"|\bxox[baprs]-[A-Za-z0-9-]{10,}\b"
    r"|\bAIza[A-Za-z0-9_-]{20,}\b"
    r"|\bya29\.[A-Za-z0-9._-]{20,}\b"
    r"|\bGOCSPX-[A-Za-z0-9_-]{16,}\b"
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
    r"|\bdapi[A-Za-z0-9]{16,}\b"
    r"|\bnpm_[A-Za-z0-9]{20,}\b"
    r"|\bpypi-[A-Za-z0-9_-]{20,}\b"
    r"|\bhf_[A-Za-z0-9]{20,}\b"
    r"|\bglpat-[A-Za-z0-9_-]{16,}\b"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
    r")"
)

_ENV_LINE_RE = re.compile(r"(?m)^([ \t]*(?:export[ \t]+)?)([A-Za-z_][A-Za-z0-9_]*)(=)([^\r\n]+)$")

_JSON_KV_RE = re.compile(r'("([A-Za-z0-9_.-]+)"[ \t]*:[ \t]*")((?:\\.|[^"\\\r\n])*)(")')

_AUTHORIZATION_HEADER_RE = re.compile(
    r'(?i)(\bauthorization\b["\']?[ \t]*[:=][ \t]*)'
    r'((?:"[^"\r\n]*"|\'[^\'\r\n]*\'|(?:bearer|basic|token)[ \t]+\S+|\S+))'
)

_INLINE_SENSITIVE_KEY_PART = (
    r"[A-Za-z0-9_.-]*(?:"
    r"authorization|tokens?|secrets?|keys?|apikey|password|passwd|passphrase"
    r"|auth[_-]?json|credentials?|cookie"
    r")[A-Za-z0-9_.-]*"
)

_INLINE_KV_RE = re.compile(
    rf"(?i)(?<![\w./-])({_INLINE_SENSITIVE_KEY_PART})([ \t]*[:=][ \t]*)"
    r'("[^"\r\n]*"|\'[^\'\r\n]*\'|\S+)'
)

_BEARER_TOKEN_RE = re.compile(r"(?i)(\bbearer[ \t]+)([A-Za-z0-9._~+/=-]{8,})")

_URL_PASSWORD_RE = re.compile(r"(://)([^:\s/?#@]+):([^\s/?#@]{4,})(?=@)")

_TRAILING_PUNCT = ",;)]}"


def _normalize_key(name: str) -> str:
    """Normalize snake_case, kebab-case, and camelCase key names to UPPER_SNAKE."""
    return _CAMEL_BOUNDARY_RE.sub(r"\1_\2", name.strip()).replace("-", "_").upper()


def _is_sensitive_key(name: str) -> bool:
    """Return True when *name* looks like a credential/secret env or JSON key."""
    upper = _normalize_key(name)
    if not upper or upper in _NON_SECRET_KEYS:
        return False
    if upper.endswith(_NON_SECRET_SUFFIXES):
        return False
    if "CREDENTIAL" in upper:
        return True
    return upper in _SENSITIVE_EXACT_KEYS or upper.endswith(_SENSITIVE_SUFFIXES)


def _strip_matching_quotes(value: str) -> tuple[str, str]:
    """Return ``(inner, quote_char)`` if *value* is wrapped in matching quotes."""
    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
        return value[1:-1], value[0]
    return value, ""


def _looks_like_file_path(value: str) -> bool:
    """Return True for filesystem paths like ``/etc/ssl/key.pem`` or ``~/.ssh/id_rsa``."""
    if "://" in value or not _FILE_PATH_RE.fullmatch(value):
        return False
    if value.startswith(("~/", "./", "../")):
        return True
    if len(value) >= 3 and value[1:3] == ":\\":
        return True
    return value.count("/") >= 2 or value.count("\\") >= 2


def _should_redact_value(raw_value: str) -> bool:
    """Decide whether a value bound to a sensitive key should be masked."""
    inner, _ = _strip_matching_quotes(raw_value.strip())
    inner = inner.strip()
    if not inner:
        return False
    if inner.lower() in _NON_SECRET_VALUES or _PLACEHOLDER_RE.fullmatch(inner):
        return False
    if _KNOWN_TOKEN_RE.search(inner):
        return True
    if _looks_like_file_path(inner):
        return False
    return len(inner) >= MIN_GENERIC_SECRET_LEN


def _replace_env_line(match: re.Match[str]) -> str:
    prefix, key, eq, raw_val = match.groups()
    if _normalize_key(key) == "AUTHORIZATION" or not _is_sensitive_key(key):
        return match.group(0)
    stripped = raw_val.strip()
    if not _should_redact_value(stripped):
        return match.group(0)
    _, quote = _strip_matching_quotes(stripped)
    replacement = f"{quote}{REDACTED}{quote}" if quote else REDACTED
    return f"{prefix}{key}{eq}{replacement}"


def _replace_json_kv(match: re.Match[str]) -> str:
    prefix, key, value, suffix = match.groups()
    if not _is_sensitive_key(key) or not _should_redact_value(value):
        return match.group(0)
    return f"{prefix}{REDACTED}{suffix}"


def _replace_authorization(match: re.Match[str]) -> str:
    prefix, raw_val = match.groups()
    inner, quote = _strip_matching_quotes(raw_val)
    scheme_match = re.match(r"(?i)^(bearer|basic|token)([ \t]+)(.+)$", inner)
    if scheme_match:
        scheme, sep, token = scheme_match.groups()
        if not _should_redact_value(token):
            return match.group(0)
        masked = f"{scheme}{sep}{REDACTED}"
    else:
        if not _should_redact_value(inner):
            return match.group(0)
        masked = REDACTED
    if quote:
        return f"{prefix}{quote}{masked}{quote}"
    return f"{prefix}{masked}"


def _replace_inline_kv(match: re.Match[str]) -> str:
    key, sep, raw_val = match.groups()
    if _normalize_key(key) == "AUTHORIZATION" or not _is_sensitive_key(key):
        return match.group(0)
    if raw_val.lower() in _NON_SECRET_VALUES:
        return match.group(0)
    _, quote = _strip_matching_quotes(raw_val)
    if quote:
        if not _should_redact_value(raw_val):
            return match.group(0)
        return f"{key}{sep}{quote}{REDACTED}{quote}"
    trimmed = raw_val.rstrip(_TRAILING_PUNCT)
    trailing = raw_val[len(trimmed) :]
    if not _should_redact_value(trimmed):
        return match.group(0)
    return f"{key}{sep}{REDACTED}{trailing}"


def _replace_bearer_token(match: re.Match[str]) -> str:
    prefix, token = match.groups()
    if token.lower() in _NON_SECRET_VALUES:
        return match.group(0)
    # Plain lowercase/titlecase English words (e.g. "Bearer authentication") are prose,
    # not tokens; require a digit/symbol or mixed-case high-entropy shape.
    if token.isalpha() and (token.islower() or token.istitle() or len(token) < 16):
        return match.group(0)
    return f"{prefix}{REDACTED}"


def scrub_secret_text(text: str) -> str:
    """Mask secret-looking env values, auth JSON fields, and known token prefixes."""
    if not text:
        return text
    result = _PEM_PRIVATE_KEY_RE.sub(REDACTED, text)
    result = _AUTHORIZATION_HEADER_RE.sub(_replace_authorization, result)
    result = _ENV_LINE_RE.sub(_replace_env_line, result)
    result = _JSON_KV_RE.sub(_replace_json_kv, result)
    result = _INLINE_KV_RE.sub(_replace_inline_kv, result)
    result = _BEARER_TOKEN_RE.sub(_replace_bearer_token, result)
    result = _KNOWN_TOKEN_RE.sub(REDACTED, result)
    return _URL_PASSWORD_RE.sub(rf"\g<1>\g<2>:{REDACTED}", result)


def scrub_acp_payload(value: Any) -> Any:
    """Recursively scrub string leaves in an ACP tool-output payload."""
    if isinstance(value, str):
        return scrub_secret_text(value)
    if isinstance(value, list):
        changed = False
        out: list[Any] = []
        for item in value:
            scrubbed = scrub_acp_payload(item)
            if scrubbed is not item:
                changed = True
            out.append(scrubbed)
        return out if changed else value
    if isinstance(value, dict):
        changed = False
        out_dict: dict[Any, Any] = {}
        for k, v in value.items():
            scrubbed = scrub_acp_payload(v)
            if scrubbed is not v:
                changed = True
            out_dict[k] = scrubbed
        return out_dict if changed else value
    return value
