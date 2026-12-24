"""Redaction of secrets and personal data in logs, errors and dumps.

Three layers are combined:

* ``redact_sensitive_data`` masks values by key name, recursively;
* ``redact_text`` masks patterns (VIN, e-mail, coordinates, tokens) and the
  literal secrets registered at runtime in free text;
* ``get_logger`` returns loggers that apply both to every record, so a secret
  does not leak because a call site forgot to redact it.
"""

from __future__ import annotations

import logging
import re
import traceback
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Final

REDACTED: Final = "***REDACTED***"

_MAX_DEPTH: Final = 20
_MIN_SECRET_LENGTH: Final = 4

# Compared after lower-casing and dropping "_", "-" and spaces.
_SENSITIVE_KEYS: Final[frozenset[str]] = frozenset(
    {
        # credentials
        "password",
        "passwd",
        "pwd",
        "commandpwd",
        "pin",
        "controlpin",
        "code",
        # tokens, signatures and encrypted blobs
        "token",
        "accesstoken",
        "refreshtoken",
        "signtoken",
        "encrytoken",
        "newtokens",
        "signkey",
        "sign",
        "checkcode",
        "authorization",
        "cookie",
        "setcookie",
        "encrydata",
        "responddata",
        "request",
        "response",
        # account
        "username",
        "identifier",
        "userid",
        "user",
        "email",
        "owneremail",
        "phone",
        "mobile",
        "nickname",
        "clientid",
        "topic",
        # device identity
        "imei",
        "imeimd5",
        "mac",
        "deviceprofile",
        # vehicle identity
        "vin",
        "vinlist",
        "autoplate",
        "plate",
        "licenseplate",
        "autoalias",
        "serialnumber",
        "uniqueid",
        "title",
        # position
        "gps",
        "gpsinfo",
        "latitude",
        "longitude",
        "lat",
        "lon",
        "lng",
        "location",
        "address",
    }
)

# ``code`` also names the harmless status code in BYD answers.
_STATUS_CODE_RE: Final = re.compile(r"-?\d{1,4}\Z")

_VIN_RE: Final = re.compile(
    r"(?<![A-Za-z0-9])(?=[A-HJ-NPR-Za-hj-npr-z]*\d)[A-HJ-NPR-Za-hj-npr-z0-9]{17}(?![A-Za-z0-9])"
)
_EMAIL_RE: Final = re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}")
_HEX_TOKEN_RE: Final = re.compile(r"(?<![0-9A-Za-z])[0-9A-Fa-f]{32,}(?![0-9A-Za-z])")
# Mixed case plus a digit, so that file paths in tracebacks stay readable.
_B64_TOKEN_RE: Final = re.compile(
    r"(?<![\w+/=-])(?=[\w+/-]*[a-z])(?=[\w+/-]*[A-Z])(?=[\w+/-]*\d)[\w+/-]{40,}={0,2}"
    r"(?![\w+/=-])"
)
_KEY_VALUE_RE: Final = re.compile(
    r"""(?ix)
    (["']?\b(?:password|passwd|pwd|commandpwd|control_?pin|pin
        |(?:access|refresh|sign|encry)?_?token|sign_?key|authorization|cookie
        |lat(?:itude)?|lon(?:gitude)?|lng|vin|user_?name|identifier)\b["']?
        \s*[=:]\s*)
    ("[^"]*"|'[^']*'|[^\s,;&)}\]]+)
    """
)
_COORDINATES_RE: Final = re.compile(
    r"(?<![\d.])-?\d{1,2}\.\d{4,}\s*[,;/ ]\s*-?\d{1,3}\.\d{4,}(?![\d.])"
)

_secrets: dict[str, int] = {}
_secrets_re: re.Pattern[str] | None = None


def _rebuild_secrets_pattern() -> None:
    global _secrets_re  # noqa: PLW0603 - module level registry by design
    if not _secrets:
        _secrets_re = None
        return
    ordered = sorted(_secrets, key=len, reverse=True)
    _secrets_re = re.compile(
        "|".join(rf"(?<![A-Za-z0-9]){re.escape(item)}(?![A-Za-z0-9])" for item in ordered)
    )


def register_secrets(values: Iterable[str | None]) -> tuple[str, ...]:
    """Mask these literal values in every log line; return the ones added."""
    added = tuple(v for v in values if v and len(v) >= _MIN_SECRET_LENGTH)
    for value in added:
        _secrets[value] = _secrets.get(value, 0) + 1
    _rebuild_secrets_pattern()
    return added


def unregister_secrets(values: Iterable[str]) -> None:
    """Forget literals added by :func:`register_secrets`."""
    for value in values:
        count = _secrets.get(value, 0)
        if count <= 1:
            _secrets.pop(value, None)
        else:
            _secrets[value] = count - 1
    _rebuild_secrets_pattern()


def redact_text(text: str) -> str:
    """Mask secrets and personal data in free text."""
    if not text:
        return text
    if _secrets_re is not None:
        text = _secrets_re.sub(REDACTED, text)
    text = _KEY_VALUE_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", text)
    text = _EMAIL_RE.sub(REDACTED, text)
    text = _COORDINATES_RE.sub(REDACTED, text)
    text = _HEX_TOKEN_RE.sub(REDACTED, text)
    text = _VIN_RE.sub(REDACTED, text)
    return _B64_TOKEN_RE.sub(REDACTED, text)


def _is_sensitive(key: str, value: Any) -> bool:
    normalized = re.sub(r"[_\-\s]", "", key).lower()
    if normalized not in _SENSITIVE_KEYS:
        return False
    if normalized == "code":
        return _STATUS_CODE_RE.match(str(value)) is None
    return True


def redact_sensitive_data(data: Any, *, _depth: int = 0) -> Any:
    """Return a copy of *data* with secrets and personal data masked.

    Works on any mix of mappings, sequences and scalars. ``None`` and empty
    values under a sensitive key are kept: "not configured" is useful in a
    bug report and reveals nothing.
    """
    if _depth > _MAX_DEPTH:
        return "<max-depth>"
    if data is None or isinstance(data, (bool, int, float)):
        return data
    if isinstance(data, str):
        return redact_text(data)
    if isinstance(data, datetime):
        return data.isoformat()
    if isinstance(data, (bytes, bytearray)):
        return f"<{len(data)} bytes>"
    if isinstance(data, Mapping):
        result: dict[str, Any] = {}
        for key, value in data.items():
            name = str(key)
            if value not in (None, "", [], {}) and _is_sensitive(name, value):
                result[redact_text(name)] = REDACTED
            else:
                # some answers use the VIN itself as the key
                result[redact_text(name)] = redact_sensitive_data(value, _depth=_depth + 1)
        return result
    if isinstance(data, (list, tuple, set, frozenset)):
        return [redact_sensitive_data(item, _depth=_depth + 1) for item in data]
    return f"<{type(data).__name__}>"


class SensitiveDataFilter(logging.Filter):
    """Redact the final text of a record, traceback included."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite the record in place; never drops it."""
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a bad log call must not break the caller
            message = str(record.msg)
        record.msg = redact_text(message)
        record.args = None
        if record.exc_info and record.exc_info[0] is not None:
            record.exc_text = redact_text("".join(traceback.format_exception(*record.exc_info)))
            # handlers would otherwise format the unredacted exception again
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = redact_text(record.exc_text)
        return True


_FILTER: Final = SensitiveDataFilter()


def get_logger(name: str) -> logging.Logger:
    """Return the logger *name* with the redaction filter attached.

    Filters on a logger do not apply to its children, so every module has to
    ask for its own logger here instead of using ``logging.getLogger``.
    """
    logger = logging.getLogger(name)
    logger.addFilter(_FILTER)
    return logger
