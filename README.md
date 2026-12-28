# BYD Custom for Home Assistant

[![HACS](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/docs/faq/custom_repositories/)
[![Security audit](https://github.com/Edocsil90/hass-byd/actions/workflows/security-audit.yml/badge.svg)](https://github.com/Edocsil90/hass-byd/actions/workflows/security-audit.yml)
[![Validate](https://github.com/Edocsil90/hass-byd/actions/workflows/validate.yml/badge.svg)](https://github.com/Edocsil90/hass-byd/actions/workflows/validate.yml)

BYD vehicles in Home Assistant, with the API client built in: it installs neither `pyBYD` nor any other package. It reads telemetry, receives real-time updates over MQTT, and controls the locks, climate, windows and heating.

> [!WARNING]
> Unofficial project, not affiliated with BYD. It uses the private API of the app, which can change without notice. Remote commands act on a real car: use them at your own risk.

## Before you install

1. **Create a BYD account just for Home Assistant.** BYD allows one session per account; if you use your own, the app gets logged out.
2. **Share the car with that account** in the app (*Family and friends*), with permission to control it and, if you want the map, to see its location. Accept the invitation in the new account.
3. **Set the control PIN (6 digits) while logged in to the new account.** Each account has its own PIN: the one of the main account does not work.
4. **Mind the password:** the BYD app only uses the first 21 characters. The integration cuts it the same way, so you can type it in full.

Requires Home Assistant 2026.2 or newer.

> [!IMPORTANT]
> Use Home Assistant **2026.12.2 or newer**. Earlier versions have [critical security flaws](https://www.home-assistant.io/blog/2026/12/11/critical-security-update-in-home-assistant-2026-12-2/) in the `orjson` library. The flaws are in Home Assistant, not in this integration, but they affect the whole installation.

## Installation

**HACS (recommended)**

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Edocsil90&repository=hass-byd&category=Integration)

Or by hand: in HACS, ⋮ menu → *Custom repositories* → `https://github.com/Edocsil90/hass-byd`, type *Integration* → download **BYD Custom** → restart Home Assistant.

**Manual:** copy `custom_components/byd_custom` to the `custom_components` folder of your configuration and restart.

Then go to *Settings → Devices & services → Add integration → BYD Custom*. The country of the account decides the server; Portugal uses the European one.

## Options

| Option | Default | Notes |
|---|---|---|
| Ask for the PIN to unlock and to open windows | On | See [PIN](#pin) |
| Telemetry interval | 300 s | Every reading wakes the car up. If BYD answers "busy", the interval grows by itself, up to 8 times. |
| Track the location | On | When off, the position is never requested |
| Location interval | 600 s | |
| Climate duration | 15 min | The car switches the climate off afterwards |
| Receive updates in real time (MQTT) | On | Without MQTT everything still works, by polling |

To change the PIN, the password or the country, use *Reconfigure* in the menu of the integration.

## Entities

| Type | Entities |
|---|---|
| Lock | Doors |
| Climate | On/off, temperature, fan (1 to 7), maximum heat and cool |
| Switches | A/C at 21 °C, windows, battery heating, steering wheel heating, disable polling |
| Device tracker | Position of the car |
| Sensors | Battery, range, odometer, speed, temperatures, tire pressures, power, charging, consumption, fuel (hybrids) |
| Binary sensors | Online, charging, charger connected, doors, windows, locks, A/C |

Only the commands the car declares it supports are created. The windows open just a crack, to ventilate: BYD does not allow more than that remotely.

While the car sleeps, BYD does not report the state of the locks. The integration then shows "unknown" instead of repeating an old value.

## PIN

To unlock the car and to open the windows, the PIN is checked twice: here, against the saved one, and with BYD, right before the command.

**On screen,** the lock asks for the PIN when unlocking. Locking never does.

**In an automation,** provide it:

```yaml
action: lock.unlock
target:
  entity_id: lock.byd_seal_lock
data:
  code: !secret byd_pin
```

**The windows** have an action of their own, because a switch cannot ask for a PIN (the switch still closes them). With this script, Home Assistant asks for the PIN when you run it:

```yaml
script:
  open_car_windows:
    alias: Open car windows
    trace:
      stored_traces: 0
    fields:
      pin:
        name: PIN
        required: true
        selector:
          text:
            type: password
    sequence:
      - action: byd_custom.open_windows
        data:
          pin: "{{ pin }}"
```

If you would rather not type it every time, turn the option off. The saved PIN is still checked with BYD.

## Migrating from `hass-byd-vehicle`

Both integrations can be installed at the same time: the domain, the `unique_id`s (`byd_custom_…`) and the devices are different. The action `byd_custom.adopt_legacy_entity_ids` then hands the old `entity_id`s over to the new entities, including the ones you renamed, so dashboards and automations keep working.

1. Make a backup.
2. **Disable** the old integration (⋮ menu → *Disable*). Do not remove it yet. This keeps the two from fighting over the session of the same account.
3. Install and set up BYD Custom.
4. In *Developer tools → Actions*, run `byd_custom.adopt_legacy_entity_ids`. By default it only simulates, and shows what would change.
5. Run it again with `dry_run: false`. The old entities become `…_legacy`; nothing is deleted.
6. Check that everything works and remove the old integration. The earlier history stays with the `…_legacy` entities.

To review by hand:

- **Automations that use a `device_id`**: the device is new. Those that use an `entity_id` need no changes.
- **`charge_state`** changes from a number to text: `not_charging`, `charging`, `waiting`, `idle`.
- **`charge_remaining_time`** changes from `HH:MM` to minutes.

Features of the old integration that this one does **not** have: buttons (horn, lights, trunk, turning the car off), seat heating and ventilation, charging and climate schedules, starting a charge, OTA updates, message center, maintenance history, energy analysis and fault warnings.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Login refused | Wrong country, or the password of the main account instead of the dedicated one |
| "The account has no vehicles" | The invitation has not been accepted in the new account yet |
| Commands are off and there is a warning in *Repairs* | BYD refused the PIN. Check it in the app, then use *Reconfigure* |
| The app keeps getting logged out | The app and Home Assistant use the same account |
| The data does not change | The car is asleep or out of coverage; the last values are kept |

For a detailed log, already without personal data:

```yaml
logger:
  logs:
    custom_components.byd_custom: debug
```

The diagnostics can be downloaded from the ⋮ menu of the integration, and are redacted too.

## Development

```bash
pip install -r requirements_lint.txt -r requirements_test.txt
ruff check . && ruff format --check . && bandit -r custom_components && pytest
```

The tests use a simulated BYD cloud that speaks the encrypted protocol; they need neither an account nor a car.

```text
custom_components/byd_custom/
├── api/               client, independent of Home Assistant
│   ├── client.py      session, signed requests, readings and commands
│   ├── mqtt.py        MQTT 5 client on asyncio
│   ├── crypto.py      encryption and signatures of the protocol
│   ├── models.py      dataclasses and data validation
│   └── redaction.py   masking of sensitive data
├── coordinator.py     vehicle state, commands and PIN check
├── services.py        actions
└── …                  platforms, configuration and diagnostics
```

## Security, license and credits

See [SECURITY.md](SECURITY.md). The code is released under the [MIT](LICENSE) license.

The protocol knowledge comes from [pyBYD](https://github.com/jkaberg/pyBYD) and [hass-byd-vehicle](https://github.com/jkaberg/hass-byd-vehicle) by Joel Kåberg, also MIT. The [NOTICE](NOTICE) lists what was adapted and where the file `bangcle_tables.bin` comes from.
