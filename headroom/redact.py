"""Keep API keys and passwords out of logs, errors and responses."""

from __future__ import annotations

import logging
import re
import traceback
from typing import Iterable, List
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

_QUERY_KEYS = ("apikey", "api_key", "apiKey", "token", "password")


def _expand_secrets(secrets: Iterable[str]) -> List[str]:
    out: List[str] = []
    seen = set()
    for secret in secrets or ():
        if not secret:
            continue
        text = str(secret)
        if text not in seen:
            seen.add(text)
            out.append(text)
        enc = quote(text, safe="")
        if enc and enc != text and enc not in seen:
            seen.add(enc)
            out.append(enc)
        # Handle multiline PEM secrets in repr/JSON logs
        if "\n" in text:
            for line in text.splitlines():
                line = line.strip()
                if len(line) >= 16 and not line.startswith("-----") and line not in seen:
                    seen.add(line)
                    out.append(line)
    # Longest first so shorter substrings don't leave fragments.
    out.sort(key=len, reverse=True)
    return out


def scrub(text: str, secrets: Iterable[str] = ()) -> str:
    """Replace known secrets, secret query parameters, and auth headers in `text`."""
    if not text:
        return text
    out = str(text)
    for secret in _expand_secrets(secrets):
        out = out.replace(secret, "***")
    out = re.sub(
        r"(?i)((?:apikey|api_key|token|password)=)([^&\s]+)",
        r"\1***",
        out,
    )
    out = re.sub(
        r"(?i)((?:X-Api-Key|X-Plex-Token|X-Headroom-Token|Authorization|Cookie|Set-Cookie):\s*)([^\r\n]+)",
        r"\1***",
        out,
    )
    # Strip URL userinfo inside arbitrary prose/errors (scheme://user:pass@host)
    out = re.sub(r"(https?://)([^/\s@]+)@", r"\1***@", out)
    return out


def scrub_url(url: str, secrets: Iterable[str] = ()) -> str:
    """Return `url` with userinfo and secret query parameters removed."""
    if not url:
        return url
    parts = urlsplit(str(url))
    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    query = []
    lower_keys = {k.lower() for k in _QUERY_KEYS}
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() in lower_keys:
            query.append((key, "***"))
        else:
            query.append((key, value))
    cleaned = urlunsplit((parts.scheme, netloc, parts.path, urlencode(query), parts.fragment))
    return scrub(cleaned, secrets)


class RedactingFilter(logging.Filter):
    """Logging filter that strips configured secrets from messages and tracebacks."""

    def __init__(self, secrets: Iterable[str] = ()):
        super().__init__()
        self.secrets = _expand_secrets(secrets)  # type: List[str]

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        cleaned = scrub(message, self.secrets)
        if cleaned != message:
            record.msg = cleaned
            record.args = ()
        if record.exc_info and not record.exc_text:
            try:
                record.exc_text = "".join(traceback.format_exception(*record.exc_info))
            except Exception:
                record.exc_text = None
        if record.exc_text:
            cleaned_exc = scrub(record.exc_text, self.secrets)
            if cleaned_exc != record.exc_text:
                record.exc_text = cleaned_exc
            if record.exc_info:
                record.exc_info = None
        if record.stack_info:
            record.stack_info = scrub(record.stack_info, self.secrets)
        return True


def install(secrets: Iterable[str]) -> None:
    root = logging.getLogger()
    expanded = _expand_secrets(secrets)
    # Remove any previous RedactingFilter instances to avoid duplicate stacking.
    root.filters = [f for f in root.filters if not isinstance(f, RedactingFilter)]
    filt = RedactingFilter(expanded)
    root.addFilter(filt)
    for handler in root.handlers:
        handler.filters = [f for f in handler.filters if not isinstance(f, RedactingFilter)]
        handler.addFilter(filt)
