"""The embedded client, against the fake cloud."""

import logging

import pytest

from custom_components.byd_custom.api import (
    BydAuthenticationError,
    BydClient,
    BydCommandError,
    BydConfig,
    BydDataUnavailableError,
    BydNotSupportedError,
    BydPinError,
    BydServiceBusyError,
    Command,
)
from custom_components.byd_custom.api.crypto import (
    BangcleCodec,
    aes_decrypt_hex,
    aes_encrypt_hex,
    compute_checkcode,
    login_key,
    sign_fields,
)
from custom_components.byd_custom.api.exceptions import BydCryptoError, BydTransportError

from .conftest import DEVICE, PASSWORD, PIN, USERNAME, VIN, FakeCloud

URL = "https://dilinkappoversea-eu.byd.auto"


def make_config(**changes) -> BydConfig:
    values = {
        "username": USERNAME,
        "password": PASSWORD,
        "base_url": URL,
        "country_code": "PT",
        "language": "pt",
        "time_zone": "Europe/Lisbon",
        "device_id": DEVICE,
        "control_pin": PIN,
    }
    return BydConfig(**{**values, **changes})


@pytest.fixture
async def client(cloud: FakeCloud):
    instance = BydClient(make_config(), cloud)
    await instance.start()
    yield instance
    await instance.close()


# Produced with pyBYD 0.0.98, to pin down the wire format.
def test_known_vectors() -> None:
    codec = BangcleCodec()
    codec.load()
    assert codec.encode('{"a":"olá"}') == "Fv3Cz6/yIYgbb0nD4tAWfTw=="
    assert codec.decode("Fv3Cz6/yIYgbb0nD4tAWfTw==") == '{"a":"olá"}'
    assert login_key("segredo") == "10999B685767228A9C425C613F3D4A20"
    assert sign_fields({"b": "2", "a": None}, "K") == "4F1aEBc67Dc3A7fe1973FCb0CBa848217Ce32Fef"
    assert compute_checkcode({"b": "ç", "a": 1}) == "04e1ba93aa7feb0b4a74de6d54fbc250"
    assert aes_encrypt_hex("olá", login_key("segredo")) == "1D7ECE10D1E535B1F244C3D09F380B71"


def test_bad_ciphertext_is_a_clean_error() -> None:
    codec = BangcleCodec()
    codec.load()
    for text in ("", "F", "Fabc", "X" * 24, "F****"):
        with pytest.raises(BydCryptoError):
            codec.decode(text)
    with pytest.raises(BydCryptoError):
        aes_decrypt_hex("00" * 16, login_key("x"))


def test_config_rules() -> None:
    config = make_config()
    assert config.password == PASSWORD[:21]
    assert len(config.password) == 21
    for secret in (USERNAME, PASSWORD[:21], PIN, DEVICE):
        assert secret not in repr(config)
    for url in (
        "http://dilinkappoversea-eu.byd.auto",
        "https://byd.auto.evil.example",
        "https://evilbyd.auto",
        "https://user@dilinkappoversea-eu.byd.auto",
        "https://dilinkappoversea-eu.byd.auto:8443",
    ):
        with pytest.raises(ValueError, match=r"byd\.auto"):
            make_config(base_url=url)


async def test_reads_and_strict_tls(client: BydClient, cloud: FakeCloud) -> None:
    vehicles = await client.get_vehicles()
    assert [vehicle.vin for vehicle in vehicles] == [VIN]
    assert VIN not in repr(vehicles)
    capabilities = await client.get_capabilities(VIN)
    assert capabilities.supports("lock", default=False)
    assert not capabilities.dedicated_battery_heat
    realtime = await client.get_realtime(VIN)
    assert realtime.elec_percent == 71
    assert realtime.is_locked is True
    assert realtime.last_50km_ev == 15.2
    gps = await client.get_gps(VIN)
    assert (gps.latitude, gps.longitude) == (38.7223, -9.1393)
    assert "38.7" not in repr(gps)
    assert (await client.get_hvac(VIN)).is_on is False
    assert (await client.get_charging(VIN)).connected is False
    assert cloud.logins == 1
    for options in cloud.request_options:
        assert options["ssl"] is True
        assert options["allow_redirects"] is False


async def test_expired_session_logs_in_again(client: BydClient, cloud: FakeCloud) -> None:
    await client.get_vehicles()
    cloud.errors["/control/getStatusNow"] = ["1002"]
    await client.get_hvac(VIN)
    assert cloud.logins == 2


async def test_token_refresh_avoids_a_login(client: BydClient, cloud: FakeCloud) -> None:
    await client.get_vehicles()
    cloud.errors["/control/getStatusNow"] = ["1030"]
    await client.get_hvac(VIN)
    assert cloud.logins == 1
    assert "/app/token/refresh" in cloud.endpoints()


async def test_busy_is_probed_once(client: BydClient, cloud: FakeCloud) -> None:
    await client.get_vehicles()
    cloud.errors["/control/getStatusNow"] = ["1008", "1008"]
    before = cloud.endpoints().count("/app/account/getAllListByUserId")
    for _ in range(2):
        with pytest.raises(BydServiceBusyError):
            await client.get_hvac(VIN)
    assert cloud.endpoints().count("/app/account/getAllListByUserId") == before + 1
    assert cloud.logins == 1


async def test_busy_that_hides_an_expired_session(client: BydClient, cloud: FakeCloud) -> None:
    await client.get_vehicles()
    cloud.errors["/control/getStatusNow"] = ["1008"]
    cloud.errors["/app/account/getAllListByUserId"] = ["1002"]
    await client.get_hvac(VIN)
    assert cloud.logins == 2


async def test_guest_account_is_detected(client: BydClient, cloud: FakeCloud) -> None:
    await client.get_vehicles()
    cloud.guest = True
    await client.get_hvac(VIN)
    await client.get_hvac(VIN)
    types = [outer["userType"] for endpoint, _, outer in cloud.calls if "StatusNow" in endpoint]
    assert types == ["0", "1", "1"]


async def test_login_errors(client: BydClient, cloud: FakeCloud) -> None:
    cloud.errors["/app/account/login"] = ["1003"]
    await client.get_vehicles()  # a clock error is corrected and retried
    bad = BydClient(make_config(password="errada"), cloud)
    await bad.start()
    with pytest.raises(BydAuthenticationError) as info:
        await bad.get_vehicles()
    assert USERNAME not in str(info.value)
    await bad.close()


async def test_http_error_does_not_leak_the_body(client: BydClient, cloud: FakeCloud) -> None:
    cloud.status = 500
    with pytest.raises(BydTransportError) as info:
        await client.get_vehicles()
    assert "secret" not in str(info.value)


async def test_sleeping_car(client: BydClient, cloud: FakeCloud) -> None:
    await client.get_vehicles()
    cloud.asleep = True
    with pytest.raises(BydDataUnavailableError):
        await client.get_realtime(VIN)
    with pytest.raises(BydDataUnavailableError):
        await client.get_gps(VIN)


async def test_unlock_checks_the_pin_first(client: BydClient, cloud: FakeCloud) -> None:
    await client.get_vehicles()
    await client.get_capabilities(VIN)
    cloud.calls.clear()
    await client.execute(VIN, Command.UNLOCK)
    assert cloud.endpoints() == [
        "/vehicle/vehicleswitch/verifyControlPassword",
        "/control/remoteControl",
        "/control/remoteControlResult",
    ]
    cloud.calls.clear()
    await client.execute(VIN, Command.LOCK)
    assert cloud.endpoints() == ["/control/remoteControl", "/control/remoteControlResult"]


@pytest.mark.parametrize("command", [Command.UNLOCK, Command.WINDOWS_OPEN])
@pytest.mark.parametrize("code", ["5005", "5006", "1008", "9999"])
async def test_critical_commands_fail_closed(
    client: BydClient, cloud: FakeCloud, command: Command, code: str
) -> None:
    await client.get_vehicles()
    cloud.errors["/vehicle/vehicleswitch/verifyControlPassword"] = [code]
    with pytest.raises(Exception, match=code):
        await client.execute(VIN, command)
    assert cloud.commands() == []


async def test_refused_pin_is_never_sent_again(client: BydClient, cloud: FakeCloud) -> None:
    await client.get_vehicles()
    cloud.pin = "000000"
    with pytest.raises(BydPinError):
        await client.execute(VIN, Command.LOCK)
    sent = len(cloud.calls)
    for command in (Command.LOCK, Command.UNLOCK):
        with pytest.raises(BydPinError):
            await client.execute(VIN, command)
    assert len(cloud.calls) == sent


async def test_command_outcomes(client: BydClient, cloud: FakeCloud) -> None:
    await client.get_vehicles()
    cloud.command_results = [{"res": 1}, {"res": 3, "message": "no"}]
    with pytest.raises(BydCommandError) as info:
        await client.execute(VIN, Command.LOCK)
    assert info.value.code == "rejected"
    cloud.command_results = [{"res": 1}] * 3
    with pytest.raises(BydCommandError) as info:
        await client.execute(VIN, Command.LOCK)
    assert info.value.code == "timeout"
    cloud.errors["/control/remoteControl"] = ["6024"]  # previous one still running
    await client.execute(VIN, Command.LOCK)


async def test_a_sent_command_is_not_repeated(client: BydClient, cloud: FakeCloud) -> None:
    await client.get_vehicles()
    cloud.errors["/control/remoteControlResult"] = ["1002"]
    with pytest.raises(Exception, match="1002"):
        await client.execute(VIN, Command.LOCK)
    assert len(cloud.commands()) == 1


async def test_opening_windows_needs_the_car_to_support_it(cloud: FakeCloud) -> None:
    cloud.learn_info = {"openWindowLearnInfo": 0}
    client = BydClient(make_config(), cloud)
    await client.start()
    await client.get_vehicles()
    await client.get_capabilities(VIN)
    with pytest.raises(BydNotSupportedError):
        await client.execute(VIN, Command.WINDOWS_OPEN)
    await client.execute(VIN, Command.WINDOWS_CLOSE)
    await client.close()


async def test_debug_log_has_no_secrets(
    client: BydClient, cloud: FakeCloud, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await client.get_vehicles()
    await client.get_capabilities(VIN)
    await client.get_realtime(VIN)
    await client.get_gps(VIN)
    await client.execute(VIN, Command.UNLOCK)
    cloud.errors["/control/getStatusNow"] = ["1005"]
    with pytest.raises(Exception, match="1005") as info:
        await client.get_hvac(VIN)
    logged = caplog.text + str(info.value)
    assert "getGpsInfoResult" in logged
    for secret in (
        *(USERNAME, PASSWORD[:21], PIN, VIN, DEVICE, "38.7223", "-9.1393", "987654321"),
        *("sign-token-1", "encry-token-1", "refresh-token-1"),
    ):
        assert secret not in logged
