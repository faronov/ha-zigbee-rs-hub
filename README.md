**English** | [Русский](README.ru.md)

# zigbee-rs hub for Home Assistant

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=faronov&repository=ha-zigbee-rs-hub&category=integration)

A Home Assistant custom integration (`zigbee_rs_hub`) for
[zigbee-rs-hub](https://github.com/faronov/zigbee-rs-hub): the ESP32-S3 Thread
Border Router hub with an ESP32-H2 NCP, the SONOFF Dongle Max, the lite
edition (HamGeek HMG-01 Plus) and the hub's other boards, the Linux hub (also
as the [zigbee-rs hub add-on](https://github.com/faronov/ha-addons)), or
`hubctl serve` on a desktop. It is a thin bridge over the hub's
WebSocket JSON API ([`docs/device-support.md`](https://github.com/faronov/zigbee-rs-hub/blob/main/docs/device-support.md),
sections 4 and 14–15): no Zigbee logic and
no per-device code in Home Assistant; the hub decides which entities a device
has, and the integration maps them 1:1 onto HA platforms.

- Config flow (host, port, API token), reauthentication and reconfiguration.
- One persistent WebSocket connection (HA's aiohttp session), `local_push`:
  a snapshot on (re)connect, then the hub's deltas; no polling. Reconnects
  with exponential back-off (1 s → 60 s); entities are unavailable while the
  hub is away. An application-level keepalive (`hub/info` every 60 s, 10 s
  timeout) drops a hub that stopped answering.
- A HA device per Zigbee/GP device (`identifiers` = hub device id,
  manufacturer, model, model ID, software/hardware version, IEEE or GPD
  source ID as serial number, `via_device` = the hub), plus a hub device with
  a **Connection** sensor and a **Permit join** button. With API 1.1 hubs the
  hub device also has **Permit join** (on while the network accepts joins,
  closing on time even if the closing event is missed), **Permit join ends**
  (a timestamp HA shows as a countdown), **Network state** (with PAN ID,
  extended PAN ID, update ID, ownership and NCP session as attributes) and
  **Channel**; its hardware version shows the NCP board and firmware.
- Entities for all platforms the hub serves: `sensor`, `binary_sensor`,
  `switch`, `light`, `number`, `select`, `button`, `text`, `event`, `cover`,
  `climate`, `lock`, `fan`, `siren`, `valve`, `scene`.
- **Device triggers** for buttons and remotes: every event type of a
  device's `event` entities (`event_types` of the hub's entity record: `on`,
  `off`, `toggle`, `brightness_step_up`, `single`, `double`, `hold`,
  `arrow_left_click`, …; no per-device code) is a trigger of the device in
  the automation editor ("Action: Single press"), subtype = the entity's key
  (with `_<endpoint>` when the key exists on several endpoints). They fire on
  the bus event `zigbee_rs_hub_action` (`device_id`, `device`, `uid`,
  `entity_id`, `type`, `subtype`, `endpoint`, `attributes`), sent for every
  `entity_event`, also while the event entity is disabled. Common event
  types and subtypes are translated; others show as the hub names them.
- Zigbee groups of the hub (device-support 14.9): a device per group with
  members (`grp:<id>`, model "Zigbee group"), its `light` (or `switch`) with
  the aggregated state, commands sent as one groupcast, and its scenes as HA
  scenes (`scene.turn_on` → Recall Scene, with `transition`). Deleting the
  group device deletes the group on the hub. Two hubs may use the same group
  number: each group has its own entities, whichever hub loads first. Before
  Home Assistant 2026.8 the two groups share one device page; delete such a
  group from the page's menu of its hub, `zigbee_rs_hub.remove_device`
  refuses it.
- **Firmware** (`update`), one per device with a Zigbee OTA client, on hubs
  with the OTA server (`ota` in `hub/info`, device-support 14.11): installed
  version (the device's OTA file version, `0x…` as ZHA shows it), the
  newest image stored on the hub for it, install (`ota/start`; the device is
  notified, a sleepy one when it wakes) and download progress. A newer
  image in the OTA index the hub names (`index_url`, Koenkk/zigbee-OTA by
  default; fetched daily by Home Assistant, not by the hub) counts as the
  latest version: Install downloads it and checks its SHA-512, then
  uploads it (hubs with an image store: the 8 MB images) or **streams** it
  (a hub built without the store: the 4 MB Thread BR images and the lite
  edition; Home Assistant serves the blocks while
  the device downloads; the file is kept in `.storage/zigbee_rs_hub_ota/`
  until the update is done and offered again after any reconnect, so a
  hub or HA restart does not lose the download). Images can also be given
  from the hub's web UI (Updates tab) or with `hubctl ota-upload` /
  `ota-stream`. The 4 MB images up to hub 0.5.0 have no Zigbee OTA (no
  `ota` in `hub/info`): no update entities.
- **Backups of the network in Home Assistant**: the hub's Open ZigBee
  Coordinator Backup **with the keys** (`network/backup`: network key,
  Trust Center and device link keys, frame counters, devices and the hub's
  groups) plus a read-only snapshot of the hub's other data (device
  records with their names, automations, reporting defaults, time zone,
  user definitions' list, OTA settings: the hub has no API that exports
  or imports them), kept as
  `.storage/zigbee_rs_hub_backups/<entry id>/<UTC time>_<reason>.json`
  (mode 0600, directory 0700). Home Assistant's own backups include
  `.storage`, so they carry these files too (keep HA's backups private;
  its automatic backups are encrypted by default since 2025.1). The
  options are in *Configure* → *Backups*. A backup is taken every
  **24 h** (*Hours between scheduled backups*, 0: none; HA checks
  hourly, the first time five minutes after set-up), **two minutes after a
  change** (a device joined or was removed, the channel changed, a network
  was formed, restored or imported; *Back up after network
  changes*), before a restore and before a radio firmware update, and by
  **`zigbee_rs_hub.backup_now`**; the newest **10** are kept
  (*Backups to keep*): scheduled and on-change backups are deleted
  before the others (those before a restore or a firmware update, the
  replaced networks', manual ones), and the file a restore reads never is.
  Only a backup with the network key is kept (a hub
  whose NCP locks the key export cannot be backed up). A **Last backup**
  diagnostic sensor on the hub device shows when, with the file, reason,
  devices, PAN, extended PAN ID and channel, the stored files and the last
  attempt's error, and `orphaned_backups`, the backups of removed hubs.
  Keys are never logged nor shown in states or diagnostics. Automatic
  backups need the network up.
- **Backups outlive the hub's entry**: deleting the integration entry
  keeps `.storage/zigbee_rs_hub_backups/<entry id>/` (a disaster-recovery
  asset: a replacement dongle or a re-added hub gets another entry ID, and
  the old backups are what restores its network). **`zigbee_rs_hub.list_backups`**
  (administrators) lists every hub's backups, those of removed entries
  too, with the `<entry id>/<file>` path `restore_backup` takes (no keys);
  **`zigbee_rs_hub.delete_backups`** (administrators; `entry_id`, an
  optional `file`, `confirm`) deletes a hub's backups or one of them. The
  files hold the network's keys: delete those of a network you no longer
  run.
- **`zigbee_rs_hub.restore_backup`** (administrators; `file`: a name from
  the sensor's `backups` — a name only in another hub's backups is found
  there —, `<entry id>/<file>` of any hub's backups, also a removed
  one's, or a path HA may read, also a ZHA or Zigbee2MQTT backup file;
  nothing outside the backup directories without `allowlist_external_dirs`)
  puts a backup's network onto the hub's radio
  with `network/restore`, the devices sent in batches of 8 as the hub's web
  UI does. **It replaces the network on the radio**: only to recover this
  network or move it to this hub, never while another coordinator runs
  it. The running network is backed up first (`skip_backup` skips that,
  here and on the hub), and the hub's own backup of the network it
  replaced (also when a restore fails after the leave) is kept as a
  `replaced` file: hub 0.4.1 answers it with the restore, hub 0.4.2 (API
  1.4) answers a summary without keys (`previous_backup`) and the file is
  fetched from `network/backup/replaced` (or `network/backup/last`). The
  hub's safety rules apply unchanged: a radio that runs or stores a
  network needs `force` (refused before any backup is taken), records of
  another network on the hub
  `confirm`, an EmberZNet radio's one-time IEEE token
  `confirm_ieee_write_once`; `allow_ieee_change: false` keeps the radio's
  IEEE. A radio without room for the link keys of all devices needs
  `confirm_fewer_keys` (hubs with API 1.19 ask for it; the error says how
  many devices, and whether to update the radio first). Only the network is
  restored: names, automations and settings of the snapshot are for
  reference.
- **Hub firmware** (`update`, on the hub device) on hubs with the
  self-update API (`firmware` in `hub/info` `maintenance`: the SONOFF
  Dongle Max, `zrh-donglem` 0.3.0 or newer): the installed version from
  `hub/info`, the newest `hub-v*` release of
  [faronov/zigbee-rs-hub](https://github.com/faronov/zigbee-rs-hub/releases)
  (checked 90 s after set-up, then every 12 h, and by *Check for updates*;
  pre-releases are skipped), its release notes and link. The image is the
  one `release-manifest.json` lists for this hub: the board whose
  `firmware` is the running image's (`zrh-donglem`), of the same edition
  (`devtools` or standard, `hub/info` `edition`) and PSRAM variant
  (`hub/system`). Install downloads it in Home Assistant, checks its
  SHA-256 against the manifest and the release's `SHA256SUMS`, uploads it
  in 4 KiB chunks (`firmware/begin`, `chunk`, `end`: the hub checks the
  image again and selects it) with progress, reboots the hub
  (`hub/reboot`) and waits for it to come back with the new version;
  *Back up* takes a backup first. An install that fails or is cancelled
  aborts its upload (`firmware/abort`); an upload left on the hub (the
  connection dropped) is aborted by the next install when its `written`
  does not move for a few seconds, while another client's upload that
  goes on is not touched. A Dongle Max still holding SONOFF's
  application in the other slot (its first self-update) is updated only
  with *Configure* → *Hub firmware* → *Allow the first hub update to
  replace SONOFF's firmware* (shown for such hubs only): afterwards the way back to SONOFF's firmware is USB only.
  The ESP32-S3 Thread Border Router hub on the **safeboot layout** (hub
  0.5.0: `firmware/status` `method: safeboot`, its updater in `factory`;
  zigbee-rs-hub docs/safeboot.md) is updated through its updater: the
  image is the board `firmware/status` names (`thread-br-s3-hub-4mb-opi`
  …); Install downloads and checks it as above, asks the hub to reboot into
  its updater (`firmware/safeboot {for: upload}`), waits for the updater
  on the hub's address (`GET /status`, `mode: safeboot`, up to 150 s),
  POSTs the image to its `/upload` with the API token and its SHA-256
  (progress), and waits for the hub to come back with the new version
  (it is away some 30–90 s; an image that never confirms itself makes the
  updater put the last good release back, and the install reports the
  version the hub came back with). The lite edition (HamGeek HMG-01 Plus,
  `zrh-lite` / `zrh-lite-znp`, on its safeboot table: hub firmware after
  0.5.0) is updated the same way, its image the release's `hmg01-plus` or
  `hmg01-plus-znp` entry as `firmware/status` names it (its updater runs on
  Ethernet or Wi-Fi). Hubs without the API get no entity: the S3 with the
  tables of 0.4.x (install 0.5.0 with the web flasher once), a lite hub on
  0.5.0's interim table.
  Every board of a release updates the same way, by the release entry its
  `firmware/status` `board` names (hub 0.7.0 also: SONOFF Zigbee Bridge
  Pro `zbbridge-pro`, AVATTO GW90-TI `avatto-gw90`, eWeLink ZB-GW03
  `eachen-zb-gw03`, SONOFF ZBBridge-PR2 `sonoff-zbbridge-pr2` and
  `sonoff-zbbridge-pr2-matter`, the Dongle Max `sonoff-dongle-max`); a hub
  0.6.0 lists no `maintenance` until its NCP session is up, so the entity
  comes when the hub answers `firmware/status` or announces the list
  (`hub_updated`).
  A standalone **Linux hub** with its own update on (zigbee-rs-hub
  `self_update`; `firmware/status` `method: linux`, `board`
  `linux-<arch>`) is offered the release's `zigbee-rs-hub-<version>-linux-<arch>`
  binary (not a board of the manifest: no repair issue). A hub that
  downloads releases itself (`online`) is asked to install the tag
  (`firmware/update`: it checks the signed manifest and the binary's
  statement with its own keys) and followed until it is back with the new
  version; one that does not (the MIPS builds) gets the binary uploaded
  with its signed statement (`firmware/begin` … `end`, then `hub/reboot`).
  A Linux hub without its own update (a package, the container, the
  add-on) lists no `firmware` and gets no entity.
  **Where to find it**: Home Assistant lists an update entity in
  *Settings › Updates* only while it offers an update. Otherwise it is on
  the hub's device page (*Settings › Devices & services › zigbee-rs hub*,
  the hub's device, section *Configuration*: **Hub firmware**) and shows
  *Up-to-date*, also when the check found nothing it may offer. Its
  attribute `update_check` tells what the last check found: `ok`, or why
  nothing is offered (the check failed, the release is not signed or is
  older than the hub's firmware, the release has no image for this hub);
  `board`, `image`, `release_board` and `install_method` show what the
  image is picked by. A release with no image for the hub raises a repair
  issue (*release … has no image for this hub*) naming the board the hub
  reports and the release's boards.
- **Release signatures** (both firmware entities; zigbee-rs-hub
  [docs/release-signing.md](https://github.com/faronov/zigbee-rs-hub/blob/main/docs/release-signing.md)):
  the release's `release-manifest.json.sig` is checked with the Ed25519
  release keys shipped in this integration (`release_keys.py`), never with
  anything from the release itself: the current key `9f5af66f6b888699`
  and the next one, `67bc87d9f9844409` (a rotation). A release is offered
  only when its signature verifies (the summary says *signed, release key
  …*); an unsigned release (hub 0.6.0 and NCP 0.1.8 and earlier), a bad
  signature, an unknown key or a signed manifest of another release (its
  tag or repository) is not offered, nor a release older than the
  installed firmware: older releases are installed by hand (the web
  flasher, or the `ncp_update` action for the radio). The
  file's signed statement from the release's
  `image-signatures.json` goes with the upload (`release` in
  `firmware/begin`, `ncp/update/begin`), so the hub checks it with the
  keys of its own firmware too. The `ncp_update` action with a URL or a
  path stays a local upload (the hub says `unauthenticated`). A hub whose
  updater cannot check signatures (`firmware/status` `trust`; the
  `zrh-safeboot` 0.1.x of hub 0.5.0 and 0.6.0, and of builds before the
  keys) gets a repair issue explaining the reflash that fixes it (a hub
  after 0.7.1 installs the signed updater itself: Settings › Firmware in
  its web UI; older hubs over USB). Such a hub reports its updater's own
  install (`firmware/status` `updater`, API 1.14): while the updater is
  written its keys are `unknown` and no issue is raised; an install cut
  short raises **its updater is broken**, which the next install ends.
- **Radio firmware** (`update`, on the hub device) on hubs with the NCP
  updater (`ncp_update` in `maintenance`: the SONOFF Dongle Max's MG24
  through its Gecko bootloader, hub firmware 0.4.2 or newer; the Thread BR
  S3's H2 through its ROM loader, hub 0.5.0: the app image in the
  release's `boards[]` of the board the hub names in `ncp/update/status`
  `release_board` (hub 0.7.0; e.g. the ZBBridge-PR2's
  `sonoff-zbbridge-pr2-h2-ncp`), else `thread-br-h2-ncp`): the radio's
  firmware from `network/info` (`EmberZNet 7.4.5.0`, or the zigbee-rs ZRHP
  NCP's version as it reports it, `0.1.4-rc.1` included, so that the final
  `0.1.4` is newer). A newer `ncp-v*` release of
  [faronov/zigbee-rs](https://github.com/faronov/zigbee-rs/releases)
  (pre-releases are skipped) is offered only while the radio runs the
  zigbee-rs NCP, with the Dongle-M's image from its
  `release-manifest.json`: the `gecko_images` entry of board
  `sonoff-dongle-m-mg24-ncp`, chip family EFR32MG24 and `kind:
  application` (`efr32mg24-ncp-sonoff-dongle-m.gbl` since `ncp-v0.1.3`;
  its version from `app_version`). The release's NV clear
  (`efr32mg24-nv-clear.gbl`, `kind: maintenance`, which erases the
  network's storage) is never offered.
  Switching from SONOFF's EmberZNet to the zigbee-rs NCP, or back, is not
  an update: **`zigbee_rs_hub.ncp_update`** (administrators) takes any
  `.gbl` by `url` or `path` (optional `sha256`), uploads it in 4 KiB
  chunks for the hub to check (`ncp/update/begin`, `chunk`, `end`;
  `upload_only` stops there and reports what the image is), then, with
  `confirm`, backs up the network in Home Assistant (refused if that
  fails, unless `force`, which also lets the hub flash without its own
  backup) and starts the flash (`ncp/update/start`; `foreign` for any
  image but a zigbee-rs ZRHP NCP application, such as SONOFF's EmberZNet or
  an NV clear; `restore: false` leaves the kept network off the new
  firmware). The hub backs up and keeps the network itself, flashes,
  restarts on the new firmware and restores the network; the action waits
  for that (minutes) and answers the hub's update state. See
  [Replacing the MG24 firmware](https://github.com/faronov/zigbee-rs-hub/blob/main/docs/dongle-max.md#replacing-the-mg24-firmware-zigbee-rs-zrhp)
  for the images and the way back.
- Services: `zigbee_rs_hub.permit_join` (duration, Green Power window, a
  router to join through, **Pair without storage**: open joining although
  the hub could not open its storage, hub API 1.10), `zigbee_rs_hub.add_install_code` (a device's
  install code or its QR code's text, then joining opened, optionally to
  install codes only), `zigbee_rs_hub.reinterview_device`,
  `zigbee_rs_hub.reconfigure_device`, `zigbee_rs_hub.update_catalog`;
  for administrators `zigbee_rs_hub.remove_device` (below),
  `zigbee_rs_hub.backup_now`, `zigbee_rs_hub.restore_backup`,
  `zigbee_rs_hub.list_backups`, `zigbee_rs_hub.delete_backups` and
  `zigbee_rs_hub.ncp_update` (above).
- Migration from ZHA without pairing again
  ([`docs/migration.md`](https://github.com/faronov/zigbee-rs-hub/blob/main/docs/migration.md)):
  `zigbee_rs_hub.import_from_zha` reads ZHA's `zigbee.db` (zigpy schemas
  v12–v17) and its newest network backup (or `backup`, a file of ZHA's
  Download backup), with the names and areas of ZHA's devices in HA's
  registries, and previews the import on the hub (the answer, and a
  persistent notification); with `apply` (and `force`, `confirm`,
  `confirm_ieee_write_once`, `confirm_fewer_keys`, `keep_ieee`,
  `reconfigure`, `remove_missing`)
  it imports — refused while ZHA is loaded: disable ZHA first, never run
  both — and gives the hub's new devices ZHA's areas. Both migration
  services are for administrators only.
  `zigbee_rs_hub.copy_names_areas` gives the hub's devices the names set in
  HA and the areas of the same devices in ZHA or Zigbee2MQTT (MQTT
  discovery `zigbee2mqtt_0x…`), e.g. after an import from the web UI or
  hubctl; `overwrite` replaces names and areas the hub's devices have.
- Migration from Zigbee2MQTT without pairing again (admin service):
  `zigbee_rs_hub.import_from_z2m` reads Zigbee2MQTT's data directory:
  `path`, else the Zigbee2MQTT add-on's `data_path` option (its `/config`
  is HA's configuration directory; `/addon_config` is not readable from
  HA: copy the directory to `/share`), else whichever of
  `zigbee2mqtt` in HA's configuration directory (the add-on's default) and
  `/share/zigbee2mqtt` (its older default) has a `database.db` — data in
  both is refused, listing both with the time each changed last, since an
  add-on move leaves the old copy behind. It reads `database.db`,
  `coordinator_backup.json` and the friendly names of `configuration.yaml`
  (or the `devices.yaml`/`groups.yaml` it names; `!secret` values are not
  needed and read as empty), builds the hub's import document as
  `hubctl import z2m` does (the end-to-end test compares the two) and
  previews or, with `apply` and the same options as `import_from_zha`,
  imports. Applying is refused while Zigbee2MQTT may be running: its
  Supervisor add-on started (the states from `get_addons_list` on HA
  2026.4+, else from the Supervisor info or the add-on infos; on a
  Supervisor installation whose add-on states cannot be read, applying is
  refused too), or its bridge device (MQTT discovery,
  `zigbee2mqtt_bridge_…`, not the hub's own MQTT bridge) connected. The
  hub's devices take Zigbee2MQTT's friendly names; afterwards the areas,
  and names set in HA, of Zigbee2MQTT's MQTT devices go to the hub's new
  devices.
- **Network health.** The hub's own **Link quality** and **Last seen**
  sensors of every device are enabled (the hub marks them disabled by
  default; RSSI stays disabled; entities already in HA keep their
  setting). Each Zigbee device also gets **Network address** (`0x1A2B`),
  **Interview** (`complete`, `partial`, `imported` — migrated, not heard
  yet —, `in_progress`), **Parent** (from the last network map: the parent
  of an end device, `Coordinator` or its name in HA, with the link quality,
  depth and the coordinator's route as attributes) and **Interview
  resumes** (`devices/diagnostics`, read every 30 minutes), all diagnostic
  and disabled by default. The hub device has **Devices** (Zigbee and Green
  Power), **Offline devices** (with their names), **Routers** and **End
  devices** (by the network map's node types, else mains-powered devices
  count as routers). `zigbee_rs_hub.scan_topology` runs the hub's network
  map (`network/topology`, a background job on the hub: the coordinator's
  and every router's neighbour and routing tables, up to 150 s; `routes:
  false` skips the routing tables, `refresh: false` returns the last map)
  and returns it as the action's response; the last map is kept for the
  entry diagnostics and the Parent sensors, also when another client (the
  web UI's network map) ran it. Drawing the map in HA is not part of this.
  With hub API 1.11 (`network/health`) the hub device also has **Network
  health score** (100 down, with its `grade` — `good`, `fair`, `poor` —,
  the `reasons` and the devices that are weak links as attributes), and
  each Zigbee device a **Weak link** binary sensor (a problem sensor:
  on while the hub flags its link — a low average LQI or RSSI, frequent
  route changes, failed deliveries, rejoins —, the `reasons`, LQI, RSSI,
  route changes a day, rejoins and failed requests as attributes;
  diagnostic, disabled by default). Both are read on connect, every ten
  minutes while either is enabled and after a device joins or goes, and
  follow the hub's `health`
  events at once.
- **Bindings and groups** (API 1.3 hubs): `zigbee_rs_hub.bind` /
  `unbind` (source device, its endpoint — by default the first with all
  the clusters, client clusters first —, `clusters` as numbers, `0x…` or
  names such as `on_off`, `level_control`, `color_control`; target a
  device and endpoint — by default the first serving the clusters — or a
  group), `read_bindings` (Mgmt_Bind_req; the table and the requests not
  answered yet), `group_create` (name, optional ID, `hub_member`),
  `group_remove` (`force`), `group_add_member` / `group_remove_member`
  (device and endpoint, by default the first with the Groups cluster). The
  services wait `wait` seconds (10) for the device and answer with each
  request's state: `bound`/`unbound`/`ok`, `pending`, `failed` with the
  device's status, or `queued` — a sleepy device gets the request when it
  is next heard from (press a button, or wait for its check-in).
- **Hub settings**, each only where the hub has the API (`maintenance` in
  `hub/info`; also when the hub reports it after HA connected), for
  administrators: HA lets every user control entities, so the setting
  entities refuse a change asked for by a user who is not an
  administrator (automations and scripts may change them).
  - The **MQTT bridge**'s broker, port, user name, password and base topic
    are set in the entry's options (*Configure* → *MQTT bridge*;
    `mqtt/config/set`): options flows are for administrators and their
    input never goes on the event bus (an entity's `set_value` would put a
    password in the recorder's events). The password is write-only — the
    hub never returns it, the form leaves it empty and keeps the stored one
    — and it is removed when the broker or the user name changes without a
    new one, so it never goes to another broker. Nothing of it is stored in
    the entry. On the hub device: an **MQTT bridge** switch (on/off) and a
    diagnostic **MQTT bridge** status sensor (`mqtt/status`, read every
    minute: state, broker, base topic, whether a password is set, last
    error, counters).
  - **Zigbee TX power** (number, dBm, antenna-referred; the NCP rounds down
    to its radio's steps; `network/set_tx_power`) and **NCP log level**
    (select, `network/ncp_log`, zigbee-rs NCPs of hubs that have it).
  - **Channel change**: the select only stages a channel (with a warning
    notification), the admin action `zigbee_rs_hub.change_channel` with
    `confirm: true` moves the network (`network/change_channel`; channel
    from the select or `channel`). Every device must follow a channel
    change; sleepy ones find the network when they wake, some only after a
    rejoin.
- **Alarm panel** (hub 0.7.3, API 1.16; not the ZB-GW03 image, whose hub
  answers `unsupported`): the hub's IAS ACE alarm panel, which Zigbee
  keypads arm and disarm, is an `alarm_control_panel` entity on the hub
  device while it is enabled: *disarmed*, *armed home*, *armed night*,
  *armed away*, *arming* (the exit delay), *pending* (the entry delay) and
  *triggered*, with the attributes `alarm` (`none`, `burglar`, `fire`,
  `emergency`, `police_panic`, `fire_panic`, `emergency_panic`),
  `exit_delay`, `entry_delay` (s) and `delay_ends` (when the running delay
  ends). It is read on every connection (`alarm/get`) and follows the hub's
  `alarm_panel` events; nothing is polled. Until the read of a connection
  succeeds the entity is unavailable (never the state from before the
  hub was away), and a failed read is asked again, less often each time,
  while the connection lasts; an answer older than an event that came
  after its request is dropped. The hub checks the code as for a
  keypad: disarming needs it, arming too when *Arming needs the code* is on
  (HA's `code_arm_required`); a wrong one changes nothing. In alarm or its
  entry delay arming is refused (not ready, as a keypad's Arm), also on
  hub 0.7.3, whose `alarm/set` would arm: disarming ends them. HA asks for it
  as text (the hub's code is 1 to 16 characters). **Trigger** goes through
  the hub's entry delay (`pending`), as HA's manual panel does; the panel
  does not trigger on sensors by itself: an automation triggers it. The
  panel is set up in the entry's options (*Configure* → *Alarm panel*,
  administrators, `alarm/config`): enabled, its code, whether arming needs
  it, the exit and entry delays. The code is write-only like the MQTT
  password: the hub never returns it, and Home Assistant keeps it nowhere
  (not in the entry, an entity's state or attributes, the diagnostics or
  the log); it goes to the hub with the request that needs it. Disabling
  the panel or removing its code removes the entity (only on the hub's
  answer, not when a read fails). Bypassing zones is not
  offered: the hub's panel does not support it (it answers every zone Not
  Allowed). Hubs before API 1.16: no entity and no option.
- Option **Sync the hub time zone from Home Assistant** (on for entries
  made since it exists, off for older ones; *Configure* → *Time zone*): on
  every connection, when HA's time zone changes and when the option is
  turned on, the integration reads HA's zone (`Europe/Kyiv`), takes the
  POSIX TZ string from the last line of its TZif file (`zoneinfo`'s TZPATH,
  then the `tzdata` package) and sends `hub/time/set {tz, tz_name}` when
  the hub's differ. The hub's clock (SNTP) is not touched; hubs without
  `hub/time` are left alone.
- Definitions catalog (hubs with the `catalog/*` API). A hub image with
  TLS (hub API 1.11: the 8 MB S3, the Dongle Max, the Linux hub;
  `catalog/status` `mode.self_fetch`) downloads the catalog itself: the
  integration leaves it to the hub (`definition_needed` and the daily check
  do nothing, `update_catalog` asks the hub with `catalog/update`), unless
  its own download has been failing for more than 36 h since its last good
  check (`sync.last_check_age_s`, the hub's own clock; or its Unix
  `last_check` against Home Assistant's), or, when it never succeeded, for
  three attempts in a row (the hub may have no route out; then the
  integration fetches as below). For the other hubs (the 4 MB
  S3, the lite edition, the SLZB-06, hubs before API 1.11) the integration
  fetches the signed release files from
  the mirror set on the hub (`catalog/config` `base_url`, default
  `https://faronov.github.io/zigbee-rs-definitions/latest`) with HA's aiohttp
  session and uploads them as `hubctl catalog-push` does: `manifest.cose`,
  then the bank and web tools the hub `wants` (no bank while the hub's
  catalog is on demand), then the `shard-hh.cbor` files of devices that
  resolve to generic only and the `stale` ones (API 1.11: shards a newer
  manifest changed that the hub's fetched definitions came from).
  Switching a hub without TLS to the full catalog in its web UI (event
  `catalog_mode`) uploads the bank at once. Uploads go in 4 KiB chunks
  (the most the hub accepts) and continue after a dropped connection from
  `upload.written`. `zigbee_rs_hub.update_catalog` (optional
  `config_entry_id`, `force` to pass the bank anti-rollback check, `base_url`
  to use another mirror for this run) runs it now; automatically it runs two
  minutes after set-up and then every 24 h when the hub's `auto_update` or
  `auto_fetch` is on (each enables its part), and on the hub's
  `definition_needed` event when `auto_fetch` is on (at most once an hour
  per device). The automatic runs need the integration's option **Fetch
  catalog files for the hub in the background** (Configure › Definitions
  catalog; on by default); off, only `update_catalog` fetches. A
  **Catalog version** diagnostic sensor on the hub device shows
  `catalog_date.serial` of the installed bank (`none` without one), the
  manifest, missing definitions, the last check's error and (API 1.11) the
  mode, who downloads (`hub` or `home_assistant`), the space used, the stale
  shards and the hub's own last check and error; the entry's diagnostics
  have the same and the whole `catalog/status`.
- Hub automations (API 1.3 hubs, `automations` in `hub/info`): the rules
  that run on the hub itself (device-support 14.8) appear on the hub device
  as an **Automation …** switch each (on = enabled; `automations/enable` /
  `disable`; attributes: ID, last run and result, run count, why a schedule
  is suspended) and a **Run …** button (`automations/run`, a test run of
  the actions). They follow the hub's `automations` topic: created, renamed
  and removed at run time, re-listed after every reconnect. The rules are
  edited in the hub's web UI or over the API, not in HA.
- HA's **Delete device** removes the device from the network
  (`devices/remove`); devices removed on the hub disappear from HA. Hub
  0.4.4 (API 1.6) removes a device as Zigbee2MQTT does: it asks the device
  to leave and keeps it until it confirms. A device that confirms (a mains
  device within 15 s, an awake one) is deleted at once. A sleeping device's
  leave request waits until it wakes up: Delete device says "Removal
  pending: … will be removed when it wakes up (until …)", the device stays
  in HA with the repair issue **Removal of … is pending**, and goes from HA
  when the hub removed it (`device_removal`, `device_removed`; one the hub
  removed while HA was disconnected from it goes at the reconnect, also one
  that left by itself, if the hub's network log says so). A device
  that does not leave (an offline mains device, a sleeping one that did not
  wake up in time, a refusal: `remove_failed`) stays: Delete device shows
  the hub's reason and the repair issue **… could not be removed** offers
  **Force remove** (the hub forgets it at once and HA deletes it; the leave
  request still goes out, nothing waits for it) or **Keep the device**
  (the removal is cancelled). The issues also follow removals started in
  the hub's web UI or over MQTT (a pending one only for a sleeping device),
  from the device record's `removal` fields, also after a reconnect.
  `zigbee_rs_hub.remove_device` (administrators; `device_id`, `force`,
  `cancel`) does the same from automations and scripts and returns the
  `status`: `removed`, `removing` (with `deadline`) or `cancelled`. Older
  hubs remove the device at once, as before (`cancel` needs hub 0.4.4).
- **Moving a device to another hub** (both in HA): pair it with the new hub.
  HA moves the device there with its entities, entity IDs, names, areas,
  labels, disabled entities, history and automations, without a restart
  (the log says so once), whatever the old hub still lists. Only a join
  moves it (`device_network`, hub 0.4.2; a Green Power device: a pairing).
  When HA cannot know, it moves nothing and the repair issue **The same
  devices are on … and …** asks which hub has them, one issue for each pair
  of hubs: after a device was paired while HA was not running, after a hub
  was replaced by an import, after integration 0.14.0 or older ran again,
  when a hub removed a device that two other hubs list, or with hub 0.4.1.
  **Delete device** removes a device from the hub it is on; if the old hub
  still lists it, the message says so and HA shows it there: delete it once
  more (`zigbee_rs_hub.remove_device` returns that hub as `listed_by`).
- **Hub events and logbook**: the device life cycle as the bus event
  `zigbee_rs_hub_event` (`device_id`, `device`, `name`, `type`,
  `config_entry_id`, details) with a logbook entry on the device:
  `device_joined` (a new device being interviewed), `device_added` (Green
  Power, imported), `device_left`, `device_rejoined` (back after a leave, or
  a new NWK address), `device_removed`, `interview_started`,
  `interview_complete`, `interview_partial`, `definition_resolved`,
  `definition_removed`, `definition_missing` (the catalog has none, or only
  ones this firmware cannot run, with the reason) and `hub_crashed`. The hub
  sends no join, leave or announce events of its own: they are derived from
  its device records, `interview_progress`, the catalog status and
  `hub/system`; a snapshot after a reconnect fires nothing. A flapping
  device's leaves and rejoins: at most two a minute, a later change is fired
  when the minute ends if it still holds, so the last event always tells the
  device's state.
- **Repairs** (*Settings → System → Repairs*), removed again when resolved:
  the hub crashed: with crash reports (hub API 1.7) one issue per crash the
  hub kept and nobody has seen yet, **zigbee-rs hub … crashed (version,
  time)**, with its report (firmware, reason, backtrace, how to decode it;
  written from the hub's record as the hub's web UI writes it); its fix
  flow saves the report with the log before the crash and the core dump to
  `/config/zigbee_rs_hub/crash/` with a download link for the core dump
  (administrators), offers **Report on GitHub** (a prefilled new issue in
  faronov/zigbee-rs-hub that you open and send yourself: Home Assistant
  uploads nothing) and **Mark as seen** (`hub/crash/ack`: the hub keeps the
  report, the issue goes; seen or cleared in the hub's web UI, it goes too).
  Older hubs: the last restart was a crash (`hub/system` `reset_reason`:
  panic, watchdog, brownout; kept over HA restarts, shown again after the
  next crash, gone after a clean restart); the devices the catalog has no
  definition for (one issue listing them: they work on generic support;
  from hub API 1.13 only those generic support does not cover completely,
  each with what it lacks: a manufacturer cluster or attribute, Tuya
  datapoints, a cluster without entities, refused reporting, an unfinished
  interview); a
  device whose catalog matches need features this hub firmware lacks (one
  each, with the reason, e.g. `requires template.tuya_…`); an interview
  partial for more than 2 hours (fix: wake the device and re-interview it);
  a device unheard for more than 24 hours, or gone from the network (left)
  for 10 minutes; a failed definitions catalog update (fix: run it again);
  a device removal that waits for a sleeping device or failed (hub 0.4.4;
  fix: force the removal, or keep the device); the hub's storage (hub API
  1.10, `hub/system` `store` at every connection and every 5 minutes, and
  the `store` event):
  **almost full** (from 80 %, a warning, until the fill is below 75 %:
  the hub's own state from API 1.11, before then kept by the integration),
  **full** (an error: new devices
  are not saved, gone after the hub restarts) or **not opened** (an error
  with the hub's reason: the hub runs from RAM, devices paired now are lost
  at its restart; Permit join is refused with a clear error until then,
  the `permit_join` action's **Pair without storage** opens it anyway);
  the radio restarted itself at least twice within an hour because its
  Zigbee stack kept failing (hub API 1.19, a zigbee-rs radio with an NCP
  after 0.1.14; gone a day after the last restart).
  The issues name the hub as its device is named in Home Assistant (once
  you rename it), else by the config entry's title; the default title
  made from the hub's address (of any address it had) reads `zigbee-rs
  hub`, and follows a new address set by reconfiguring or discovery.
- **Device pictures** (option, off by default; *Configure* → *Device
  pictures*): a **Picture** `image` entity per Zigbee and
  Green Power device with Zigbee2MQTT's picture of its model, the one the
  hub's web UI shows: `https://www.zigbee2mqtt.io/images/devices/<model>.png`
  for a device with a resolved definition (`definition_model` of the device
  record, hub 0.1.8), the white label's `model` first, then
  `definition_model`; `/`, `:`, `'` and space replaced by `-`, then
  URI-encoded. Home Assistant downloads the pictures (never the hub; at
  most 4 at a time) and keeps them in its cache directory
  (`.cache/zigbee_rs_hub/pictures`, not in backups) for 30 days, a missing
  one for 7, then asks again. A device without a definition, or whose
  model has no picture, has an unavailable Picture; a definition resolved
  later brings it. Without internet access the pictures are unavailable,
  one log line (info) says so and one says when the site answers again;
  downloads are retried after 1 minute, doubling to an hour. Turning the
  option off removes the entities and stops all requests to
  zigbee2mqtt.io.
- Brand images: the integration's icon and logo (light and dark) in
  `custom_components/zigbee_rs_hub/brand/`, which Home Assistant 2026.3 and
  newer show (on older versions the brands site's placeholder stays). Their
  SVG sources and the script that renders them are in
  [`assets/brand/`](assets/brand/).
- Diagnostics (entry and device; the device download includes the hub's
  `devices/diagnostics`). The entry's and the hub device's say how the hub is
  doing: `hub/system` (uptime, memory, reset reason, storage), the crash
  records, the network, its health and the radio's counters. The token, any
  keys, the hub's address and host name, the Wi-Fi name, MAC addresses, the
  coordinator's IEEE address and the extended PAN ID are redacted; the names
  and the addresses of the devices are not.
- English and Russian translations.

## Requirements

- Home Assistant 2025.6 or newer (tested with 2026.10); the integration's
  icon and logo show from 2026.3.
- A zigbee-rs-hub firmware in hub mode with the WebSocket API (`tbr-hub` on
  the Thread BR S3, `zrh-donglem`, the lite edition's `zrh-lite` images, …),
  the Linux hub or `hubctl serve`, reachable from Home Assistant over the
  network (Wi-Fi or Ethernet; console `wifi set <ssid> <password>`; see the
  hub's README for setting up its network).
- The hub's API token: the hub console command `token` (the USB console),
  or, for a hub found on the network, the hub's link button
  (`hub/link/start`, the hub's API 1.12: someone at the hub holds it).
- Hubs that advertise their API by mDNS (`_zigbee-rs-hub._tcp`: the ESP hubs
  since zigbee-rs-hub PR faronov/zigbee-rs-hub#352, not the ZB-GW03) are
  discovered (zeroconf); others are added by address, as before. The hub of
  the zigbee-rs hub add-on is discovered through the Supervisor (see
  [Installation](#installation)).

### Compatibility

The integration speaks hub API 1.x. Within it, it asks the hub what it
offers (the keys of `hub/info`, a request answered `unsupported`) and leaves
out what an older hub lacks, so a newer integration also connects to an
older hub; only behaviour without a field of its own goes by the minor
version (`api.py`: the network topic 1.1, `maintenance` 1.2, the replaced
network's backup summary 1.4, device removal waiting for the device 1.6,
the store state 1.11, the alarm panel 1.16, which a build without it
answers `unsupported`). A hub that answers another major API (a future
2.0) is not taken for a newer 1.x: the integration does not connect, the
config flow says so and a repair issue asks for an integration update,
until the hub speaks 1.x again. CI runs end to end against the released
hubs on the ZRHP and EZSP backends and against the hub's current
candidate (its main branch) on ZNP. Until the split into this repository
it was released with the hub firmware ([zigbee-rs-hub releases](https://github.com/faronov/zigbee-rs-hub/releases)):

| Integration | Released with hub firmware | Hub firmware for all its features |
|---|---|---|
| 0.16.3 | — (this repository) | 0.7.11 for the actions of a SONOFF SNZB-01M. Older hubs work as with 0.16.2 |
| 0.16.2 | — (this repository) | 0.7.9 (API 1.20): the version of a Linux hub with a name of its own. Fuller diagnostics with any hub. Older hubs work as with 0.16.1 |
| 0.16.1 | — (this repository) | 0.7.8 (as 0.16.0), no new hub needed: the hub's line on the integration's page names the hub's version and the radio's stack |
| 0.16.0 | — (this repository) | 0.7.8 (API 1.19): a restore or an import asks before link keys are lost (`confirm_fewer_keys`), a repair issue for a radio that keeps restarting itself (with a zigbee-rs radio on NCP 0.1.15 or newer). Older hubs work as with 0.15.0; CI runs against `hub-v0.7.7` too |
| 0.15.0 | — (this repository) | 0.7.4 (API 1.16), no new hub needed: a device that moves between two hubs keeps its entities (from hub 0.4.2 on), groups with the same number on two hubs; the hub's next release: a device that leaves by itself goes from Home Assistant at once, also when it was not connected; Home Assistant 2025.6 or newer; CI runs against `hub-v0.7.4` too |
| 0.14.0 | — (this repository) | 0.7.3 (API 1.16): the hub's alarm panel as an `alarm_control_panel` with its settings in the options (not the ZB-GW03 image); arming during an alarm is refused by the integration, and by the hub from its next release on; CI's API fixtures: `hub-v0.7.3` |
| 0.13.0 | — (this repository) | 0.7.2 (API 1.15): zeroconf discovery of the ESP hubs (`_zigbee-rs-hub._tcp`) with the link button, the Linux hub's own update, the H2 radio's whole image set, the hub's error hints, support coverage (API 1.13), the updater's own install (API 1.14); CI runs against `hub-v0.7.2` |
| 0.12.1 | — (this repository) | 0.7.1 (API 1.12): its signed manifest is the small one the hubs' updaters read (the integration reads the same fields); the hub firmware update is offered again for 0.7.0 and later (0.12.0's check failed on GitHub's release list) |
| 0.12.0 | — (this repository) | 0.7.0 (API 1.12), the first signed hub release, and NCP 0.1.9 for the radio entity: releases up to hub 0.6.0 and NCP 0.1.8 are unsigned and not offered |
| 0.11.0 | — (this repository) | 0.6.0 (API 1.11: network health, catalog modes and the hub's own catalog download, the store's `error` state); CI runs against `hub-v0.6.0` too |
| 0.10.0 | — (this repository) | 0.5.0 (API 1.10: crash reports, install codes, storage repairs, the Thread BR S3's updates through its updater); CI runs against `hub-v0.4.4` and `hub-v0.5.0` too |
| 0.9.0 | — (this repository) | 0.4.4 (device removal waits for the device, API 1.6; older hubs remove at once) |
| 0.8.0 | — (this repository) | 0.4.2 (as 0.7.0); device pictures: 0.1.8 |
| 0.7.0 | — (this repository) | 0.4.2 (radio firmware update; the replaced network's backup from API 1.4 too); CI runs against `hub-v0.4.1` and `hub-v0.4.2` |
| 0.6.1 | — (this repository; same code as 0.6.0) | 0.4.0 or newer; CI runs against `hub-v0.4.1` |
| 0.6.0 | 0.4.0, 0.4.1 | 0.4.0 |
| 0.5.0 | 0.3.0 | 0.3.0 |
| 0.4.0 | 0.2.0 | 0.2.0 |
| 0.3.0 | 0.1.3 – 0.1.8 | 0.1.3 |
| 0.2.1 | 0.1.1, 0.1.2 | 0.1.1 |
| 0.1.0 | 0.1.0 | 0.1.0 |

What needs which hub firmware:

| Feature | Hub firmware |
|---|---|
| Devices, entities, commands, Permit join button, services, diagnostics | 0.1.0 |
| Network facts: Permit join state, Permit join ends, Network state, Channel (API 1.1) | 0.1.1 |
| Definitions catalog client (`update_catalog`, Catalog version sensor) | 0.1.3 |
| Hub automations (API 1.3), Zigbee groups and their scenes | 0.2.0 |
| Firmware `update` entities (8 MB images only), hub time zone from HA | 0.3.0 |
| `import_from_zha`, `copy_names_areas` | 0.4.0 |
| Device triggers, hub events and logbook, repairs (partial interview, offline, definitions) | 0.1.0 (definitions: 0.1.3; crash: `hub/system` `reset_reason`, 0.1.3; left: 0.3.0) |
| Network map (`scan_topology`, Parent sensors), Zigbee TX power, Channel change | 0.1.3 (API 1.2) |
| Bindings and group services, MQTT bridge settings (8 MB images and `hubctl`) | 0.2.0 |
| `import_from_z2m` | 0.4.0 |
| Interview resumes sensor | 0.4.1 |
| NCP log level | 0.4.2 (`network/ncp_log`, zigbee-rs NCPs) |
| Backups in HA (`backup_now`, `restore_backup`, `list_backups`, `delete_backups`, Last backup sensor) | 0.1.3 (the replaced network's backup: 0.4.1 answers it, 0.4.2 summarises it) |
| Hub firmware `update` entity (SONOFF Dongle Max) | 0.3.0 |
| Hub firmware `update` entity (Thread BR S3, safeboot layout), Radio firmware for its H2 | 0.5.0 |
| Hub firmware `update` entity (lite edition, HMG-01 Plus, safeboot table) | 0.6.0 (the lite images' updater; the integration needs no change) |
| Hub firmware `update` entity (SONOFF Zigbee Bridge Pro, AVATTO GW90-TI, eWeLink ZB-GW03, SONOFF ZBBridge-PR2) | 0.6.0 (Zigbee Bridge Pro), 0.7.0 (the others' first releases); a hub 0.6.0 before its NCP session is up: by its answer to `firmware/status` |
| Radio firmware `update` entity, `ncp_update` (SONOFF Dongle Max) | 0.4.2 |
| Device pictures (option; `definition_model` in the device record) | 0.1.8 |
| Removal that waits for the device (pending and failed removal repair issues with Force remove, `remove_device` `cancel`) | 0.4.4 (API 1.6); before, Delete device and `remove_device` (`force`) remove at once |
| Crash reports (a repair issue per crash with its report, saving the report and core dump, Report on GitHub, `save_crash_report`) | 0.5.0 (API 1.7, `hub/crash`); before, the reset-reason crash issue |
| `add_install_code` (EmberZNet and Z-Stack radios; not the zigbee-rs NCP yet) | 0.5.0 (API 1.10, maintenance feature `install_codes`) |
| Storage repairs (almost full, full, not opened), Permit join refused without storage (**Pair without storage**) | 0.5.0 (API 1.10, `hub/system` `store.state`) |
| Network health score sensor, Weak link binary sensors | 0.6.0 (API 1.11, maintenance feature `health`) |
| Catalog left to hubs that download it themselves, background fetch of stale shards, catalog mode | 0.6.0 (API 1.11, `catalog/status` `mode`, `sync`); before, the integration fetches for every hub |
| Repair issue for a store whose compactions are stuck (`store_error`) | 0.6.0 (API 1.11, `store.state` `error`) |
| Device firmware `update` entities on 4 MB Thread BR hubs (streamed) | 0.6.0 (the 4 MB images' OTA server without an image store) |

Use the newest hub release with the newest integration; the end-to-end
tests run against the hub releases in the `e2e` job's matrix of
[`.github/workflows/ci.yml`](.github/workflows/ci.yml).

## Installation

### HACS (recommended)

The repository is a HACS custom repository (it is not in the HACS default
list):

1. In Home Assistant open **HACS**, the **⋮** menu (top right) →
   **Custom repositories**.
2. Repository `https://github.com/faronov/ha-zigbee-rs-hub`, type
   **Integration** → **Add**. (Or use the *Open in HACS* button at the top
   of this page.)
3. Search HACS for **zigbee-rs hub**, open it and **Download** (the newest
   release is preselected).
4. Restart Home Assistant (*Settings → System → Restart*); custom
   integrations are only loaded at start-up.
5. *Settings → Devices & services → Add integration → zigbee-rs hub*:
   host = the hub's IP address, port = `80` (`8099` for `hubctl serve`),
   API token = the output of the hub console `token`.
   The hub of the [zigbee-rs hub add-on](https://github.com/faronov/ha-addons)
   (zigbee-rs-hub for Linux) announces itself instead: *Settings → Devices &
   services* lists it as discovered, and adding it needs a confirmation
   only (its address and token come from the add-on).
   An ESP hub that advertises its API on the network (`_zigbee-rs-hub._tcp`)
   is listed as discovered too: choose **Link with the hub's button** and
   hold the hub's button (3–10 s, within a minute) for Home Assistant to get
   the token, or **Enter the API token**. A discovered hub that is set up
   already follows its new address when it moves (DHCP).

HACS shows new releases of this repository as updates (*Settings →
Updates*); install, then restart Home Assistant.

### Manual

1. Download `custom_components/zigbee_rs_hub` of a
   [release](https://github.com/faronov/ha-zigbee-rs-hub/releases) (the
   source archive) and copy it into Home Assistant's configuration
   directory, so that the result is
   `/config/custom_components/zigbee_rs_hub/manifest.json`. For example, with
   the SSH add-on:

   ```sh
   scp -r custom_components/zigbee_rs_hub root@<ha-host>:/config/custom_components/
   ```

2. Restart Home Assistant, then add the integration as in step 5 above.

Updating is the same copy followed by a restart. To remove the integration,
delete the entry, then the directory, then restart.

### Moving from a manual install to HACS

Earlier versions were installed by copying `custom_components/zigbee_rs_hub`
out of the hub repository (`integrations/home-assistant`). The domain is
still `zigbee_rs_hub`, so the existing config entry, its devices, entities,
areas and names, and the OTA downloads in `.storage/zigbee_rs_hub_ota/` are
kept:

1. Keep the config entry (do not delete the integration).
2. Add this repository to HACS and **Download** as above. The directory need
   not be removed first: HACS moves the existing
   `/config/custom_components/zigbee_rs_hub` aside, writes the release's files
   and puts the old directory back only if the download fails.
3. Restart Home Assistant.

From then on HACS tracks the installed version.

## How the hub API maps onto Home Assistant

| Hub (WebSocket API) | Home Assistant |
|---|---|
| `auth_required` → `auth {token}` → `auth_ok` | config entry data (`host`, `port`, `token`); `auth_invalid` → reauth flow |
| `hub/info` `coordinator_ieee` | config entry unique ID (hubs without `hub/info`: `host:port`, moved to the IEEE once the hub reports it); hub device serial number |
| `hub/info` `version` (API 1.20), `name`, `ncp_product`, `ncp_fw`; network/info `ncp` | hub device firmware version (`version`, else from the name: `zigbee-rs-hub 0.2.4` → `0.2.4`) and model (`Hub 0.7.8 · EmberZNet 9.1.0.0`: the hub's version and the radio's stack) |
| `subscribe ["devices", "entities", "events"]` (+ `"network"` on API 1.1) snapshot | devices, entities, states and network facts (again after every reconnect) |
| `network` topic (API 1.1): `permit_join {remaining_s}`, `network_state {state}` | Permit join / Permit join ends, Network state |
| `network/permit_join` from HA (API 1.1) | Permit join on at once for the requested duration (whole network only), then reconciled with `network/info` `permit_join_s`; hubs need not send a `permit_join` event for a window the host opened |
| network/info `time` (the hub's clock) | timestamps from a hub whose clock is not synchronised yet (seconds since boot) are converted with the offset to HA's clock |
| device record (4.1) | device registry entry; `available: false` → all its entities unavailable; `name` → device name (a name set in HA stays HA-only) |
| entity record (4.2) | `uid` → `unique_id`; `platform`, `device_class`, `unit`, `state_class`, `category` → entity category, `enabled_default`, `capabilities` → options, limits, colour modes, features, `event_types` |
| entity name | record `name`, else the device name for the main entity (`light`, `switch`, `cover`, …), else the translation key, else HA's device-class name, else the key |
| `entity_state` | entity state and attributes (`available: false` → unavailable) |
| `entity_added` / `entity_updated` / `entity_removed` | entities created at run time / record changes (`orphaned` → unavailable) / registry entry removed |
| `device_added` / `device_updated` / `device_removed` | device registry |
| `entity_event` | `event` entity fires `event_type` with the attributes; bus event `zigbee_rs_hub_action` (device triggers) |
| device records, `interview_progress`, `resolution_changed` | bus event `zigbee_rs_hub_event` and logbook entries (joined, left, rejoined, removed, interview, definition); repair issues (partial interview, offline, left) |
| `hub/system` `reset_reason`, `uptime_s` | `hub_crashed` event, repair issue of the crash (hubs before API 1.7) |
| API 1.7: `hub/system` `crash.records`, `hub/crash`, `hub/crash/coredump`, `hub/crash/ack`, event `crash_updated` | a repair issue per unseen crash record (`crash_report`; fix: save the report and core dump, Report on GitHub, mark as seen), `hub_crashed` event, `save_crash_report` service, the core dump download (`/api/zigbee_rs_hub/<entry>/crash/<record>/coredump`, administrators, a signed link in the fix flow) |
| HA service call | `entities/command {uid, command, params}` with HA's service and parameter names (`turn_on {brightness, transition, color_temp_kelvin, xy_color, hs_color}`, `set_value {value}`, `select_option {option}`, `press`, `set_temperature`, `set_cover_position`, …); hub errors become `HomeAssistantError` |
| `network/permit_join` | Permit join button (254 s, Green Power included) and the `permit_join` service |
| API 1.10: `hub/system` `store` (`state`: `ok`, `almost_full`, `full`, `unavailable` with `error`; `used_bytes`, `capacity_bytes`, `fill_pct`, `refused`), event `store` (topic `network`); `network/permit_join` error `store_unavailable`, `confirm_unsaved` | repair issues `store_almost_full` (warning), `store_full`, `store_unavailable` (errors; gone at `ok`); Permit join's translated error, the `permit_join` service's `confirm_unsaved`; `store` in the entry's diagnostics |
| API 1.11: `hub/system` `store` `state` `error` with `error` and `compaction_error` (its compactions are stuck at a flash error), in the `store` event too | repair issue `store_error` (error; gone when the state leaves `error`) |
| API 1.11: `network/health` (`score`, `grade`, `reasons`, `devices` [{`weak_link`, `reasons`, `lqi`, `rssi`, …}], in pages: `next`), event `health` (topic `network`); maintenance feature `health` | Network health score sensor, a Weak link binary sensor per Zigbee device; `network_health` in the entry's diagnostics |
| API 1.10: `network/install_code/add`, `network/permit_join {install_code_only}`; maintenance features `install_codes`, `install_code_only` | `add_install_code` service (the hub reads and checks the code or QR text; its refusal is a validation error with the hub's reason), then permit join |
| `devices/remove`, `devices/reinterview`, `devices/reconfigure`, `devices/diagnostics` | Delete device, services, device diagnostics |
| API 1.6: `devices/remove` answers `removed`, `removing` (`deadline`) or the error `remove_failed`; `force`, `cancel`; event `device_removal` (`removed`, `remove_failed` with `reason` and `message`, `cancelled`); device record `removal`, `removal_since`, `removal_deadline`, `removal_reason`, `removal_message` | Delete device keeps a device that has not left yet; repair issues `removal_pending` and `removal_failed` (fix: `force` or `cancel`); `remove_device` service |
| group devices `grp:<id>` and their entities (14.9) | ordinary devices and entities; platform `scene` → HA `scene` (`activate`) |
| `catalog/status`, `catalog/upload_chunk`, `catalog/commit`, events `definition_needed`, `catalog_*` | `update_catalog` service, automatic checks, **Catalog version** sensor; `missing` (no shards left, `refused`) and failed runs → repair issues |
| API 1.11: `catalog/status` `mode` (`self_fetch`), `sync` (`last_check_age_s`, `failures`), `space`, `stale`; `catalog/update`; events `catalog_sync`, `catalog_mode` | nothing fetched for a hub that downloads itself (unless its download fails for 36 h, or three times without a good check); `update_catalog` → `catalog/update`; stale shards fetched; the bank uploaded after a switch to full; the option **Fetch catalog files for the hub in the background**; mode, downloads, space in the sensor and the diagnostics |
| `network/import/preview`, `network/import` | `import_from_zha` service (ZHA's `zigbee.db` read with `sqlite3` in HA), then ZHA's areas on the new devices; `copy_names_areas` service |
| `automations/list`, topic `automations` (`automation_added`/`_updated`/`_removed`/`_run`) (API 1.3) | per rule: `switch` `<entry>_automation_<id>` (enabled), `button` `<entry>_automation_<id>_run`; `automations/enable`, `disable`, `run` |
| device record `nwk`, `interview`, `available`, `power`; `devices/diagnostics` `interview_resumes` | Network address, Interview, Interview resumes sensors; Devices, Offline devices, Routers, End devices on the hub device |
| `network/topology` (a job: `{job}`, then the `job_result` frame; `job_done` of other clients' scans → `network/topology {refresh: false}`) | `scan_topology` service response, entry diagnostics, Parent sensors, node types for the router counts |
| `bindings/create`, `bindings/delete`, `bindings/read`, `bindings/list`, `groups/create`, `groups/delete`, `groups/add_member`, `groups/remove_member`, `groups/list`, `devices/get` (endpoints) | `bind`, `unbind`, `read_bindings`, `group_*` services |
| `mqtt/config/get`, `mqtt/config/set`, `mqtt/status`, `network/set_tx_power`, `network/ncp_log`, `network/change_channel`, event `network_updated` → `network/info` | the options flow's MQTT bridge step, hub settings entities (administrators), `change_channel` service |
| `network/import/preview`, `network/import` with Zigbee2MQTT's files | `import_from_z2m` service (the files read in HA as `hubctl import z2m` reads them), then the areas of Zigbee2MQTT's MQTT devices |
| `network/backup {keys: true}`; events `device_added`, `device_removed`, `network_updated` | backup files, **Last backup** sensor, `backup_now` service, scheduled and on-change backups |
| `network/restore {backup, more}`, then `{devices, more}` batches; the answer's or error frame's `backup` (hub 0.4.1) or `previous_backup` → `network/backup/replaced {ext_pan_id}` / `network/backup/last` (API 1.4) | `restore_backup` service; the replaced network's backup kept |
| `hub/system`, `firmware/status`, `firmware/begin`/`chunk`/`end`/`abort`, `hub/reboot`; on the safeboot layout `firmware/safeboot`, then the updater's `GET /status` and `POST /upload` (HTTP, the hub's address) | **Hub firmware** `update` entity |
| `ncp/update/status`, `ncp/update/begin`/`chunk`/`end`/`abort`/`start` | **Radio firmware** `update` entity, `ncp_update` service |
| device record `model`, `definition_model` (the hub's web UI rule for Zigbee2MQTT's picture URLs, built in HA too: the API has no picture field) | **Picture** `image` entity per device (option `device_pictures`) |

## Development and tests

The tests use
[pytest-homeassistant-custom-component](https://github.com/MatthewFlamm/pytest-homeassistant-custom-component)
(it pins a Home Assistant release and needs the same Python, currently 3.14)
and a fake hub (`tests/fake_hub.py`, an aiohttp WebSocket server speaking
the hub API) for the config flow, entity creation, pushed state,
availability, commands on every platform, runtime entities and devices,
reconnect with resync, the keepalive, services, device removal (also as
API 1.6 hubs do it: pending, failed, forced, cancelled; `tests/test_removal.py`),
diagnostics, the catalog client (with a local HTTP mirror; the fake hub
refuses chunks over 4 KiB), device triggers, the hub events and the repair
issues with their fix flows, and the device pictures (with a local image
folder: the URL rule, the fallback to the definition's picture, the disk
cache, the option, an unreachable site). `tests/test_e2e_hubctl.py` runs against the
real API server, `hubctl --sim serve` (simulated NCP; with
`--sim-devices` simulated plugs for the automations test; with
`--sim-z2m-devices`, ZRHP only, a remote whose presses fire device triggers,
a re-interview and a removal for the hub events, the remote's removal while
it sleeps (API 1.6 hubs: pending until its next press), and the devices a
test catalog has no definition for as repair issues), when `HUBCTL`
names a hubctl binary built from a [zigbee-rs-hub](https://github.com/faronov/zigbee-rs-hub) checkout;
its catalog test also needs `zdefc` (next to hubctl, or `ZDEFC`) to build and
sign a test release from the hub's `definitions/examples` (`HUB_REPO`, by
default the checkout hubctl was built in). `tests/test_e2e_ota.py` runs
`hubctl --sim --sim-ota serve` (a simulated device with an OTA client).
`tests/test_e2e_network.py` runs the network map, bindings, groups, hub
settings and the Zigbee2MQTT import against `hubctl --sim serve` (with
`--sim-devices`), and compares the integration's import document with
`hubctl import z2m --out`.
`tests/test_e2e_backup.py` takes a backup of the simulated network and
restores it, then forms another network and restores the backup over it,
checking the replaced network's backup that is kept (on hub 0.4.2 fetched
after `previous_backup`). The simulated hub has neither the self-update API nor the
NCP updater: the firmware entities and `ncp_update` are tested against the
fake hub (`tests/fake_maintenance.py`, with a fake GitHub API serving
releases and their assets).

```sh
python3.14 -m venv .venv            # or: uv venv --python 3.14 .venv
.venv/bin/pip install -r requirements-test.txt
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/python -m pytest
# end to end against the simulated hub (zigbee-rs-hub/ is git-ignored):
git clone --branch hub-v0.6.0 https://github.com/faronov/zigbee-rs-hub.git
(cd zigbee-rs-hub && cargo build -p hubctl -p zdefc)
HUBCTL=$PWD/zigbee-rs-hub/target/debug/hubctl .venv/bin/python -m pytest
# the same on the EZSP backend's simulated NCP:
HUBCTL=$PWD/zigbee-rs-hub/target/debug/hubctl HUBCTL_BACKEND=ezsp \
    .venv/bin/python -m pytest tests/test_e2e_hubctl.py tests/test_e2e_network.py tests/test_e2e_backup.py
```

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs ruff and
pytest (pytest also on the minimum Home Assistant, 2025.6:
`requirements-test-minimum.txt`, Python 3.13), the end-to-end tests on both backends against each hub release of
the `e2e` job's matrix (`hub-v0.4.1`, `hub-v0.4.2`, `hub-v0.4.4`,
`hub-v0.5.0`, `hub-v0.6.0`, `hub-v0.7.4`, `hub-v0.7.7` and `hub-v0.7.8`; the workflow input
`hub_ref` or the repository variable `HUB_REF` runs one ref instead), the
end-to-end tests on the ZNP backend against the hub's current candidate
(`e2e-candidate`: zigbee-rs-hub `main`, or the workflow input
`candidate_ref` or the repository variable `HUB_CANDIDATE_REF`),
hassfest and the HACS validation, and the documentation check
(`tools/docs_i18n_check.py`).

### API compatibility

The hub publishes a machine-readable schema of its WebSocket API and a
client session its tests record (zigbee-rs-hub
[docs/api.md](https://github.com/faronov/zigbee-rs-hub/blob/main/docs/api.md)).
`tests/fixtures/hub_api/` keeps copies of both, pinned to a hub commit
(`SOURCE.json`): `release`, the hub release the integration supports, and
`main`, the hub's main branch. `tests/test_api_compat.py` replays each
session through the integration (`tests/hub_replay.py`: set up, the
recorded device and its light, a command and its state event). Every
frame the integration sends must follow that hub's schema, connecting may
ask only for what the session recorded (except `alarm/get`, which the
hub's session does not record: the replay answers it `unsupported`, as a
build without the panel does, and no panel may appear), and the session
must validate against the schema with the reference JSON Schema
validator. The fake hub checks every request of every test against
`main`'s schema, and every result the schema describes; a test whose
integration sends a request off the schema fails at its teardown. These
tests need no Rust toolchain and take seconds. Update the copies after a
hub change or release:

```sh
python3 tools/update_hub_fixtures.py --name main --ref main
python3 tools/update_hub_fixtures.py --name release --ref hub-vX.Y.Z
# a release made before the schema existed: its files from a later ref
python3 tools/update_hub_fixtures.py --name release --ref hub-v0.7.1 --from-ref main
```

### Translations

The documentation is in English (`X.md`) and Russian (`X.ru.md`), the
integration's UI texts in `strings.json`, `translations/en.json` and
`translations/ru.json`; [docs/TRANSLATING.md](docs/TRANSLATING.md) has the
rules and the checks.

### Releasing

1. Set `version` in `custom_components/zigbee_rs_hub/manifest.json` and add
   its section `## X.Y.Z (date)` to [CHANGELOG.md](CHANGELOG.md); update the
   compatibility table when the minimum hub firmware changes.
2. Merge to `main` with CI green, then push the tag `vX.Y.Z`.
3. The release workflow checks the tag against the manifest and publishes
   the GitHub release with the CHANGELOG section as its notes; HACS offers it
   as an update.



## Limitations

- No zeroconf discovery of hubs that do not advertise `_zigbee-rs-hub._tcp`
  (older firmware, the ZB-GW03, the Linux hub without an Avahi service
  file; the add-on's hub is discovered through the Supervisor).
- No network map card: `scan_topology` returns the map as data.
- Device records carry no logical type: until a network map lists a
  device, mains-powered devices count as routers.
- Renaming a device in HA does not rename it on the hub (`devices/update`).
- User definitions and Green Power bindings are not exposed in HA, nor are
  the catalog settings (`catalog/config`); use the hub's own tools for them.
- Backups restore the network only: the hub has no export or import of its
  other data (names, automations, settings), so the backup's `hub_data`
  snapshot is for reference.
- No firmware update from HA for the ESP32-S3 hub with the tables of
  0.4.x (no updater: install 0.5.0 with the web flasher once).
- Not in the integration yet; use the hub's web UI or API for them (hub
  0.7.0, in preparation; the integration has not been released against it
  and CI runs the hub's main branch on the ZNP backend only):
  - a network the hub holds down on an EZSP stick because its records do not
    own it (a stick moved from another coordinator: `network/info` `held`,
    `network/adopt`, `network/reset`). Home Assistant shows such a hub as
    **Network state** *No network* and has no action to adopt or reset it
    (the hub's `network/restore`, so `restore_backup`, replaces it with a
    backup's network; not tested from Home Assistant yet);
  - the online install of the EmberZNet firmware the hub pins for an EZSP
    radio (the web UI's *Zigbee radio firmware*): the **Radio firmware**
    entity offers zigbee-rs NCP releases only, and `ncp_update` flashes a
    file you name;
  - the link button (`hub/link/start`): the token is entered by hand.
- Radios the hub runs (EmberZNet over EZSP, Z-Stack, the zigbee-rs ZRHP
  NCP) appear the same way in Home Assistant, whatever their EZSP version
  (hub 0.7.0 adds EZSP 8–12): which radios and versions work is the hub's
  matter ([its EZSP backend](https://github.com/faronov/zigbee-rs-hub/blob/main/docs/ezsp-backend.md)).

## License

Licensed under either of [Apache License 2.0](LICENSE-APACHE) or
[MIT](LICENSE-MIT) at your option, like zigbee-rs-hub.
