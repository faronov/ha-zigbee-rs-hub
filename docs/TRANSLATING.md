**English** | [Русский](TRANSLATING.ru.md)

# Translating

This repository has two kinds of translations: the documentation (English
and Russian Markdown files) and the integration's texts in Home Assistant's
UI.

## Documentation

- `X.md` is the English source of truth; its Russian translation is
  `X.ru.md` next to it. Files that need no translation (the release notes in
  `CHANGELOG.md`) are listed in [`i18n-exclude.txt`](i18n-exclude.txt).
- The first line of `X.md` is `**English** | [Русский](X.ru.md)`; the first
  line of `X.ru.md` is `[English](X.md) | **Русский**`, the second
  `<!-- source: X.md sha256:<12 hex> -->`: the first 12 hex digits of the
  SHA-256 of the `X.md` it was translated from. Print it with
  `python3 tools/docs_i18n_check.py --hash X.md`.
- Change the English file first. Update the translation in the same pull
  request when you can, together with its `source:` line; otherwise CI warns
  that the translation is stale (a warning, not a failure).
- Links in `X.ru.md` point at the `.ru.md` files where they exist, else at
  the English ones; anchors follow the translated headings.
- Code blocks, commands, file paths, API names, JSON and config keys, log
  lines and the UI labels Home Assistant shows in English stay as they are.
- Russian style: natural technical Russian, short sentences, «вы» in
  instructions. Terms Russian-speaking Zigbee and Home Assistant users say
  in English stay in Latin script (Zigbee, Home Assistant, ZHA,
  Zigbee2MQTT, NCP, OTA); otherwise: coordinator «координатор», router
  «роутер», end device «конечное устройство», sleepy end device «спящее
  конечное устройство (SED)», firmware «прошивка», backup «бэкап (резервная
  копия)», pairing/join «подключение», permit join «разрешить подключение»,
  web UI «веб-интерфейс».
- Never publish identifiers of a real network or lab: channels, PAN and
  extended PAN IDs, IEEE/MAC and NWK addresses, IP addresses, host names,
  SSIDs, serial numbers, keys. Use generic examples.

`python3 tools/docs_i18n_check.py` (standard library only; CI's `docs` job)
checks that every pair exists, the switch and `source:` lines, and that the
relative links and same-file anchors of both files resolve.

## Home Assistant UI

- `custom_components/zigbee_rs_hub/strings.json` is the source: config and
  options flows, entities, repair issues, exceptions, actions and their
  fields (`services.yaml` holds only the selectors), select options
  (`selector`).
- `translations/en.json` is `strings.json` with Home Assistant's common
  strings (`[%key:common::…%]`) written out: custom integrations load the
  `translations/` files only.
- `translations/ru.json` has exactly the keys of `en.json`, every
  `{placeholder}` kept as it is, no HTML.

`tests/test_translations.py` (pytest, CI's `test` job) checks all three and
that the translation keys the code uses exist.
