# Security policy

## Reporting a vulnerability

Do not open a public issue. Use **Security → Report a vulnerability** in this repository (private reporting on GitHub) and include the version, the steps to reproduce and the impact. Only the latest version receives fixes.

Before you send logs or diagnostics, make sure they contain no personal data. The integration masks it, but other parts of Home Assistant may not.

## Good practices

1. **Use a BYD account just for Home Assistant** and share the car with it in the app, with only the permissions it needs. If the installation is compromised, removing the share is enough.
2. **Use a unique password.** BYD only considers the first 21 characters; pick a random one of exactly that length.
3. **Change the control PIN** every six months, and right away when someone with access to Home Assistant should no longer have it, when a phone with the app is lost, or after sharing a backup. Change it in the BYD app, then under *Reconfigure* in the integration.
4. **Keep the PIN request on** for unlocking and for opening windows.
5. **Do not expose Home Assistant directly to the Internet** without HTTPS and multi-factor authentication.
6. **Treat backups like credentials**, and encrypt them.
7. **Keep Home Assistant up to date.** Versions before 2026.12.2 have [critical flaws](https://www.home-assistant.io/blog/2026/12/11/critical-security-update-in-home-assistant-2026-12-2/) in the `orjson` library.

## What the integration guarantees

The references are to the OWASP Top 10 of 2021.

| Risk | Measure |
|---|---|
| Interception (A02, A05) | HTTPS, and MQTT over TLS, always validating the certificate and the server name. There is no option to turn validation off. Redirects, servers outside `byd.auto` and brokers given as an IP address are refused. |
| Malicious data (A03, A08) | All JSON is limited in size and depth, and every field is validated by type and range. An implausible value becomes "unknown". There is no `eval`, `exec`, `pickle` or shell command. |
| Data leaking into logs (A09) | The password, PIN, tokens, VIN, e-mail address and coordinates are replaced with `***REDACTED***` in every log, error and diagnostics file of the integration. Entity identifiers use a hash of the VIN. |
| Opening the car without permission (A01, A07) | Unlocking and opening windows require the PIN, compared locally in constant time, with a 5-minute lockout after 5 mistakes. Right before each of these commands the PIN is also checked with BYD; if that check fails, for whatever reason, nothing is sent. |
| BYD blocking remote control | A refused PIN is never sent again. A PIN mistyped in Home Assistant never reaches BYD. |
| Repeated commands | A command already handed to the car is never sent again automatically. |
| Vulnerable dependencies (A06) | The integration installs no packages. Bandit and Ruff run on every push, and Dependabot watches the tools. The GitHub actions are pinned by hash. |

The local PIN request can be turned off in the options. The check with BYD cannot.

## What it cannot guarantee

- **Credentials are stored on disk in clear text.** Home Assistant keeps them in `.storage/core.config_entries`, as it does for every integration. Anyone who can read that file, or an unencrypted backup, has access to the car.
- **The cryptography of the protocol is BYD's, and it is weak** (MD5, SHA-1, AES with a null IV, known keys). It is only used to talk to the servers. Confidentiality depends on TLS.
- **The PIN can end up in the traces of an automation**, even when it comes from `!secret`. Only administrators can see them; use `trace: stored_traces: 0` in those automations.
- **Home Assistant itself records the position** in its history, because it is the state of an entity. Turn tracking off in the options, or exclude the entity from the `recorder`.
- **Whoever administers Home Assistant can turn the PIN request off** in the options of the integration.
