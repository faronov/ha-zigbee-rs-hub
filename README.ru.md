[English](README.md) | **Русский**
<!-- source: README.md sha256:97e0baedec1a -->

<img src="https://raw.githubusercontent.com/faronov/ha-zigbee-rs-hub/main/docs/images/logo.png" alt="zigbee-rs hub" width="360">

# zigbee-rs hub для Home Assistant

[![Открыть этот репозиторий в HACS вашего Home Assistant.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=faronov&repository=ha-zigbee-rs-hub&category=integration)

Подключает [zigbee-rs hub](https://github.com/faronov/zigbee-rs-hub) к Home
Assistant, локально и без MQTT.

![Устройства Zigbee на панели Home Assistant](https://raw.githubusercontent.com/faronov/ha-zigbee-rs-hub/main/docs/images/dashboard.png)

## Возможности

- Устройства, группы и сцены Zigbee
- Кнопки и пульты как триггеры автоматизаций
- Обновление хаба, его радио и устройств
- Автоматические резервные копии сети Zigbee
- Перенос из ZHA и Zigbee2MQTT без повторного подключения устройств

| | |
|---|---|
| ![Страница розетки в Home Assistant](https://raw.githubusercontent.com/faronov/ha-zigbee-rs-hub/main/docs/images/device.png)<br>Розетка с измерением мощности | ![Триггеры кнопки в редакторе автоматизаций](https://raw.githubusercontent.com/faronov/ha-zigbee-rs-hub/main/docs/images/automation.png)<br>Нажатия кнопки как триггеры автоматизаций |

## Установка

1. Нажмите кнопку выше и скачайте интеграцию в HACS.
2. Перезапустите Home Assistant.
3. Откройте **Настройки › Устройства и службы**:
   - хаб нашёлся сам: нажмите **Добавить** и удерживайте кнопку на хабе
     3–10 секунд;
   - хаб не нашёлся: выберите **Добавить интеграцию › zigbee-rs hub**, введите
     его адрес и API-токен.

Нужен Home Assistant 2025.6 или новее.

## Подробнее

- [Все функции и настройки](https://github.com/faronov/ha-zigbee-rs-hub/blob/main/docs/reference.ru.md)
- [Что нового](https://github.com/faronov/ha-zigbee-rs-hub/releases)
- [Сообщить о проблеме](https://github.com/faronov/ha-zigbee-rs-hub/issues)

Лицензия: [Apache 2.0](https://github.com/faronov/ha-zigbee-rs-hub/blob/main/LICENSE-APACHE) или [MIT](https://github.com/faronov/ha-zigbee-rs-hub/blob/main/LICENSE-MIT).
