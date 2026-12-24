"""Exception hierarchy of the embedded BYD client.

Every message goes through :func:`redact_text`, because Home Assistant logs
exception messages with loggers this integration does not control.
"""

from __future__ import annotations

from .redaction import redact_text


class BydError(Exception):
    """Base class for every error raised by the client."""

    def __init__(self, message: str, *, code: str = "", endpoint: str = "") -> None:
        """Store a sanitised message plus the cloud code and endpoint."""
        self.code = code
        self.endpoint = endpoint
        super().__init__(redact_text(message))


class BydCryptoError(BydError):
    """A payload could not be encrypted or decrypted."""


class BydPayloadError(BydError):
    """A payload was malformed, oversized or failed validation."""


class BydTransportError(BydError):
    """Network failure, TLS failure or unexpected HTTP status."""


class BydApiError(BydError):
    """The cloud answered with an application level error code."""


class BydAuthenticationError(BydApiError):
    """The cloud refused the account credentials."""


class BydSessionExpiredError(BydApiError):
    """The session is no longer valid; a new login is needed."""


class BydTokenRefreshError(BydSessionExpiredError):
    """The tokens have to be refreshed (code 1030)."""


class BydServerTimeError(BydApiError):
    """The local clock is too far from the server clock (code 1003)."""


class BydServiceBusyError(BydApiError):
    """The backend is overloaded or throttling us (code 1008)."""


class BydDataUnavailableError(BydApiError):
    """The car cannot provide the data now (asleep, offline, no GPS fix)."""


class BydNotSupportedError(BydApiError):
    """The car, region or guest permissions do not allow this request."""


class BydPinError(BydApiError):
    """The control PIN is missing, wrong or temporarily locked."""


class BydCommandError(BydApiError):
    """A remote command was rejected, or never confirmed by the car."""
