"""Constants of the BYD Custom integration."""

from __future__ import annotations

from typing import Final

from homeassistant.const import Platform

DOMAIN: Final = "byd_custom"
#: The integration this one replaces, used only by the migration action.
LEGACY_DOMAIN: Final = "byd_vehicle"

PLATFORMS: Final = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.DEVICE_TRACKER,
    Platform.LOCK,
    Platform.SENSOR,
    Platform.SWITCH,
]

CONF_CONTROL_PIN: Final = "control_pin"
CONF_DEVICE_ID: Final = "byd_device_id"

CONF_POLL_INTERVAL: Final = "poll_interval"
CONF_GPS_ENABLED: Final = "gps_enabled"
CONF_GPS_INTERVAL: Final = "gps_interval"
CONF_MQTT_ENABLED: Final = "mqtt_enabled"
CONF_CLIMATE_DURATION: Final = "climate_duration"
CONF_REQUIRE_PIN: Final = "require_pin"

DEFAULT_POLL_INTERVAL: Final = 300
DEFAULT_GPS_INTERVAL: Final = 600
DEFAULT_CLIMATE_DURATION: Final = 15
DEFAULT_TEMPERATURE: Final = 21.0
DEFAULT_COUNTRY: Final = "PT"

MIN_POLL_INTERVAL: Final = 60
MAX_POLL_INTERVAL: Final = 28_800

PIN_PATTERN: Final = r"[0-9]{6}"
PIN_MAX_ATTEMPTS: Final = 5
PIN_LOCKOUT_SECONDS: Final = 300

ATTR_PIN: Final = "pin"
ATTR_DEVICE_ID: Final = "device_id"
ATTR_DRY_RUN: Final = "dry_run"
SERVICE_OPEN_WINDOWS: Final = "open_windows"
SERVICE_ADOPT_LEGACY: Final = "adopt_legacy_entity_ids"

_EUROPE: Final = "https://dilinkappoversea-eu.byd.auto"

# Country -> language sent to the cloud. Portugal and the rest of Europe share
# one cluster; the account only exists on the cluster of its own country.
_EUROPEAN_COUNTRIES: Final = {
    "AL": "en",
    "AT": "de",
    "BA": "en",
    "BE": "en",
    "BG": "en",
    "CH": "de",
    "CY": "en",
    "CZ": "en",
    "DE": "de",
    "DK": "en",
    "EE": "en",
    "ES": "es",
    "FI": "en",
    "FR": "fr",
    "GB": "en",
    "GR": "en",
    "HR": "en",
    "HU": "en",
    "IE": "en",
    "IL": "he",
    "IS": "en",
    "IT": "it",
    "LI": "de",
    "LT": "en",
    "LU": "fr",
    "LV": "en",
    "MC": "fr",
    "MD": "ru",
    "ME": "en",
    "MK": "en",
    "MT": "en",
    "NL": "nl",
    "NO": "en",
    "PL": "en",
    "PT": "pt",
    "RO": "en",
    "RS": "en",
    "SE": "en",
    "SI": "en",
    "SK": "en",
    "UA": "ru",
    "VA": "it",
    "XK": "en",
}
# Other clusters: host suffix -> countries and languages.
_OTHER_CLUSTERS: Final = {
    "au": {"AU": "en", "NZ": "en"},
    "br": {"BR": "pt"},
    "mx": {"AR": "es", "CL": "es", "CO": "es", "MX": "es", "PE": "es", "UY": "es"},
    "no": {"AE": "ar", "MA": "ar", "ZA": "en"},
    "sg": {"HK": "zh_TW", "MO": "zh_TW", "MY": "en", "SG": "en", "TH": "th"},
    "tr": {"TR": "tr"},
}

#: Country code -> (server, language)
COUNTRIES: Final[dict[str, tuple[str, str]]] = {
    **{code: (_EUROPE, language) for code, language in _EUROPEAN_COUNTRIES.items()},
    **{
        code: (f"https://dilinkappoversea-{suffix}.byd.auto", language)
        for suffix, countries in _OTHER_CLUSTERS.items()
        for code, language in countries.items()
    },
}
