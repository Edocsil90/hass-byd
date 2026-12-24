"""The integration inside Home Assistant."""

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_COUNTRY, CONF_PASSWORD, CONF_USERNAME, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
    mock_restore_cache_with_extra_data,
)

from custom_components.byd_custom.api import UpdateKind
from custom_components.byd_custom.const import (
    CONF_CONTROL_PIN,
    CONF_GPS_ENABLED,
    CONF_MQTT_ENABLED,
    CONF_REQUIRE_PIN,
    DOMAIN,
)
from custom_components.byd_custom.coordinator import vehicle_id
from custom_components.byd_custom.diagnostics import async_get_config_entry_diagnostics

from .conftest import DEVICE, PASSWORD, PIN, USERNAME, VIN, FakeCloud

LOCK = "lock.byd_seal_lock"
CLIMATE = "climate.byd_seal_climate"
WINDOWS = "switch.byd_seal_windows"
BATTERY = "sensor.byd_seal_battery_level"
TRACKER = "device_tracker.byd_seal_location"

SECRETS = (USERNAME, PASSWORD[:21], PIN, VIN, DEVICE, "38.7223", "-9.1393")


async def setup(hass: HomeAssistant, entry: MockConfigEntry, **options) -> MockConfigEntry:
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def call(hass: HomeAssistant, domain: str, service: str, entity_id: str, **data) -> None:
    await hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True)


async def test_setup_and_unload(
    hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry
) -> None:
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(BATTERY).state == "71"
    assert hass.states.get("sensor.byd_seal_front_left_tire_pressure").state == "250"
    assert hass.states.get("sensor.byd_seal_charge_state").state == "idle"
    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get(CLIMATE).state == "off"
    assert hass.states.get(CLIMATE).attributes["current_temperature"] == 18
    assert hass.states.get(CLIMATE).attributes["temperature"] == 22
    assert hass.states.get(WINDOWS).state == "off"
    assert hass.states.get(TRACKER).attributes["latitude"] == 38.7223
    assert hass.states.get("binary_sensor.byd_seal_doors").state == "off"

    # the VIN is in no identifier, so Home Assistant cannot log it either
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert len({item.unique_id for item in entities}) == len(entities)
    for item in entities:
        assert item.unique_id.startswith(f"byd_custom_{vehicle_id(VIN)}_")
        assert VIN not in item.unique_id
    assert VIN not in str(dr.async_get(hass).devices)
    for state in hass.states.async_all():
        assert VIN not in str(state)

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_sleeping_car_does_not_block_setup(
    hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry
) -> None:
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(BATTERY, "64"),
                {"native_value": 64, "native_unit_of_measurement": "%"},
            ),
            (
                State("sensor.byd_seal_front_left_tire_pressure", "36"),
                {"native_value": 36, "native_unit_of_measurement": "psi"},
            ),
        ],
    )
    cloud.asleep = True
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(BATTERY).state == "64"  # the last one, from before the restart
    tire = hass.states.get("sensor.byd_seal_front_left_tire_pressure")
    assert (float(tire.state), tire.attributes["unit_of_measurement"]) == (36, "psi")
    assert hass.states.get(LOCK).state == STATE_UNKNOWN


async def test_login_refused_starts_reauth(
    hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry
) -> None:
    cloud.errors["/app/account/login"] = ["1005"]
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {CONF_PASSWORD: PASSWORD}
    )
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED


async def test_unlock_needs_the_right_pin(
    hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry
) -> None:
    await setup(hass, entry)
    assert hass.states.get(LOCK).attributes["code_format"]
    cloud.calls.clear()
    for code in ({}, {"code": "000000"}):
        with pytest.raises(ServiceValidationError):
            await call(hass, "lock", "unlock", LOCK, **code)
    assert cloud.calls == []

    await call(hass, "lock", "unlock", LOCK, code=PIN)
    assert cloud.endpoints()[0] == "/vehicle/vehicleswitch/verifyControlPassword"
    assert cloud.commands()[0]["commandType"] == "OPENDOOR"
    # the cloud still says "locked", but the car confirmed
    assert hass.states.get(LOCK).state == "unlocked"
    assert "code_format" not in hass.states.get(LOCK).attributes

    await call(hass, "lock", "lock", LOCK)  # never needs a PIN
    assert hass.states.get(LOCK).state == "locked"


async def test_pin_lockout(hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry) -> None:
    await setup(hass, entry)
    for _ in range(5):
        with pytest.raises(ServiceValidationError):
            await call(hass, "lock", "unlock", LOCK, code="000000")
    with pytest.raises(ServiceValidationError) as info:
        await call(hass, "lock", "unlock", LOCK, code=PIN)
    assert info.value.translation_key == "pin_locked"
    assert cloud.commands() == []


async def test_windows(hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry) -> None:
    await setup(hass, entry)
    with pytest.raises(ServiceValidationError) as info:
        await call(hass, "switch", "turn_on", WINDOWS)
    assert info.value.translation_key == "windows_need_pin"
    for data in ({}, {"pin": "111111"}):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(DOMAIN, "open_windows", data, blocking=True)
    assert cloud.commands() == []
    await hass.services.async_call(DOMAIN, "open_windows", {"pin": PIN}, blocking=True)
    await call(hass, "switch", "turn_off", WINDOWS)
    assert [item["commandType"] for item in cloud.commands()] == ["OPENWINDOW", "CLOSEWINDOW"]


async def test_without_user_pin_the_cloud_still_checks(
    hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry
) -> None:
    await setup(hass, entry, **{CONF_REQUIRE_PIN: False})
    cloud.calls.clear()
    await call(hass, "lock", "unlock", LOCK)
    await call(hass, "switch", "turn_on", WINDOWS)
    assert cloud.endpoints().count("/vehicle/vehicleswitch/verifyControlPassword") == 2


async def test_wrong_saved_pin(
    hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry
) -> None:
    cloud.pin = "000000"
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED  # reading still works
    issue = f"pin_rejected_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue) is not None
    sent = len(cloud.calls)
    with pytest.raises(HomeAssistantError):
        await call(hass, "lock", "lock", LOCK)
    assert len(cloud.calls) == sent

    cloud.pin = PIN
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue) is None


async def test_climate(hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry) -> None:
    await setup(hass, entry)
    cloud.calls.clear()
    await call(hass, "climate", "set_temperature", CLIMATE, temperature=25)
    await call(hass, "climate", "set_fan_mode", CLIMATE, fan_mode="3")
    assert cloud.commands() == []  # off: kept for the next start
    assert hass.states.get(CLIMATE).attributes["temperature"] == 25
    await call(hass, "climate", "turn_on", CLIMATE)
    params = json.loads(cloud.commands()[0]["controlParamsMap"])
    assert (params["mainSettingTemp"], params["windLevel"]) == (11, 3)
    state = hass.states.get(CLIMATE)
    assert (state.state, state.attributes["temperature"]) == ("heat_cool", 25)
    assert hass.states.get("switch.byd_seal_a_c_on").state == "on"
    await call(hass, "climate", "set_preset_mode", CLIMATE, preset_mode="max_heat")
    assert hass.states.get(CLIMATE).attributes["preset_mode"] == "max_heat"
    await call(hass, "climate", "turn_off", CLIMATE)
    assert hass.states.get(CLIMATE).state == "off"


async def test_heating_switches(
    hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry
) -> None:
    await setup(hass, entry)
    cloud.calls.clear()
    await call(hass, "switch", "turn_on", "switch.byd_seal_steering_wheel_heating")
    await call(hass, "switch", "turn_on", "switch.byd_seal_battery_heat")
    first, second = cloud.commands()
    assert json.loads(first["controlParamsMap"])["steeringWheelHeatState"] == 1
    assert json.loads(second["controlParamsMap"]) == {"batteryHeatSwitch": 1}


async def test_failed_command(
    hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry
) -> None:
    await setup(hass, entry)
    cloud.command_results = [{"res": 3}]
    with pytest.raises(HomeAssistantError) as info:
        await call(hass, "climate", "turn_on", CLIMATE)
    assert info.value.translation_key == "command_rejected"
    assert hass.states.get(CLIMATE).state == "off"


async def test_state_is_read_again_after_a_command(
    hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry
) -> None:
    await setup(hass, entry)
    await call(hass, "lock", "unlock", LOCK, code=PIN)
    cloud.realtime.update(dict.fromkeys(("leftFrontDoorLock", "rightFrontDoorLock"), 1))
    cloud.realtime["elecPercent"] = 70
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=16))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(BATTERY).state == "70"
    assert hass.states.get(LOCK).state == "unlocked"


async def test_polling(hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry) -> None:
    await setup(hass, entry)
    coordinator = entry.runtime_data.coordinators[VIN]

    async def tick() -> int:
        before = len(cloud.calls)
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(days=1))
        await hass.async_block_till_done(wait_background_tasks=True)
        return len(cloud.calls) - before

    assert await tick() > 0
    await call(hass, "switch", "turn_on", "switch.byd_seal_disable_polling")
    assert await tick() == 0

    await call(hass, "switch", "turn_off", "switch.byd_seal_disable_polling")
    await hass.async_block_till_done(wait_background_tasks=True)
    # a busy cloud is asked less often, and the last state stays for a while
    cloud.errors["/vehicleInfo/vehicle/vehicleRealTimeRequest"] = ["1008"] * 3
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.update_interval == timedelta(seconds=1200)
    assert hass.states.get(BATTERY).state == "71"
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(BATTERY).state == "unavailable"
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.update_interval == timedelta(seconds=300)
    assert hass.states.get(BATTERY).state == "71"


async def test_telemetry_recovers_from_a_refusal(
    hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry
) -> None:
    await setup(hass, entry)
    coordinator = entry.runtime_data.coordinators[VIN]
    endpoint = "/vehicleInfo/vehicle/vehicleRealTimeRequest"
    # refused as owner and as guest: "not supported", though the car is fine
    cloud.errors[endpoint] = ["1001"] * 2
    cloud.realtime["elecPercent"] = 50
    await coordinator.async_refresh()
    assert hass.states.get(BATTERY).state == "71"
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(BATTERY).state == "50"

    # if it goes on, it shows, instead of freezing on old values
    cloud.errors[endpoint] = ["1001"] * 6
    for _ in range(3):
        await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(BATTERY).state == "unavailable"


async def test_optional_data_is_asked_again_later(
    hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry
) -> None:
    cloud.errors["/control/smartCharge/homePage"] = ["1001"]
    await setup(hass, entry)
    coordinator = entry.runtime_data.coordinators[VIN]
    plug = "binary_sensor.byd_seal_charger_connected"
    before = cloud.endpoints().count("/control/smartCharge/homePage")
    await coordinator.async_refresh()
    assert cloud.endpoints().count("/control/smartCharge/homePage") == before
    assert hass.states.get(plug).state == STATE_UNKNOWN
    with patch("custom_components.byd_custom.coordinator.monotonic", return_value=1e12):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert hass.states.get(plug).state == "off"


async def test_restart_with_polling_off_reads_once(
    hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry
) -> None:
    mock_restore_cache(hass, [State("switch.byd_seal_disable_polling", "on")])
    await setup(hass, entry)
    assert hass.states.get("switch.byd_seal_disable_polling").state == "on"
    assert hass.states.get(LOCK).state == "locked"
    sent = len(cloud.calls)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(days=1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(cloud.calls) == sent


async def test_push(hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry) -> None:
    await setup(hass, entry)
    coordinator = entry.runtime_data.coordinators[VIN]
    coordinator.handle_push(UpdateKind.STATUS, {"leftFrontDoor": 1, "elecPercent": 60})
    coordinator.handle_push(UpdateKind.CLIMATE, {"status": 1})
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.byd_seal_doors").state == "on"
    assert hass.states.get(BATTERY).state == "60"
    assert hass.states.get(CLIMATE).state == "heat_cool"


async def test_location_can_be_turned_off(
    hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry
) -> None:
    await setup(hass, entry, **{CONF_GPS_ENABLED: False})
    assert hass.states.get(TRACKER) is None
    assert "/control/getGpsInfo" not in cloud.endpoints()


async def test_diagnostics(hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry) -> None:
    await setup(hass, entry)
    text = json.dumps(await async_get_config_entry_diagnostics(hass, entry))
    assert '"elec_percent": 71' in text
    for secret in SECRETS:
        assert secret not in text


async def test_nothing_private_in_the_debug_log(
    hass: HomeAssistant,
    cloud: FakeCloud,
    entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG", logger="custom_components.byd_custom")
    caplog.set_level("DEBUG", logger="homeassistant.config_entries")
    caplog.set_level("DEBUG", logger="homeassistant.helpers")
    await setup(hass, entry)
    cloud.status = 500
    with pytest.raises(HomeAssistantError):
        await call(hass, "lock", "lock", LOCK)
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert "byd_custom" in caplog.text
    # states written by the core itself are Home Assistant's business
    lines = [
        record.getMessage() for record in caplog.records if record.name != "homeassistant.core"
    ]
    for secret in SECRETS:
        assert not [line for line in lines if secret in line]


@pytest.mark.parametrize("legacy_is_loaded", [True, False])
async def test_adopting_legacy_entity_ids(
    hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry, legacy_is_loaded: bool
) -> None:
    old_entry = MockConfigEntry(domain="byd_vehicle")
    old_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = {
        "lock.o_meu_byd": ("lock", f"{VIN}_lock"),
        "sensor.bateria_do_carro": ("sensor", f"{VIN}_realtime_elec_percent"),
        "button.buzina": ("button", f"{VIN}_button_find_car"),  # no counterpart
    }
    for entity_id, (domain, unique_id) in old.items():
        registry.async_get_or_create(
            domain,
            "byd_vehicle",
            unique_id,
            config_entry=old_entry,
            suggested_object_id=entity_id.split(".")[1],
        )
        if legacy_is_loaded:
            hass.states.async_set(entity_id, "x")

    def follow_rename(event) -> None:
        if (previous := event.data.get("old_entity_id")) in old:
            hass.states.async_remove(previous)

    if legacy_is_loaded:
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, follow_rename)

    await setup(hass, entry)

    async def adopt(**data) -> dict:
        return await hass.services.async_call(
            DOMAIN, "adopt_legacy_entity_ids", data, blocking=True, return_response=True
        )

    simulated = await adopt()
    assert simulated["dry_run"] is True
    assert {item["to"] for item in simulated["changes"]} == {
        "lock.o_meu_byd",
        "sensor.bateria_do_carro",
    }
    assert hass.states.get(LOCK) is not None

    await adopt(dry_run=False)
    await hass.async_block_till_done()
    assert registry.async_get("lock.o_meu_byd").platform == DOMAIN
    assert registry.async_get("lock.o_meu_byd_legacy").platform == "byd_vehicle"
    assert registry.async_get("button.buzina").platform == "byd_vehicle"
    assert hass.states.get("lock.o_meu_byd").state == "locked"
    assert hass.states.get("sensor.bateria_do_carro").state == "71"
    assert hass.states.get(LOCK) is None
    assert (await adopt(dry_run=False))["changes"] == []  # harmless when repeated


async def test_config_flow(hass: HomeAssistant, cloud: FakeCloud) -> None:
    hass.config.country = "PT"
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    good = {
        CONF_USERNAME: f" {USERNAME} ",
        CONF_PASSWORD: PASSWORD,
        CONF_CONTROL_PIN: PIN,
        CONF_COUNTRY: "PT",
    }
    for change, errors in (
        ({CONF_PASSWORD: "errada"}, {"base": "invalid_auth"}),
        ({CONF_CONTROL_PIN: "12345"}, {CONF_CONTROL_PIN: "invalid_pin_format"}),
        ({CONF_CONTROL_PIN: "000000"}, {CONF_CONTROL_PIN: "invalid_pin"}),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**good, **change}
        )
        assert result["errors"] == errors
        # secrets are not sent back to the browser
        assert PASSWORD not in str(result["data_schema"].schema)

    with patch("custom_components.byd_custom.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], good)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "BYD SEAL"
    assert result["data"][CONF_USERNAME] == USERNAME
    assert result["data"][CONF_PASSWORD] == PASSWORD[:21]
    assert USERNAME not in result["result"].unique_id


async def test_reconfigure_and_options(
    hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry
) -> None:
    await setup(hass, entry)
    cloud.pin = "222222"
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CONTROL_PIN: "222222", CONF_COUNTRY: "PT"}
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_CONTROL_PIN] == "222222"
    assert entry.data[CONF_PASSWORD] == PASSWORD[:21]
    await hass.async_block_till_done(wait_background_tasks=True)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "require_pin": False,
            "poll_interval": 600,
            "gps_enabled": False,
            "gps_interval": 900,
            "climate_duration": "20",
            "mqtt_enabled": False,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.options["climate_duration"] == 20
    assert entry.options[CONF_MQTT_ENABLED] is False
    assert hass.states.get(TRACKER).state == "unavailable"
