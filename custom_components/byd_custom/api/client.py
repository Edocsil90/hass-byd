"""Asynchronous client of the BYD overseas cloud.

One :class:`BydClient` serves one account: it logs in, signs and encrypts the
requests, keeps the session alive, runs the MQTT push channel and executes
remote commands.

Protocol knowledge comes from pyBYD (MIT, (c) 2026 Joel Kåberg), see NOTICE.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import ssl
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from enum import StrEnum
from functools import partial
from typing import Any, Final
from urllib.parse import urlsplit

import aiohttp

from .crypto import (
    BangcleCodec,
    aes_decrypt_hex,
    aes_encrypt_hex,
    compute_checkcode,
    login_key,
    md5_hex,
    pin_hash,
    sign_fields,
)
from .exceptions import (
    BydApiError,
    BydAuthenticationError,
    BydCommandError,
    BydCryptoError,
    BydDataUnavailableError,
    BydError,
    BydNotSupportedError,
    BydPayloadError,
    BydPinError,
    BydServerTimeError,
    BydServiceBusyError,
    BydSessionExpiredError,
    BydTokenRefreshError,
    BydTransportError,
)
from .models import (
    CRITICAL_COMMANDS,
    PERMISSION_CONTROL,
    PERMISSION_LOCATION,
    Capabilities,
    Charging,
    Command,
    Gps,
    Hvac,
    Realtime,
    Vehicle,
    is_realtime_ready,
    parse_json,
    sanitize_payload,
)
from .mqtt import MqttConnection, MqttListener, parse_broker
from .redaction import get_logger, redact_sensitive_data, register_secrets, unregister_secrets

_LOGGER = get_logger(__name__)

#: The official app cuts passwords here, when the account is created and at login.
PASSWORD_MAX_LENGTH: Final = 21

_ALLOWED_DOMAIN: Final = ".byd.auto"
_USER_AGENT: Final = "okhttp/4.12.0"
_REQUEST_TIMEOUT: Final = aiohttp.ClientTimeout(total=30, connect=10)
_MAX_RESPONSE_BYTES: Final = 4_000_000

_SESSION_TTL: Final = 12 * 3600.0
_CLOCK_DRIFT_MS: Final = 30_000
_MQTT_WAIT: Final = 10.0
_READ_POLL_DELAYS: Final = (1.5,) * 10
_COMMAND_POLL_DELAYS: Final = (1.0, 0.5, 0.5, 2.0, 2.0, 2.0, 5.0, 5.0, 5.0, 10.0)
_COMMAND_BUSY_RETRIES: Final = 3
_COMMAND_BUSY_DELAY: Final = 5.0
_BUSY_PROBE_COOLDOWN: Final = 60.0
_BUSY_LOGIN_COOLDOWN: Final = 600.0

_ERRORS: Final[Mapping[str, type[BydApiError]]] = {
    "1030": BydTokenRefreshError,
    "1003": BydServerTimeError,
    "1002": BydSessionExpiredError,
    "1011": BydSessionExpiredError,
    "3001": BydSessionExpiredError,
    "3003": BydSessionExpiredError,
    "1001": BydNotSupportedError,
    "8002": BydNotSupportedError,
    "1008": BydServiceBusyError,
    "6002": BydDataUnavailableError,
    "6051": BydDataUnavailableError,
    "5005": BydPinError,
    "5006": BydPinError,
    "5011": BydPinError,
}
_COMMAND_ERRORS: Final[Mapping[str, type[BydApiError]]] = {
    **_ERRORS,
    # on the control endpoints these mean that the command was turned down
    "1001": BydCommandError,
    "1009": BydCommandError,
}

_USER_OWNER: Final = "0"
_USER_GUEST: Final = "1"
_CODE_GUEST_NOT_DECLARED: Final = "1001"
_CODE_NOT_A_GUEST: Final = "8003"


class UpdateKind(StrEnum):
    """What an MQTT push contains."""

    REALTIME = "realtime"  # a complete reading
    STATUS = "status"  # only the telemetry that changed
    CLIMATE = "climate"
    CHARGING = "charging"


UpdateCallback = Callable[[str, UpdateKind, Mapping[str, Any]], None]


@dataclass(frozen=True, slots=True)
class BydConfig:
    """Account and device settings. Credentials are kept out of ``repr``."""

    username: str = field(repr=False)
    password: str = field(repr=False)
    base_url: str
    country_code: str
    language: str
    time_zone: str
    device_id: str = field(repr=False)
    control_pin: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """Cut the password like the app does and check the server address."""
        object.__setattr__(self, "password", self.password[:PASSWORD_MAX_LENGTH])
        url = urlsplit(self.base_url)
        if (
            url.scheme != "https"
            or not (url.hostname or "").endswith(_ALLOWED_DOMAIN)
            or url.username
            or url.port not in (None, 443)
        ):
            raise ValueError("The server must be an https address of byd.auto")


def new_device_id() -> str:
    """Return a random device identifier for this installation."""
    return secrets.token_hex(16).upper()


# What a phone running the official app would declare about itself.
_APP: Final[Mapping[str, str]] = {
    "ostype": "and",
    "imei": "BANGCLE01234",
    "mac": "00:00:00:00:00:00",
    "model": "POCO F1",
    "sdk": "35",
    "mod": "Xiaomi",
}
_APP_VERSION: Final = "3.6.0"
_APP_INNER_VERSION: Final = "363"
_TBOX_VERSION: Final = "3"


@dataclass(slots=True)
class _Session:
    user_id: str = field(repr=False)
    sign_token: str = field(repr=False)
    encry_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    created: float = field(default_factory=time.monotonic)

    @property
    def content_key(self) -> str:
        return md5_hex(self.encry_token)

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.created >= _SESSION_TTL


@dataclass(eq=False, slots=True)
class _Waiter:
    vin: str
    serial: str
    event: str | None
    future: asyncio.Future[dict[str, Any]]


_CLIMATE_SECTION: Final = "airStatusDto"
_CHARGE_SECTION: Final = "chargeStatusDto"
# These describe schedules, with keys that clash with telemetry.
_IGNORED_SECTIONS: Final = frozenset({"smartChargeDto", "smartJourneyDto"})


def flatten_status_push(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Merge the sections of a ``vehicleStatusPush`` into one flat dict."""
    merged: dict[str, Any] = {}
    for name, section in payload.items():
        if name.endswith("Dto") and name not in _IGNORED_SECTIONS and isinstance(section, Mapping):
            merged.update((key, value) for key, value in section.items() if value is not None)
    if merged:
        for key in ("time", "timestamp"):
            if payload.get(key) is not None:
                merged.setdefault(key, payload[key])
    return merged


def _command_result(data: Mapping[str, Any]) -> bool | None:
    """Return True/False for a finished command, ``None`` while pending."""

    def number(key: str) -> int | None:
        try:
            return int(data[key])
        except (KeyError, TypeError, ValueError):
            return None

    # battery heating reports "not needed" and "conditions not met" on the side
    if number("batteryHeatResult") in (2, 6):
        return False
    state = number("controlState")
    if state:
        return state == 1
    result = number("res")
    if result is None or result < 2:  # 1: received, still running
        return None
    return result in (2, 4)


def _message_of(data: Mapping[str, Any]) -> str:
    return str(data.get("message") or data.get("msg") or "")[:120]


class BydClient:
    """Client of one BYD account."""

    def __init__(
        self,
        config: BydConfig,
        http: aiohttp.ClientSession,
        *,
        ssl_context: ssl.SSLContext | None = None,
        on_update: UpdateCallback | None = None,
    ) -> None:
        """Create the client; without *ssl_context* the push channel stays off."""
        self._config = config
        self._http = http
        self._on_update = on_update
        self._codec = BangcleCodec()
        self._session: _Session | None = None
        self._login_lock = asyncio.Lock()
        self._clock_offset_ms = 0
        self._vehicles: dict[str, Vehicle] = {}
        self._capabilities: dict[str, Capabilities] = {}
        self._guests: dict[str, bool] = {}
        self._user_type_settled: set[tuple[str, str]] = set()
        self._waiters: list[_Waiter] = []
        self._command_locks: dict[str, asyncio.Lock] = {}
        self._pin_rejected: str | None = None
        self._busy_probe_after = 0.0
        self._broker: str | None = None
        self._static_secrets = register_secrets(
            (config.username, config.password, config.control_pin, config.device_id)
        )
        self._session_secrets: tuple[str, ...] = ()
        self._mqtt: MqttListener | None = None
        if ssl_context is not None:
            self._mqtt = MqttListener(
                ssl_context=ssl_context,
                get_connection=self._mqtt_connection,
                on_payload=self._on_mqtt_payload,
                on_refused=self._on_mqtt_refused,
            )

    # ----------------------------------------------------------------------
    # Life cycle
    # ----------------------------------------------------------------------

    async def start(self) -> None:
        """Load the codec tables without blocking the event loop."""
        await asyncio.get_running_loop().run_in_executor(None, self._codec.load)

    def start_push(self) -> None:
        """Start listening to the MQTT push channel."""
        if self._mqtt is not None:
            self._mqtt.start()

    async def close(self) -> None:
        """Stop the push channel and forget every secret."""
        if self._mqtt is not None:
            await self._mqtt.stop()
        for waiter in self._waiters:
            waiter.future.cancel()
        self._waiters.clear()
        self._session = None
        unregister_secrets(self._session_secrets + self._static_secrets)
        self._session_secrets = self._static_secrets = ()

    @property
    def push_connected(self) -> bool:
        """Whether the push channel is up."""
        return self._mqtt is not None and self._mqtt.connected

    @property
    def push_enabled(self) -> bool:
        """Whether the push channel is configured."""
        return self._mqtt is not None

    @property
    def pin_configured(self) -> bool:
        """Whether a control PIN was given."""
        return bool(self._config.control_pin)

    @property
    def pin_rejected(self) -> str | None:
        """The code with which the cloud refused the PIN, if it did."""
        return self._pin_rejected

    # ----------------------------------------------------------------------
    # Transport
    # ----------------------------------------------------------------------

    def _now_ms(self) -> int:
        return int(time.time() * 1000) + self._clock_offset_ms

    def _sync_clock(self, date_header: str | None) -> None:
        if not date_header:
            return
        try:
            server_ms = int(parsedate_to_datetime(date_header).timestamp() * 1000)
        except (TypeError, ValueError):
            return
        drift = server_ms - int(time.time() * 1000)
        self._clock_offset_ms = drift if abs(drift) > _CLOCK_DRIFT_MS else 0

    async def _post(self, endpoint: str, outer: Mapping[str, Any]) -> dict[str, Any]:
        """Send one envelope and return the decoded answer.

        Redirects are refused, certificates are always validated and the size
        of the answer is limited. Bodies never end up in an error message.
        """
        envelope = self._codec.encode(json.dumps(outer, separators=(",", ":")))
        _LOGGER.debug("POST %s", endpoint)
        try:
            async with self._http.post(
                f"{self._config.base_url}{endpoint}",
                data=json.dumps({"request": envelope}),
                headers={
                    "accept-encoding": "identity",
                    "content-type": "application/json; charset=UTF-8",
                    "user-agent": _USER_AGENT,
                },
                ssl=True,
                allow_redirects=False,
                timeout=_REQUEST_TIMEOUT,
            ) as response:
                self._sync_clock(response.headers.get("Date"))
                if response.status != 200:
                    raise BydTransportError(
                        f"HTTP {response.status} from {endpoint}",
                        code=str(response.status),
                        endpoint=endpoint,
                    )
                body = bytearray()
                async for chunk in response.content.iter_chunked(65_536):
                    body += chunk
                    if len(body) > _MAX_RESPONSE_BYTES:
                        raise BydPayloadError("Answer too large", endpoint=endpoint)
        except TimeoutError as exc:
            raise BydTransportError(f"Timeout on {endpoint}", endpoint=endpoint) from exc
        except aiohttp.ClientError as exc:
            raise BydTransportError(
                f"Request to {endpoint} failed: {type(exc).__name__}", endpoint=endpoint
            ) from exc

        try:
            wrapper = parse_json(body.decode())
        except UnicodeDecodeError as exc:
            raise BydPayloadError(f"Answer from {endpoint} is not text") from exc
        encoded = wrapper.get("response") if isinstance(wrapper, dict) else None
        if not isinstance(encoded, str) or not encoded.strip():
            raise BydPayloadError(f"Answer from {endpoint} has no payload", endpoint=endpoint)
        decoded = self._codec.decode(encoded).strip()
        if decoded.startswith(("F{", "F[")):  # stray prefix seen in some answers
            decoded = decoded[1:]
        result = sanitize_payload(parse_json(decoded))
        if not isinstance(result, dict):
            raise BydPayloadError(f"Unexpected answer from {endpoint}", endpoint=endpoint)
        return result

    def _inner(self, *, vin: str | None = None, serial: str | None = None) -> dict[str, str]:
        inner = {
            "deviceType": "0",
            "imeiMD5": self._config.device_id,
            "networkType": "wifi",
            "random": secrets.token_hex(16).upper(),
            "timeStamp": str(self._now_ms()),
            "version": _APP_INNER_VERSION,
        }
        if vin:
            inner["vin"] = vin
        if serial:
            inner["requestSerial"] = serial
        return inner

    async def _call(
        self,
        session: _Session,
        endpoint: str,
        inner: Mapping[str, str],
        *,
        user_type: str | None = None,
        errors: Mapping[str, type[BydApiError]] = _ERRORS,
    ) -> Any:
        """Send one request with the tokens of *session*."""
        config = self._config
        timestamp = str(self._now_ms())
        content_key = session.content_key
        signed = {
            **inner,
            "countryCode": config.country_code,
            "identifier": session.user_id,
            "imeiMD5": config.device_id,
            "language": config.language,
            "reqTimestamp": timestamp,
        }
        if user_type is not None:
            signed["userType"] = user_type
        outer: dict[str, Any] = {
            "countryCode": config.country_code,
            "encryData": aes_encrypt_hex(json.dumps(inner, separators=(",", ":")), content_key),
            "identifier": session.user_id,
            "imeiMD5": config.device_id,
            "language": config.language,
            "reqTimestamp": timestamp,
            "sign": sign_fields(signed, md5_hex(session.sign_token)),
            **_APP,
            "serviceTime": str(int(time.time() * 1000)),
        }
        if user_type is not None:
            outer["userType"] = user_type
        outer["checkcode"] = compute_checkcode(outer)

        answer = await self._post(endpoint, outer)
        code = str(answer.get("code", ""))
        if code != "0":
            raise errors.get(code, BydApiError)(
                f"{endpoint} failed: code={code} {_message_of(answer)}".rstrip(),
                code=code,
                endpoint=endpoint,
            )
        data = answer.get("respondData")
        if not isinstance(data, str) or not data:
            return {}
        plain = aes_decrypt_hex(data, content_key)
        if not plain.strip():
            return {}
        result = sanitize_payload(parse_json(plain))
        _LOGGER.debug("Answer of %s: %s", endpoint, redact_sensitive_data(result))
        return result

    async def _vehicle_call(
        self,
        session: _Session,
        endpoint: str,
        make_inner: Callable[[], Mapping[str, str]],
        vin: str,
        *,
        errors: Mapping[str, type[BydApiError]] = _ERRORS,
    ) -> dict[str, Any]:
        """Send a request to the car, declaring whether the account is a guest.

        An account the car was shared with has to say so, and the owner has to
        say the opposite. The vehicle list gives a first guess; an answer that
        means "wrong user type" corrects it, once.
        """
        guest = self._guests.get(vin, False)

        async def send(as_guest: bool) -> dict[str, Any]:
            data = await self._call(
                session,
                endpoint,
                make_inner(),
                user_type=_USER_GUEST if as_guest else _USER_OWNER,
                errors=errors,
            )
            return data if isinstance(data, dict) else {}

        try:
            return await send(guest)
        except BydSessionExpiredError:
            raise
        except BydApiError as first:
            wrong, inverse = _CODE_GUEST_NOT_DECLARED, _CODE_NOT_A_GUEST
            if guest:
                wrong, inverse = inverse, wrong
            if first.code != wrong or (vin, endpoint) in self._user_type_settled:
                raise
            try:
                data = await send(not guest)
            except BydSessionExpiredError:
                raise
            except BydApiError as second:
                if second.code == inverse:
                    # refused both ways: it was never about the user type
                    self._user_type_settled.add((vin, endpoint))
                    raise first from None
                self._guests[vin] = not guest
                raise
            self._guests[vin] = not guest
            return data

    # ----------------------------------------------------------------------
    # Session
    # ----------------------------------------------------------------------

    async def login(self) -> None:
        """Log in and replace the session."""
        async with self._login_lock:
            await self._login()

    async def _login(self) -> None:
        for attempt in range(2):
            answer = await self._post("/app/account/login", self._login_envelope())
            code = str(answer.get("code", ""))
            if code == "0":
                break
            # the first answer has just corrected the clock offset
            if code == "1003" and attempt == 0:
                continue
            error = _ERRORS.get(code, BydAuthenticationError)
            if not issubclass(error, (BydServerTimeError, BydServiceBusyError)):
                error = BydAuthenticationError
            raise error(
                f"Login refused: code={code} {_message_of(answer)}".rstrip(),
                code=code,
                endpoint="/app/account/login",
            )
        data = answer.get("respondData")
        if not isinstance(data, str) or not data:
            raise BydPayloadError("The login answer has no payload")
        inner = parse_json(aes_decrypt_hex(data, login_key(self._config.password)))
        self._store_session(sanitize_payload(inner))
        _LOGGER.debug("Logged in")

    def _login_envelope(self) -> dict[str, Any]:
        config = self._config
        timestamp = str(self._now_ms())
        inner = {
            "agreeStatus": "0",
            "agreementType": "[1,2]",
            "appInnerVersion": _APP_INNER_VERSION,
            "appVersion": _APP_VERSION,
            "deviceName": f"{_APP['mod'].upper()}{_APP['model']}",
            "deviceType": "0",
            "imeiMD5": config.device_id,
            "isAuto": "1",
            "mobileBrand": _APP["mod"].upper(),
            "mobileModel": _APP["model"],
            "networkType": "wifi",
            "osType": "15",
            "osVersion": "35",
            "random": secrets.token_hex(16).upper(),
            "softType": "0",
            "timeStamp": timestamp,
            "timeZone": config.time_zone,
        }
        login = {
            "countryCode": config.country_code,
            "functionType": "pwdLogin",
            "identifier": config.username,
            "identifierType": "0",
            "language": config.language,
            "reqTimestamp": timestamp,
        }
        outer: dict[str, Any] = {
            "countryCode": config.country_code,
            "encryData": aes_encrypt_hex(
                json.dumps(inner, separators=(",", ":")), login_key(config.password)
            ),
            "functionType": "pwdLogin",
            "identifier": config.username,
            "identifierType": "0",
            "imeiMD5": config.device_id,
            "isAuto": "1",
            "language": config.language,
            "reqTimestamp": timestamp,
            "sign": sign_fields({**inner, **login}, md5_hex(config.password)),
            # The protocol requires the password here. Only TLS protects it.
            "signKey": config.password,
            **_APP,
            "serviceTime": str(int(time.time() * 1000)),
        }
        outer["checkcode"] = compute_checkcode(outer)
        return outer

    def _store_session(self, payload: Any, *, previous: _Session | None = None) -> None:
        """Validate the tokens of a login or refresh answer and keep them."""
        data = payload if isinstance(payload, dict) else {}

        def section(name: str) -> dict[str, Any]:
            value = data.get(name)
            return value if isinstance(value, dict) else {}

        new, old = section("newTokens"), section("token")
        # login: tokens in "token"; refresh: in "newTokens" or at the top level
        source = old or (new if new.get("signToken") else data)

        def text(value: Any) -> str:
            return str(value) if isinstance(value, (str, int)) and value else ""

        session = _Session(
            user_id=text(source.get("userId")) or (previous.user_id if previous else ""),
            sign_token=text(source.get("signToken")),
            encry_token=text(source.get("encryToken")),
            refresh_token=text(new.get("refreshToken"))
            or text(source.get("refreshToken"))
            or (previous.refresh_token if previous else ""),
        )
        if not (session.user_id and session.sign_token and session.encry_token):
            raise BydPayloadError("The answer has no session tokens")
        unregister_secrets(self._session_secrets)
        self._session_secrets = register_secrets(
            (session.user_id, session.sign_token, session.encry_token, session.refresh_token)
        )
        self._session = session

    async def _ensure_session(self) -> _Session:
        if self._session is None or self._session.expired:
            async with self._login_lock:
                # someone else may have logged in while this waited
                if self._session is None or self._session.expired:
                    await self._login()
        if self._session is None:
            raise BydAuthenticationError("No session")
        return self._session

    async def _renew(self, stale: _Session | None, *, refresh: bool) -> None:
        """Replace *stale*, unless another task already did."""
        async with self._login_lock:
            if self._session is not None and self._session is not stale:
                return
            if refresh and stale is not None and stale.refresh_token:
                inner = {**self._inner(), "refreshToken": stale.refresh_token}
                try:
                    data = await self._call(stale, "/app/token/refresh", inner)
                    self._store_session(data, previous=stale)
                except BydError as exc:
                    _LOGGER.debug("Token refresh failed, logging in again: %s", exc)
                else:
                    return
            self._session = None
            await self._login()

    async def _with_session[T](
        self,
        call: Callable[[_Session], Awaitable[T]],
        *,
        probe_busy: bool = False,
        may_retry: Callable[[], bool] = lambda: True,
    ) -> T:
        """Run *call*, renewing the session and trying once more if needed.

        *may_retry* protects commands: once one was sent to the car it must not
        be sent again, whatever happens while waiting for its result.
        """
        session = await self._ensure_session()
        try:
            return await call(session)
        except BydServerTimeError:
            if not may_retry():
                raise
        except BydSessionExpiredError as exc:
            if not may_retry():
                raise
            await self._renew(session, refresh=isinstance(exc, BydTokenRefreshError))
        except BydServiceBusyError:
            if not probe_busy or not await self._busy_means_expired(session):
                raise
        return await call(await self._ensure_session())

    async def _busy_means_expired(self, session: _Session) -> bool:
        """Check whether "busy" is how the cloud says "session expired".

        Some clusters answer 1008 to vehicle requests of a session that was
        taken over. An account request tells the two apart. Rate limited, so
        this never turns into a tug of war with the official app.
        """
        now = time.monotonic()
        if now < self._busy_probe_after:
            return False
        self._busy_probe_after = now + _BUSY_PROBE_COOLDOWN
        try:
            await self._call(session, "/app/account/getAllListByUserId", self._inner())
        except BydSessionExpiredError as exc:
            self._busy_probe_after = now + _BUSY_LOGIN_COOLDOWN
            await self._renew(session, refresh=isinstance(exc, BydTokenRefreshError))
            return True
        except BydError:
            return False
        return False

    # ----------------------------------------------------------------------
    # Push channel
    # ----------------------------------------------------------------------

    async def _mqtt_connection(self) -> MqttConnection:
        session = await self._ensure_session()
        if self._broker is None:

            async def lookup(current: _Session) -> Any:
                return await self._call(current, "/app/emqAuth/getEmqBrokerIp", self._inner())

            data = await self._with_session(lookup)
            session = await self._ensure_session()
            # "Borker" is how the cloud spells it
            broker = data.get("emqBorker") or data.get("emqBroker") if data else None
            if not isinstance(broker, str):
                raise BydPayloadError("The cloud did not return a broker")
            self._broker = broker
        host, port = parse_broker(self._broker)
        client_id = f"oversea_{self._config.device_id}"
        now = str(int(time.time()) + self._clock_offset_ms // 1000)
        digest = md5_hex(f"{session.sign_token}{client_id}{session.user_id}{now}")
        return MqttConnection(
            host=host,
            port=port,
            topic=f"oversea/res/{session.user_id}",
            client_id=client_id,
            username=session.user_id,
            password=f"{now}{digest}",
        )

    async def _on_mqtt_refused(self) -> None:
        self._broker = None
        await self._renew(self._session, refresh=False)

    def _on_mqtt_payload(self, payload: bytes) -> None:
        """Decrypt, validate and dispatch one push message."""
        session = self._session
        if session is None:
            return
        try:
            text = "".join(payload.decode("ascii").split())
            message = sanitize_payload(parse_json(aes_decrypt_hex(text, session.content_key)))
        except (UnicodeDecodeError, BydCryptoError):
            # Normal when another login on the same account is active: the
            # message is encrypted for that session.
            _LOGGER.debug("Ignored an MQTT message not meant for this session")
            return
        except BydPayloadError as exc:
            _LOGGER.debug("Ignored an invalid MQTT message: %s", exc)
            return
        if not isinstance(message, dict):
            return

        event = str(message.get("event") or "")
        vin = message.get("vin")
        if not isinstance(vin, str) or vin not in self._vehicles:
            _LOGGER.debug("Ignored MQTT event %s for an unknown vehicle", event)
            return
        data = message.get("data")
        envelope = data if isinstance(data, dict) else {}
        body = envelope.get("respondData")
        if not isinstance(body, dict):
            # errors, such as "no GPS signal", come without respondData
            body = envelope if envelope else message
        serial = envelope.get("uuid") or body.get("requestSerial")
        _LOGGER.debug("MQTT event %s: %s", event, redact_sensitive_data(body))

        for waiter in list(self._waiters):
            if (
                waiter.vin == vin
                and waiter.serial == serial
                and waiter.event in (None, event)
                and not waiter.future.done()
            ):
                waiter.future.set_result(body)

        if self._on_update is None:
            return
        if event == "vehicleInfo":
            if is_realtime_ready(body):
                self._on_update(vin, UpdateKind.REALTIME, body)
        elif event == "vehicleStatusPush":
            sections = body if flatten_status_push(body) else envelope
            if flat := flatten_status_push(sections):
                self._on_update(vin, UpdateKind.STATUS, flat)
            for name, kind in (
                (_CLIMATE_SECTION, UpdateKind.CLIMATE),
                (_CHARGE_SECTION, UpdateKind.CHARGING),
            ):
                if isinstance(sections.get(name), dict):
                    self._on_update(vin, kind, sections[name])
        elif event == "smartCharge":
            self._on_update(vin, UpdateKind.CHARGING, body)

    async def _wait_push(
        self, vin: str, serial: str, event: str | None = None
    ) -> dict[str, Any] | None:
        """Wait for the push answering *serial*, or return ``None``."""
        if not self.push_connected:
            return None
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        waiter = _Waiter(vin, serial, event, future)
        self._waiters.append(waiter)
        try:
            async with asyncio.timeout(_MQTT_WAIT):
                return await future
        except TimeoutError:
            return None
        finally:
            with contextlib.suppress(ValueError):
                self._waiters.remove(waiter)

    # ----------------------------------------------------------------------
    # Reading
    # ----------------------------------------------------------------------

    async def get_vehicles(self) -> list[Vehicle]:
        """Return the vehicles of the account."""

        async def call(session: _Session) -> Any:
            return await self._call(session, "/app/account/getAllListByUserId", self._inner())

        data = await self._with_session(call)
        vehicles = [
            vehicle
            for item in (data if isinstance(data, list) else [])
            if isinstance(item, dict) and (vehicle := Vehicle.from_payload(item)) is not None
        ]
        self._vehicles = {vehicle.vin: vehicle for vehicle in vehicles}
        for vehicle in vehicles:
            self._guests.setdefault(vehicle.vin, vehicle.is_guest)
        return vehicles

    async def get_capabilities(self, vin: str) -> Capabilities:
        """Return what the car declares it supports."""

        async def call(session: _Session) -> Any:
            inner = {
                **self._inner(),
                "appConfigVersion": "2",
                "terminalType": "0",
                "vinList": json.dumps([vin]),
            }
            return await self._call(session, "/vehicle/vehicleswitch/getLatestConfig", inner)

        data = await self._with_session(call)
        entry = data.get(vin) if isinstance(data, dict) else None
        capabilities = Capabilities.from_payload(entry) if entry else Capabilities()
        self._capabilities[vin] = capabilities
        return capabilities

    async def _trigger_and_wait(
        self,
        session: _Session,
        vin: str,
        trigger: str,
        poll: str,
        make_inner: Callable[[str | None], Mapping[str, str]],
        is_ready: Callable[[Mapping[str, Any]], bool],
        event: str | None,
    ) -> dict[str, Any]:
        """Ask the car for data, then wait for the push or poll the result."""
        data = await self._vehicle_call(session, trigger, lambda: make_inner(None), vin)
        if is_ready(data):
            return data
        serial = data.get("requestSerial")
        if isinstance(serial, str) and serial:
            pushed = await self._wait_push(vin, serial, event)
            if pushed is not None:
                if is_ready(pushed):
                    return pushed
                if str(pushed.get("code")) == "6051":
                    raise BydDataUnavailableError("No GPS signal", code="6051", endpoint=trigger)
            unavailable = 0
            for delay in _READ_POLL_DELAYS:
                await asyncio.sleep(delay)
                try:
                    data = await self._vehicle_call(session, poll, partial(make_inner, serial), vin)
                except BydDataUnavailableError:
                    unavailable += 1
                    if unavailable >= 2:
                        raise
                    continue
                if is_ready(data):
                    return data
                if isinstance(data.get("requestSerial"), str) and data["requestSerial"]:
                    serial = data["requestSerial"]
        raise BydDataUnavailableError("The car did not answer", code="not_ready", endpoint=poll)

    async def get_realtime(self, vin: str) -> Realtime:
        """Ask the car for its telemetry."""
        energy = str(int(self._vehicles[vin].energy_type)) if vin in self._vehicles else "0"

        def inner(serial: str | None) -> dict[str, str]:
            return {
                **self._inner(vin=vin, serial=serial),
                "energyType": energy,
                "tboxVersion": _TBOX_VERSION,
            }

        data = await self._with_session(
            lambda session: self._trigger_and_wait(
                session,
                vin,
                "/vehicleInfo/vehicle/vehicleRealTimeRequest",
                "/vehicleInfo/vehicle/vehicleRealTimeResult",
                inner,
                is_realtime_ready,
                "vehicleInfo",
            ),
            probe_busy=True,
        )
        return Realtime.from_payload(data)

    async def get_gps(self, vin: str) -> Gps:
        """Ask the car for its position."""
        vehicle = self._vehicles.get(vin)
        if vehicle is not None and not vehicle.has_permission(PERMISSION_LOCATION):
            raise BydNotSupportedError("This account may not see the location", code="8002")

        def ready(data: Mapping[str, Any]) -> bool:
            return str(data.get("res", "")) != "1" and Gps.from_payload(data).is_valid

        data = await self._with_session(
            lambda session: self._trigger_and_wait(
                session,
                vin,
                "/control/getGpsInfo",
                "/control/getGpsInfoResult",
                lambda serial: self._inner(vin=vin, serial=serial),
                ready,
                None,
            ),
            probe_busy=True,
        )
        return Gps.from_payload(data)

    async def get_hvac(self, vin: str) -> Hvac:
        """Return the status of the climate control."""
        data = await self._with_session(
            lambda session: self._vehicle_call(
                session, "/control/getStatusNow", lambda: self._inner(vin=vin), vin
            ),
            probe_busy=True,
        )
        return Hvac.from_payload(data)

    async def get_charging(self, vin: str) -> Charging:
        """Return the charging status."""

        async def call(session: _Session) -> Any:
            # guests must not declare themselves on this endpoint
            return await self._call(session, "/control/smartCharge/homePage", self._inner(vin=vin))

        data = await self._with_session(call, probe_busy=True)
        return Charging.from_payload(data if isinstance(data, dict) else {})

    # ----------------------------------------------------------------------
    # Commands
    # ----------------------------------------------------------------------

    async def verify_pin(self, vin: str) -> None:
        """Check the configured PIN with the cloud, or raise ``BydPinError``.

        A PIN that was refused is never sent again: BYD locks remote control
        after a few wrong attempts.
        """
        pin = self._config.control_pin
        if not pin:
            raise BydPinError("No control PIN is configured", code="no_pin")
        if self._pin_rejected is not None:
            raise BydPinError("The control PIN was refused before", code=self._pin_rejected)

        async def call(session: _Session) -> Any:
            inner = {
                **self._inner(vin=vin),
                "commandPwd": pin_hash(pin),
                "functionType": "remoteControl",
            }
            endpoint = "/vehicle/vehicleswitch/verifyControlPassword"
            return await self._call(session, endpoint, inner)

        try:
            data = await self._with_session(call)
        except BydPinError as exc:
            self._pin_rejected = exc.code
            raise
        if isinstance(data, dict) and data.get("ok") is False:
            self._pin_rejected = "5005"
            raise BydPinError("The control PIN is wrong", code="5005")

    async def execute(
        self, vin: str, command: Command, params: Mapping[str, Any] | None = None
    ) -> None:
        """Send a remote command and return once the car confirmed it.

        Commands that open the car are preceded by a fresh PIN check. If that
        check does not succeed, for whatever reason, nothing is sent.
        """
        pin = self._config.control_pin
        if not pin:
            raise BydPinError("No control PIN is configured", code="no_pin")
        if self._pin_rejected is not None:
            raise BydPinError("The control PIN was refused before", code=self._pin_rejected)
        vehicle = self._vehicles.get(vin)
        if vehicle is None:
            raise BydNotSupportedError("Unknown vehicle", code="unknown_vehicle")
        capabilities = self._capabilities.get(vin, Capabilities())
        if not vehicle.has_permission(PERMISSION_CONTROL):
            raise BydNotSupportedError("This account may not control the car", code="permission")
        if not capabilities.allows(command) or (
            # the capability covers closing too; only this flag tells about opening
            command is Command.WINDOWS_OPEN and vehicle.learn_info.get("openWindowLearnInfo", 0) < 1
        ):
            raise BydNotSupportedError("The car does not support this", code="unsupported")

        async with self._command_locks.setdefault(vin, asyncio.Lock()):
            if command in CRITICAL_COMMANDS:
                await self.verify_pin(vin)
            try:
                await self._execute(vin, command, params, pin, capabilities)
            except BydPinError as exc:
                self._pin_rejected = exc.code
                raise

    async def _execute(
        self,
        vin: str,
        command: Command,
        params: Mapping[str, Any] | None,
        pin: str,
        capabilities: Capabilities,
    ) -> None:
        dedicated = command is Command.BATTERY_HEAT and capabilities.dedicated_battery_heat
        trigger = "/control/remoteControl" + ("BatteryHeat" if dedicated else "")
        poll = f"{trigger}Result"
        sent = False

        def inner(serial: str | None) -> dict[str, str]:
            payload = self._inner(vin=vin, serial=serial)
            if not dedicated:
                # the hash is only needed to trigger, not to read the result
                payload["commandPwd"] = pin_hash(pin) if serial is None else ""
            payload["commandType"] = command.value
            if params is not None and (serial is None or dedicated):
                payload["controlParamsMap"] = json.dumps(
                    params, separators=(",", ":"), sort_keys=True
                )
            return payload

        async def call(session: _Session) -> None:
            nonlocal sent
            for attempt in range(_COMMAND_BUSY_RETRIES + 1):
                try:
                    data = await self._vehicle_call(
                        session, trigger, lambda: inner(None), vin, errors=_COMMAND_ERRORS
                    )
                    break
                except BydApiError as exc:
                    # 6024: the previous command is still running
                    if exc.code != "6024" or attempt == _COMMAND_BUSY_RETRIES:
                        raise
                    await asyncio.sleep(_COMMAND_BUSY_DELAY)
                except (BydTransportError, BydPayloadError, BydCryptoError):
                    # the answer got lost, so the command may have been accepted
                    sent = True
                    raise
            sent = True
            await self._await_result(session, vin, command, poll, data, inner)

        await self._with_session(call, may_retry=lambda: not sent)

    async def _await_result(
        self,
        session: _Session,
        vin: str,
        command: Command,
        poll: str,
        data: Mapping[str, Any],
        make_inner: Callable[[str | None], Mapping[str, str]],
    ) -> None:
        def finished(result: Mapping[str, Any]) -> bool:
            outcome = _command_result(result)
            if outcome is False:
                raise BydCommandError(
                    f"{command.name} was rejected by the car {_message_of(result)}".rstrip(),
                    code="rejected",
                    endpoint=poll,
                )
            return outcome is True

        if finished(data):
            return
        serial = data.get("requestSerial")
        if not isinstance(serial, str) or not serial:
            raise BydCommandError("The command cannot be confirmed", code="timeout", endpoint=poll)
        pushed = await self._wait_push(vin, serial, "remoteControl")
        if pushed is not None and finished(pushed):
            return
        for delay in _COMMAND_POLL_DELAYS:
            await asyncio.sleep(delay)
            try:
                result = await self._vehicle_call(
                    session,
                    poll,
                    partial(make_inner, serial),
                    vin,
                    errors=_COMMAND_ERRORS,
                )
            except BydSessionExpiredError:
                raise
            except BydError as exc:
                _LOGGER.debug("Could not read the result of %s: %s", command.name, exc)
                continue
            if finished(result):
                return
            if isinstance(result.get("requestSerial"), str) and result["requestSerial"]:
                serial = result["requestSerial"]
        raise BydCommandError("The car did not confirm the command", code="timeout", endpoint=poll)
