**English** | [Русский](README.ru.md)

<img src="https://raw.githubusercontent.com/faronov/ha-zigbee-rs-hub/main/docs/images/logo.png" alt="zigbee-rs hub" width="360">

# zigbee-rs hub for Home Assistant

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=faronov&repository=ha-zigbee-rs-hub&category=integration)

Connects a [zigbee-rs hub](https://github.com/faronov/zigbee-rs-hub) to Home
Assistant, locally and without MQTT.

![Zigbee devices on a Home Assistant dashboard](https://raw.githubusercontent.com/faronov/ha-zigbee-rs-hub/main/docs/images/dashboard.png)

## Features

- Zigbee devices, groups and scenes
- Buttons and remotes as automation triggers
- Updates of the hub, its radio and the devices
- Automatic backups of the Zigbee network
- Import from ZHA and Zigbee2MQTT without pairing again

| | |
|---|---|
| ![The device page of a plug](https://raw.githubusercontent.com/faronov/ha-zigbee-rs-hub/main/docs/images/device.png)<br>A plug with power measurement | ![The triggers of a button in the automation editor](https://raw.githubusercontent.com/faronov/ha-zigbee-rs-hub/main/docs/images/automation.png)<br>Button presses as automation triggers |

## Installation

1. Press the button above and download the integration in HACS.
2. Restart Home Assistant.
3. Open **Settings › Devices & services**:
   - your hub was found: press **Add**, then hold the button on the hub for 3 to
     10 seconds;
   - it was not found: choose **Add integration › zigbee-rs hub** and enter its
     address and API token.

Needs Home Assistant 2025.6 or newer.

## More

- [All functions and settings](https://github.com/faronov/ha-zigbee-rs-hub/blob/main/docs/reference.md)
- [What's new](https://github.com/faronov/ha-zigbee-rs-hub/releases)
- [Report a problem](https://github.com/faronov/ha-zigbee-rs-hub/issues)

License: [Apache 2.0](https://github.com/faronov/ha-zigbee-rs-hub/blob/main/LICENSE-APACHE) or [MIT](https://github.com/faronov/ha-zigbee-rs-hub/blob/main/LICENSE-MIT).
