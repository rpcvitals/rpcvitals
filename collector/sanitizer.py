"""Zero-dependency secret & PII sanitizer for RPCVitals outputs (NR-06).

Every probe result, Markdown export, and persisted JSON document MUST pass through
`sanitize_record()` / `sanitize_text()` before leaving the process. Matching
secrets are replaced with `<REDACTED>`; public demo paths (`/v2/demo`) and the
neutral contact domains (`rpcvitals.com`, `example.com`) are preserved.
"""

from __future__ import annotations

import re
import urllib.parse
from typing import Any, Iterable

REDACTED = "<REDACTED>"

ALLOWED_EMAIL_DOMAINS = ("rpcvitals.com", "example.com")

SENSITIVE_KEY_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "api-key",
        "x-api-key",
        "key",
        "token",
        "access_token",
        "auth_token",
        "secret",
        "client_secret",
        "password",
        "passwd",
        "authorization",
        "proxy-authorization",
        "proxy_authorization",
        "bearer",
        "globalping_token",
    }
)

# Ordered: structural patterns (userinfo, headers) run before token-shape patterns
# so that e.g. an Authorization header value is redacted as a whole.
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@\"'<>]+@")

_AUTH_HEADER = re.compile(
    r"(?i)(\b(?:proxy[-_])?authorization[\"']?\s*[:=]\s*[\"']?)[^\"'\r\n,;}]+"
)

_API_KEY_HEADER = re.compile(r"(?i)(\bx-api-key[\"']?\s*[:=]\s*[\"']?)[^\"'\s,;}]+")

_SECRET_PARAM = (
    r"(?:api[_-]?key|apikey|key|dkey|token|access[_-]?token|auth[_-]?token|secret|client[_-]?secret"
    r"|password|passwd|sig|signature|x-amz-signature|x-amz-credential|x-goog-signature)"
)
_SECRET_PARAM_NAME = re.compile(r"(?i)" + _SECRET_PARAM)

_QUERY_SECRET = re.compile(r"(?i)(?<![a-z0-9_])(" + _SECRET_PARAM + r"=)[^&#\s\"'<>]+")

# Percent-encoded parameter names / separators (``api%5Fkey=``, ``%74oken=``, ``api_key%3D``) dodge the plain
# pattern above: the name is decoded locally (up to 3 layers) and the value erased when it names a secret.
_ENCODED_PARAM = re.compile(
    r"(?:(?<=%[0-9A-Fa-f]{2})|(?<![A-Za-z0-9_.~%-]))"
    r"((?:[A-Za-z0-9_.~-]|%(?!3[Dd]|2[36])[0-9A-Fa-f]{2})+)(=|%3[Dd])"
    r"((?:%(?!2[36])[0-9A-Fa-f]{2}|[^&#%\s\"'<>])+)"
)

_BEARER = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{4,}")

_PATH_V2 = re.compile(r"(/v2/)(?!demo(?:[/?#\s\"'<>]|$))[A-Za-z0-9_-]{4,}")
_PATH_V3 = re.compile(r"(/v3/)[A-Za-z0-9_-]{4,}")
_PATH_RPC = re.compile(r"(/rpc/)[A-Za-z0-9_-]{16,}")
_PATH_LONG_HEX = re.compile(r"(/)[0-9a-fA-F]{32,}(?=[/?#\s\"'<>]|$)")
_PATH_UUID = re.compile(r"(/)[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}(?=[/?#\s\"'<>]|$)")

_TOKEN_SHAPES = (
    re.compile(r"\bk_[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgh[osu]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
)

_EMAIL = re.compile(
    r"(?i)(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+"
    r"@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})\b"
)


def _unquote_deep(text: str, layers: int = 3) -> str:
    for _ in range(layers):
        decoded = urllib.parse.unquote(text)
        if decoded == text:
            break
        text = decoded
    return text


def _encoded_param_repl(m: re.Match[str]) -> str:
    name, sep = m.group(1), m.group(2)
    key = re.split(r"[&?;/#=\s]", _unquote_deep(name))[-1]
    if ("%" in name or sep != "=") and _SECRET_PARAM_NAME.fullmatch(key):
        return name + sep + REDACTED
    # Multi-layer encoding (``%2526api%255Fkey%253D...``) hides a secret pair inside a value or a name.
    if "%" in m.group(0) and _QUERY_SECRET.search(_unquote_deep(m.group(0))):
        return REDACTED if _QUERY_SECRET.search(_unquote_deep(name) + "=x") else name + sep + REDACTED
    return m.group(0)


def _email_repl(m: re.Match[str]) -> str:
    domain = m.group(1).lower()
    for allowed in ALLOWED_EMAIL_DOMAINS:
        if domain == allowed or domain.endswith("." + allowed):
            return m.group(0)
    return REDACTED


def sanitize_text(text: str) -> str:
    """Redact API keys, tokens, auth headers, URL secrets, and personal emails in free text."""
    if not isinstance(text, str) or not text:
        return text
    out = _URL_USERINFO.sub(lambda m: m.group(1) + REDACTED + "@", text)
    out = _AUTH_HEADER.sub(lambda m: m.group(1) + REDACTED, out)
    out = _API_KEY_HEADER.sub(lambda m: m.group(1) + REDACTED, out)
    out = _QUERY_SECRET.sub(lambda m: m.group(1) + REDACTED, out)
    if "%" in out:
        out = _ENCODED_PARAM.sub(_encoded_param_repl, out)
    out = _BEARER.sub(lambda m: m.group(1) + " " + REDACTED, out)
    out = _PATH_V2.sub(lambda m: m.group(1) + REDACTED, out)
    out = _PATH_V3.sub(lambda m: m.group(1) + REDACTED, out)
    out = _PATH_RPC.sub(lambda m: m.group(1) + REDACTED, out)
    out = _PATH_LONG_HEX.sub(lambda m: m.group(1) + REDACTED, out)
    out = _PATH_UUID.sub(lambda m: m.group(1) + REDACTED, out)
    for pat in _TOKEN_SHAPES:
        out = pat.sub(REDACTED, out)
    out = _EMAIL.sub(_email_repl, out)
    return out


def sanitize_url(url: str) -> str:
    """Redact credentials embedded in an endpoint URL (userinfo, query keys, key path segments)."""
    if not isinstance(url, str) or not url:
        return url
    return sanitize_text(url.strip())


_ANY_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s\"'<>]+")


def _url_fragments(url: str) -> set[str]:
    """Every recognisable piece of a request URL that may carry a credential (raw and percent-decoded)."""
    frags = {url}
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return frags
    path = parts.path if len(parts.path.strip("/")) >= 6 else ""
    frags.update((parts.netloc, parts.hostname or "", path, parts.query, parts.fragment))
    frags.update(seg for seg in parts.path.split("/") if len(seg) >= 8)
    frags.update(_unquote_deep(f) for f in list(frags))
    return {f for f in frags if f and len(f) >= 4}


def sanitize_error_text(text: str, known_urls: Iterable[str] | None = None) -> str:
    """Strip request URLs and their credentials from an error message / stack trace.

    Every URL is cut down to ``scheme://host``; then every fragment of ``known_urls`` (URL, netloc, host,
    key-bearing path, segments, query; raw and decoded) becomes ``<endpoint>``; the result then runs through
    ``sanitize_text`` (auth headers, query/path secrets, token shapes, emails)."""
    if not isinstance(text, str) or not text:
        return text

    def _host_only(m: re.Match[str]) -> str:
        try:
            parts = urllib.parse.urlsplit(m.group(0))
            return f"{parts.scheme}://{parts.hostname}" if parts.hostname else "<endpoint>"
        except ValueError:
            return "<endpoint>"

    # Cut URLs first (keeps userinfo/path structure intact for urlsplit), then erase known fragments elsewhere.
    text = _ANY_URL.sub(_host_only, text)
    frags: set[str] = set()
    for url in known_urls or ():
        if isinstance(url, str) and url.strip():
            frags |= _url_fragments(url.strip())
    for frag in sorted(frags, key=len, reverse=True):
        text = text.replace(frag, "<endpoint>")
    return sanitize_text(text)


def _is_sensitive_key(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    norm = key.strip().lower()
    return norm in SENSITIVE_KEY_NAMES or norm.endswith(("_api_key", "_token", "_secret", "_password"))


def sanitize_record(obj: Any) -> Any:
    """Recursively sanitize JSON-like structures; values under sensitive keys are fully redacted."""
    if isinstance(obj, str):
        return sanitize_text(obj)
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            clean_key = sanitize_text(k) if isinstance(k, str) else k
            if _is_sensitive_key(k) and v not in (None, "", [], {}):
                out[clean_key] = REDACTED
            else:
                out[clean_key] = sanitize_record(v)
        return out
    if isinstance(obj, list):
        return [sanitize_record(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(sanitize_record(v) for v in obj)
    return obj


def contains_secret(text: str) -> bool:
    """Return True if `text` contains anything `sanitize_text()` would redact."""
    if not isinstance(text, str) or not text:
        return False
    return sanitize_text(text) != text
