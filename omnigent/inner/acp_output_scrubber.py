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
        "TOKENS",
        "SECRET",
        "SECRETS",
        "APIKEY",
        "PASSWORD",
        "PASSWD",
        "PASSPHRASE",
        "AUTH_JSON",
        "COOKIE",
        "PGPASSWORD",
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
    "_PAT",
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
        "changeme",
    }
)

_PLACEHOLDER_RE = re.compile(
    r"^(?:\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|\$\([^)]+\)|%[A-Za-z_][A-Za-z0-9_]*%|\*{3,}|\.{3,})$"
)

_FILE_PATH_RE = re.compile(r"^(?:~|\.\.?|[A-Za-z]:)?(?:/|\\)(?:[\w.@+-]+(?:/|\\))*[\w.@+-]+/?$")
_RELATIVE_FILE_RE = re.compile(r"^(?:[\w@+-][\w.@+-]*/)+[\w.@+-]*\.[A-Za-z][A-Za-z0-9]{0,5}$")
_FILE_EXTENSION_RE = re.compile(
    r"\.(?:pem|key|crt|cer|pub|p8|json|ya?ml|toml|ini|cfg|conf|env|txt|py|js|ts|sh|db|p12|pfx)$"
)
_PATH_ROOTS = (
    "/Users/",
    "/dev/",
    "/etc/",
    "/home/",
    "/mnt/",
    "/opt/",
    "/root/",
    "/run/",
    "/srv/",
    "/tmp/",
    "/usr/",
    "/var/",
    "/workspace/",
)

# A call (``os.getenv("X")``, ``str()``) or a type (``Optional[str]``) is code, not a value.
_CODE_VALUE_RE = re.compile(
    r"""^(?:[A-Za-z_]\w{0,80}(?:\.\w{1,80}){1,8}\(.*\)|[A-Za-z_]\w{0,80}\((?:["'].*)?\)"""
    r"""|[A-Za-z_][\w.]{0,80}\[[A-Za-z_ ,.|\[\]]{0,80})$"""
)
# A documentation placeholder (``<your-token>``).
_ANGLE_PLACEHOLDER_RE = re.compile(r"""^["']?<[A-Za-z0-9_ .:-]{1,80}>""")
# What ``NAME: value`` holds in source code or prose rather than in a dump.
_COLON_CODE_RE = re.compile(
    r"^(?:_?[A-Za-z]{1,80}[_.][\w.]{1,900}[,})\]]*|[A-Za-z_]{1,80}[,})\]]+"
    r"|[A-Za-z_]\w{0,80}[._][\w.]{1,600}\(.*|(?:[A-Z][a-z]{1,30}){2,8}\(.*"
    r"""|[a-z]{1,10}\(.*\),|[a-z]{1,30}(?:-[a-z]{1,30}){1,8}|\[["'].*)$"""
)
# Words, not a generated value: ``required``, ``x-api-key``, ``ArrowDown``, ``proactive.v1``.
_WORD = r"(?:v\d{1,3}|\d{1,3}[a-z]{0,2}|[A-Z]?[a-z]+(?:[A-Z][a-z]{2,})*|[A-Z]+)"
_PLAIN_WORDS_RE = re.compile(rf"^_?{_WORD}(?:[._:/ -]{_WORD})*$")
# The start of a shell substitution or expansion, or a documentation placeholder.
_NOT_A_LITERAL_RE = re.compile(r"""^["']?(?:\$[({]|\(\)|\{\{|[A-Za-z_][\w.]{0,80}\[["'])""")
# One token with none of the punctuation code and prose are made of.
_PLAIN_TOKEN_RE = re.compile(r"""^[^\s(){}\[\]<>"'`$\\,;|…]{8,}$""")
_SEGMENT_RE = re.compile(r"[._:/-]")

# Every repeated class below is bounded or cannot overlap its neighbour: an unbounded
# overlap backtracks for minutes on large tool output and stalls the harness event loop.
_PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----")
# The body of a key cut off before its END line: base64 lines after real or escaped newlines.
# Lines may carry a ``cat -n`` number, and an encrypted key starts with header lines.
_PEM_NEWLINE = r"(?:(?:\\{1,8}r)?\\{1,8}n|\r?\n)(?:[ \t]{0,8}\d{1,6}[ \t|:]{1,3})?"
_PEM_BODY_RE = re.compile(
    rf"(?:{_PEM_NEWLINE}(?:(?:Proc-Type|DEK-Info):[ A-Za-z0-9,-]{{0,80}})?){{0,4}}"
    rf"(?:{_PEM_NEWLINE}[A-Za-z0-9+/=]{{16,}})+(?:{_PEM_NEWLINE}[A-Za-z0-9+/=]+(?![^\\r\\n\\\\\"]))?"
)

_KNOWN_TOKEN_RE = re.compile(
    r"(?:"
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"
    r"|\bsk-[A-Za-z0-9_-]{16,512}\b"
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
    r"|\beyJ[A-Za-z0-9_-]{10,2000}\.eyJ[A-Za-z0-9_-]{10,8000}\.[A-Za-z0-9_-]{10,2000}\b"
    r")"
)

_ENV_LINE_RE = re.compile(r"(?m)^([ \t]*(?:export[ \t]+)?)([A-Za-z_][A-Za-z0-9_]*)(=)([^\r\n]+)$")

# ``"key": "value"`` (JSON) and ``'key': 'value'`` (Python repr, ``print(os.environ)``).
_QUOTED_KV_RE = re.compile(
    r"""((["'])([A-Za-z0-9_.-]+)\2[ \t]*:[ \t]*(["']))((?:\\.|(?!\4)[^\\\r\n])*)(\4)"""
)
# The same pair inside a JSON string: ``\\"key\\": \\"value\\"``.
_ESCAPED_KV_RE = re.compile(
    r"""((?<!\\)(\\{1,7}")([A-Za-z0-9_.-]{1,80})\2[ \t]*:[ \t]*\2)([^"\\\r\n]*)(\2)"""
)
# A YAML or ``docker inspect`` style line holding one upper-case name and one value.
_COLON_LINE_RE = re.compile(
    r"(?m)^([ \t]{0,40}(?:- )?([A-Z][A-Z0-9_]{0,80}):[ \t]{1,8})(\S+)(?=[ \t]*(?:#[^\r\n]*)?\r?$)"
)
# A table row: ``| DB_PASSWORD | value |``.
_TABLE_ROW_RE = re.compile(r"(\|[ \t]+([A-Z][A-Z0-9_]{0,80})[ \t]+\|[ \t]+)([^|\s]+)(?=[ \t]*\|)")
# A one-line list under a key: ``"tokens": ["..."]``.
_QUOTED_LIST_RE = re.compile(
    r"""((["'])([A-Za-z0-9_.-]{1,80})\2[ \t]*:[ \t]*\[)([^\[\]\r\n]{0,4000})(\])"""
)
_QUOTED_ITEM_RE = re.compile(r"""(["'])((?:\\.|(?!\1)[^\\\r\n])*)\1""")
# An upper-case assignment whose quoted value runs over several lines.
_MULTILINE_ENV_RE = re.compile(
    r"""(?m)^([ \t]*(?:export[ \t]+)?([A-Z_][A-Z0-9_]{0,80})=(["']))"""
    r"""((?:[^\s"'$<]{1,400}\r?\n){1,60}[^\s"'$<]{0,400})(\3)"""
)
_FLAG_RE = re.compile(
    r"(?<![\w-])(--(?:[a-z0-9]{1,30}-){0,4}(?:token|secret|password|passwd|api-key|apikey)[ \t]+)"
    r"""([^\s"'-][^\s"']*)"""
)
_COOKIE_HEADER_RE = re.compile(r"""(?i)(\b(?:set-)?cookie:[ \t]*)([^\r\n"']+)""")
_COOKIE_PAIR_RE = re.compile(r"(?<![^;\s])([^;=\s]{1,200}=)([^;\s]+)")
_COOKIE_ATTRIBUTES = frozenset({"domain=", "expires=", "max-age=", "path=", "samesite="})

_AUTHORIZATION_HEADER_RE = re.compile(
    r'(?i)(\bauthorization\b["\']?[ \t]*[:=][ \t]*)'
    r'((?:"[^"\r\n]*"|\'[^\'\r\n]*\'|(?:bearer|basic|token)[ \t]+\S+|\S+))'
)

_INLINE_SENSITIVE_KEY_PART = (
    r"[A-Za-z0-9_.-]{0,80}(?:"
    r"authorization|tokens?|secrets?|keys?|apikey|password|passwd|passphrase"
    r"|auth[_-]?json|credentials?|cookie"
    r")[A-Za-z0-9_.-]{0,80}"
)

_INLINE_KV_RE = re.compile(
    rf"(?i)(?<![\w./-])({_INLINE_SENSITIVE_KEY_PART})([ \t]*[:=][ \t]*)"
    r'("[^"\r\n]*"|\'[^\'\r\n]*\'|\S+)'
)

_BEARER_TOKEN_RE = re.compile(r"(?i)(\bbearer[ \t]+)([A-Za-z0-9._~+/=-]{8,})")

# The password may itself hold ``@``: it runs to the last ``@`` of the authority.
_URL_PASSWORD_RE = re.compile(r"""(://)([^:\s/?#@"'$]*):([^\s/?#"']{4,})(?=@)""")

_TRAILING_PUNCT = ",;)]}\"'`"
# What a PEM key block never holds: its presence means source code that names the markers.
_NOT_KEY_BODY_RE = re.compile(r"""["'*()\[\]{}]""")
_URL_PASSWORD_PLACEHOLDERS = frozenset({"changeme", "pass", "password", "token"})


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
    """Return True for filesystem paths like ``/etc/ssl/key.pem`` or ``secrets/prod.yaml``.

    A leading slash alone is not enough: a base64 secret can look like ``/abc/def``.
    """
    if "://" in value:
        return False
    if _RELATIVE_FILE_RE.fullmatch(value):
        return True
    if not _FILE_PATH_RE.fullmatch(value):
        return False
    if value.startswith(("~/", "./", "../", *_PATH_ROOTS)) or value[1:3] == ":\\":
        return True
    return bool(_FILE_EXTENSION_RE.search(value))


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


def _is_env_secret(value: str) -> bool:
    """Decide for a value bound to an upper-case environment name, where code is rare."""
    bare = value.rstrip(",;")
    if _NOT_A_LITERAL_RE.match(value) or _ANGLE_PLACEHOLDER_RE.match(bare) or "…" in value:
        return False
    # A value cut short (``sk-ant-...``) is an example, not a secret.
    first_word = bare.split(" #", 1)[0].rstrip(" \"'")
    if first_word.endswith(("...", "…")) or _CODE_VALUE_RE.fullmatch(bare):
        return False
    return _should_redact_value(value)


def _is_field_secret(key: str, value: str) -> bool:
    """Decide for a quoted JSON or dict field, a list item, a table cell or a flag.

    Punctuation never clears a value; only words, placeholders and paths do.
    """
    if value.startswith(REDACTED):
        return False
    if _is_env_name(key):
        return _is_env_secret(value)
    if _KNOWN_TOKEN_RE.search(value):
        return True
    if " " in value or _PLAIN_WORDS_RE.fullmatch(value):
        return False
    return _is_env_secret(value)


def _is_opaque(value: str) -> bool:
    """Return True for a generated-looking value in text that may be code or prose.

    Source code, identifiers, namespaced keys (``app.state.v1``) and prose are not.
    """
    if _KNOWN_TOKEN_RE.search(value):
        return True
    if not _PLAIN_TOKEN_RE.fullmatch(value) or not _should_redact_value(value):
        return False
    has_digit = any(char.isdigit() for char in value)
    if has_digit and any(char in "!#%^&*+=`@?" for char in value):
        return True
    return any(
        len(part) >= MIN_GENERIC_SECRET_LEN
        and any(char.isdigit() for char in part)
        and any(char.isalpha() for char in part)
        for part in _SEGMENT_RE.split(value)
    )


def _is_env_name(key: str) -> bool:
    """Return True for an upper-case environment variable name."""
    return key == key.upper()


def _redact_bare(raw_value: str, *, env_style: bool) -> str:
    """Mask an unquoted or quoted value, keeping its quotes and trailing punctuation."""
    if raw_value.lstrip("\"'").startswith(REDACTED):  # an earlier pass already masked it
        return raw_value
    _, quote = _strip_matching_quotes(raw_value)
    # An environment value that opens a JSON object or list owns its closing bracket.
    keep_tail = bool(quote) or (env_style and raw_value[:1] in "{[")
    trimmed = raw_value if keep_tail else raw_value.rstrip(_TRAILING_PUNCT)
    if env_style:
        redact = _is_env_secret(raw_value if keep_tail else trimmed)
    else:
        redact = _is_opaque(_strip_matching_quotes(trimmed)[0])
    if not redact:
        return raw_value
    if quote:
        return f"{quote}{REDACTED}{quote}"
    opening = trimmed[0] if trimmed[0] in "\"'`" else ""
    return opening + REDACTED + raw_value[len(trimmed) :]


def _replace_env_line(match: re.Match[str]) -> str:
    prefix, key, eq, raw_val = match.groups()
    if _normalize_key(key) == "AUTHORIZATION" or not _is_sensitive_key(key):
        return match.group(0)
    return f"{prefix}{key}{eq}{_redact_bare(raw_val.strip(), env_style=_is_env_name(key))}"


def _replace_quoted_kv(match: re.Match[str]) -> str:
    prefix, key, value, suffix = match.group(1, 3, 5, 6)
    if not _is_sensitive_key(key) or not _is_field_secret(key, value):
        return match.group(0)
    return f"{prefix}{REDACTED}{suffix}"


def _replace_escaped_kv(match: re.Match[str]) -> str:
    prefix, key, value, suffix = match.group(1, 3, 4, 5)
    if not _is_sensitive_key(key) or not _is_field_secret(key, value):
        return match.group(0)
    return f"{prefix}{REDACTED}{suffix}"


def _replace_colon_line(match: re.Match[str]) -> str:
    prefix, key, value = match.groups()
    if (
        _normalize_key(key) == "AUTHORIZATION"
        or not _is_sensitive_key(key)
        or _COLON_CODE_RE.match(value)
    ):
        return match.group(0)
    return f"{prefix}{_redact_bare(value, env_style=True)}"


def _replace_table_row(match: re.Match[str]) -> str:
    prefix, key, value = match.groups()
    if not _is_sensitive_key(key) or not _is_field_secret(key, value):
        return match.group(0)
    return f"{prefix}{REDACTED}"


def _replace_flag(match: re.Match[str]) -> str:
    prefix, value = match.groups()
    trimmed = value.rstrip(_TRAILING_PUNCT)
    # A template, a truncated example or an already masked value.
    if value.startswith(("{", "<", REDACTED)) or "..." in value:
        return match.group(0)
    # A password flag is followed by the password itself, words or not.
    is_secret = (
        _is_env_secret(trimmed)
        if prefix.rstrip().endswith(("password", "passwd"))
        else _is_field_secret("flag", trimmed)
    )
    if not is_secret:
        return match.group(0)
    return f"{prefix}{REDACTED}{value[len(trimmed) :]}"


def _replace_quoted_list(match: re.Match[str]) -> str:
    prefix, key, items, suffix = match.group(1, 3, 4, 5)
    if not _is_sensitive_key(key):
        return match.group(0)

    def _item(item: re.Match[str]) -> str:
        quote, value = item.groups()
        return f"{quote}{REDACTED}{quote}" if _is_field_secret(key, value) else item.group(0)

    return f"{prefix}{_QUOTED_ITEM_RE.sub(_item, items)}{suffix}"


def _replace_multiline_env(match: re.Match[str]) -> str:
    prefix, key, quote = match.group(1, 2, 5)
    if not _is_sensitive_key(key):
        return match.group(0)
    return f"{prefix}{REDACTED}{quote}"


def _replace_cookie_header(match: re.Match[str]) -> str:
    def _pair(pair: re.Match[str]) -> str:
        name, value = pair.groups()
        if name.lower() in _COOKIE_ATTRIBUTES or not _is_opaque(value):
            return pair.group(0)
        return f"{name}{REDACTED}"

    return match.group(1) + _COOKIE_PAIR_RE.sub(_pair, match.group(2))


def _replace_authorization(match: re.Match[str]) -> str:
    prefix, raw_val = match.groups()
    inner, quote = _strip_matching_quotes(raw_val)
    scheme_match = re.match(r"(?i)^(bearer|basic|token)([ \t]+)(.+)$", inner)
    if scheme_match:
        scheme, sep, token = scheme_match.groups()
        # A variable or placeholder after the scheme is not the credential itself.
        token_text = token.rstrip("\"'" + _TRAILING_PUNCT)
        literal = not any(char in "$<>{}*()" for char in token_text)
        if not literal or not _is_env_secret(token_text):
            return match.group(0)
        masked = f"{scheme}{sep}{REDACTED}"
    else:
        if not _is_opaque(inner.rstrip(_TRAILING_PUNCT)):
            return match.group(0)
        masked = REDACTED
    if quote:
        return f"{prefix}{quote}{masked}{quote}"
    return f"{prefix}{masked}"


def _replace_inline_kv(match: re.Match[str]) -> str:
    key, sep, raw_val = match.groups()
    if _normalize_key(key) == "AUTHORIZATION" or not _is_sensitive_key(key):
        return match.group(0)
    # A cookie header is masked pair by pair; its first pair is not one value.
    if key.lower() in ("cookie", "set-cookie") and "=" in raw_val:
        return match.group(0)
    # "NAME=value" and "NAME: value" are dumps; "NAME = value" is source code.
    # "NAME=value" is a dump; "NAME = value" is source code.
    env_style = _is_env_name(key) and sep == "="
    return f"{key}{sep}{_redact_bare(raw_val, env_style=env_style)}"


def _replace_bearer_token(match: re.Match[str]) -> str:
    prefix, token = match.groups()
    # "Bearer authentication" is prose.
    if not _is_opaque(token.rstrip(".")):
        return match.group(0)
    return f"{prefix}{REDACTED}"


def _scrub_private_keys(text: str) -> str:
    """Mask PEM private keys, including one cut off before its END line. Linear time."""
    out: list[str] = []
    done = 0
    end_search_failed = False
    for begin in _PEM_BEGIN_RE.finditer(text):
        if begin.start() < done:
            continue
        end = None if end_search_failed else _PEM_END_RE.search(text, begin.end())
        if end is None:
            end_search_failed = True
            end = _PEM_BODY_RE.match(text, begin.end())
            if end is None:
                continue
        elif _NOT_KEY_BODY_RE.search(text, begin.end(), end.start()):
            # Code that names both markers, or a cut-off key followed by another one.
            end = _PEM_BODY_RE.match(text, begin.end())
            if end is None:
                continue
        out.append(text[done : begin.start()])
        out.append(REDACTED)
        done = end.end()
    return "".join(out) + text[done:]


def _replace_url_password(match: re.Match[str]) -> str:
    scheme, user, password = match.groups()
    if (
        password in _URL_PASSWORD_PLACEHOLDERS
        or password.startswith("{")
        or _ANGLE_PLACEHOLDER_RE.match(password)
        or _NOT_A_LITERAL_RE.match(password)
    ):
        return match.group(0)
    return f"{scheme}{user}:{REDACTED}"


def scrub_secret_text(text: str) -> str:
    """Mask secret-looking env values, auth JSON fields, and known token prefixes."""
    if not text:
        return text
    result = _scrub_private_keys(text)
    result = _AUTHORIZATION_HEADER_RE.sub(_replace_authorization, result)
    result = _COOKIE_HEADER_RE.sub(_replace_cookie_header, result)
    result = _MULTILINE_ENV_RE.sub(_replace_multiline_env, result)
    result = _ENV_LINE_RE.sub(_replace_env_line, result)
    result = _COLON_LINE_RE.sub(_replace_colon_line, result)
    result = _QUOTED_KV_RE.sub(_replace_quoted_kv, result)
    result = _ESCAPED_KV_RE.sub(_replace_escaped_kv, result)
    result = _QUOTED_LIST_RE.sub(_replace_quoted_list, result)
    result = _TABLE_ROW_RE.sub(_replace_table_row, result)
    result = _FLAG_RE.sub(_replace_flag, result)
    result = _INLINE_KV_RE.sub(_replace_inline_kv, result)
    result = _BEARER_TOKEN_RE.sub(_replace_bearer_token, result)
    result = _KNOWN_TOKEN_RE.sub(REDACTED, result)
    return _URL_PASSWORD_RE.sub(_replace_url_password, result)


# Base64 key lines with real or escaped line breaks.
_KEY_LINES_RE = re.compile(r"(?:(?:[A-Za-z0-9+/=]{16,})?(?:\r?\n|\\[rn]))*(?:[A-Za-z0-9+/=]*\Z)?")
# Held text that stops inside the value of a credential name.
_OPEN_VALUE_RE = re.compile(
    r"""(?i)(?:token|secret|password|passwd|key|authorization)[A-Za-z0-9_]{0,40}["']?"""
    r"""[ \t]{0,8}[:=][ \t]{0,8}["']?[^\s"']{0,4000}$"""
)
# Not a colon: ``Authorization:`` and ``redis:`` are the start of a secret, not a sentence.
_SENTENCE_END_RE = re.compile(r"(?:^|\s)[A-Za-z]{2,30}[.!?…)]{1,3}$")

# What a secret that contains spaces needs earlier on its line: a credential name, a table
# cell or a PEM marker. Without one, no pattern above spans a space, so words are complete.
_SECRET_CONTEXT_RE = re.compile(
    r"(?i)token|secret|key|passw|passphrase|auth|bearer|cookie|credential|pat(?![a-z])|\||-----"
)

# Held text past this size is emitted anyway, so a stream with no line break stays bounded.
_STREAM_HOLD_LIMIT = 64 * 1024


class StreamScrubber:
    """Scrub a text stream whose deltas can cut a secret in two.

    Text is released only up to the last line break, and not inside an open private
    key block. :meth:`flush` releases the rest.
    """

    def __init__(self) -> None:
        self._held = ""
        # Set when the hold limit cut a key block: the rest of the key is dropped.
        self._in_key = False

    def feed(self, delta: str) -> str:
        """Take one delta and return the scrubbed text that is now safe to emit."""
        self._held += delta
        if self._in_key:
            self._drop_key_body()
            if self._in_key:
                return ""
        if len(self._held) > _STREAM_HOLD_LIMIT:
            in_key = False
            for begin in _PEM_BEGIN_RE.finditer(self._held):
                if not _PEM_END_RE.search(self._held, begin.end()):
                    in_key = _PEM_BODY_RE.match(self._held, begin.end()) is not None
            ready = self.flush()
            self._in_key = in_key
            return ready
        if "\n" not in delta:
            return ""
        cut = self._held.rfind("\n") + 1
        for begin in _PEM_BEGIN_RE.finditer(self._held, 0, cut):
            if not _PEM_END_RE.search(self._held, begin.end(), cut):
                cut = self._held.rfind("\n", 0, begin.start()) + 1
                break
        ready, self._held = self._held[:cut], self._held[cut:]
        return scrub_secret_text(ready)

    def _drop_key_body(self) -> None:
        """Discard held key lines, up to the END line or the first text that is not a key."""
        body = _KEY_LINES_RE.match(self._held)
        assert body is not None  # the pattern also matches nothing
        self._held = self._held[body.end() :]
        if end := _PEM_END_RE.match(self._held):
            self._held, self._in_key = self._held[end.end() :], False
        elif self._held and not "-----END ".startswith(self._held[:9]):
            self._in_key = False

    def flush(self, *, keep_open_value: bool = False) -> str:
        """Return everything still held, scrubbed.

        :param keep_open_value: Keep holding text that ends inside a credential's value,
            as when a tool frame lands between its two halves.
        """
        if self._in_key or (keep_open_value and _OPEN_VALUE_RE.search(self._held)):
            return ""
        ready, self._held = self._held, ""
        return scrub_secret_text(ready)

    def flush_if_sentence(self) -> str:
        """Release a held line that ends like a sentence, for a stream that went quiet.

        A token cut in two does not end in a word followed by punctuation.
        """
        return self.flush() if _SENTENCE_END_RE.search(self._held) else ""

    def flush_quiet(self) -> str:
        """Release what a stream that went quiet can show without cutting a secret in two.

        Nothing, if the held line names a credential: ``Summer!`` of a password ends like
        a sentence. Else a finished sentence, else the complete words. The last word stays
        held: it may be the first half of a token.
        """
        if self._in_key or _SECRET_CONTEXT_RE.search(self._held):
            return ""
        if ready := self.flush_if_sentence():
            return ready
        cut = max(self._held.rfind(" "), self._held.rfind("\t")) + 1
        ready, self._held = self._held[:cut], self._held[cut:]
        return scrub_secret_text(ready)


def scrub_acp_payload(value: Any) -> Any:
    """Recursively scrub string leaves in an ACP tool payload (input or output).

    A string bound to a sensitive key (``{"access_token": "..."}``) is masked whole.
    """
    if isinstance(value, str):
        return scrub_secret_text(value)
    if isinstance(value, list):
        out = [scrub_acp_payload(item) for item in value]
        return out if any(new is not old for new, old in zip(out, value, strict=True)) else value
    if isinstance(value, dict):
        out_dict: dict[Any, Any] = {}
        for k, v in value.items():
            sensitive = isinstance(k, str) and _is_sensitive_key(k)
            if sensitive and isinstance(v, str) and _is_field_secret(k, v):
                out_dict[k] = REDACTED
            elif sensitive and isinstance(v, list):
                items = [
                    REDACTED if isinstance(item, str) and _is_field_secret(k, item) else item
                    for item in v
                ]
                out_dict[k] = v if items == v else items
            else:
                out_dict[k] = scrub_acp_payload(v)
        return out_dict if any(out_dict[k] is not v for k, v in value.items()) else value
    return value
