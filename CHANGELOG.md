# Changelog

Changes of the Home Assistant integration `zigbee_rs_hub`. Every version is
a GitHub release (tag `vX.Y.Z`) that HACS offers as an update; the release
notes are the version's section below. The hub version each release needs is in
[docs/reference.md](docs/reference.md#compatibility).

How to write a section: at most about 100 words, one line per change, in the
words of a user. A link to the issue or pull request holds the details. No test
results, no internals; "Before you update" only if the user has to do something.

## 0.16.5 (2026-12-31)

- Pictures in the description of the integration
  ([#61](https://github.com/faronov/ha-zigbee-rs-hub/pull/61)).
- Clearer texts for the hub's port and for a hub that cannot compact its storage
  ([#60](https://github.com/faronov/ha-zigbee-rs-hub/pull/60)).

Nothing else changes; there is no need to hurry with this update.

## 0.16.4 (2026-12-30)

- A short description of the integration in HACS. Everything else is in the
  [reference](https://github.com/faronov/ha-zigbee-rs-hub/blob/main/docs/reference.md).

Nothing changes in Home Assistant itself; there is no need to hurry with this update.

## 0.16.3 (2026-12-30)

Works with the same hubs as 0.16.2. Restart Home Assistant after the update, as
always. Your devices and entities stay as they are.

- **Readable names for the 16 actions of a four-button remote** such as the SONOFF
  SNZB-01M, in English and Russian: single, double, long and triple press of each
  button, as triggers in the automation editor. The button gives these actions with
  hub 0.7.11 and its new definition from the catalog.

## 0.16.2 (2026-12-28)

Works with the same hubs as 0.16.1. Restart Home Assistant after the update, as
always. Your devices and entities stay as they are.

- **The diagnostics of the hub say how it is doing.** *Download diagnostics* on
  the hub's device had only its name and features. Now it has, as the entry's
  has too, the uptime, memory, reset reason and storage (`hub/system`, asked at
  that moment, else the last known answer), the crash records, the network, its
  health and the radio's own counters. Older hubs give what they have.
- **The diagnostics hide more:** the hub's address and host name, the Wi-Fi name,
  MAC addresses, the coordinator's IEEE address and the extended PAN ID, also
  where a text repeats them. Before, the hub's address and the coordinator's
  IEEE address were readable. Look through the file all the same before you
  publish it: the names of your devices are in it.
- **A Linux hub with a name of its own (`--name`) shows its version too**, under
  the hub on the integration's page and as the installed version of the hub's
  update. It needs hub 0.7.9 (API 1.20); with older hubs nothing changes.

## 0.16.1 (2026-12-27)

Works with the same hubs as 0.16.0; the hub needs no update. Restart Home
Assistant after the update, as always. Your devices and entities stay as they
are.

- **The integration's page shows the hub's version and the radio's Zigbee stack
  with its version** under the hub, e.g. `Hub 0.7.8 · Z-Stack ZNP 20240710`,
  `Hub 0.7.8 · EmberZNet 9.1.0.0` or `Hub 0.7.8 · zigbee-rs NCP 0.1.15`, instead
  of only the radio's kind. The line follows an update of the hub or of the
  radio. A Linux hub with a name of its own (`--name`) does not tell its version
  there: only the radio is shown.

## 0.16.0 (2026-12-27)

For hub 0.7.8 (API 1.19; [zigbee-rs-hub 0.7.8](https://github.com/faronov/zigbee-rs-hub/releases/tag/hub-v0.7.8)).
Older hubs keep working as before, and your devices and entities stay as they
are. It needs Home Assistant 2025.6 or newer, as 0.15.0 did.

**With hub 0.7.8**

- **Restore and import ask before link keys are lost.** Not every radio can keep
  the link key of every device. The hub then stops before it changes anything.
  Home Assistant says how many devices are affected, or that the hub cannot find
  it out, and whether to update the radio first. To go on, set the new option
  **Go on without every link key** (`confirm_fewer_keys`) of `restore_backup`,
  `import_from_zha` or `import_from_z2m`. After an import the notification names
  the devices without a key.
- **A repair issue for a radio that keeps restarting itself**: shown when the
  Zigbee stack of a zigbee-rs radio kept failing and the radio restarted itself
  at least twice within an hour. The network and the devices are kept. The issue
  goes a day after the last restart. The radio needs NCP 0.1.15 or newer.

**With any hub**

- **Russian names for settings of smart plugs**: child lock, indicator mode,
  power outage memory, and why the plug switched itself off. English names and
  entity IDs stay as they are.

## 0.15.0 (2026-12-24)

For Home Assistants with two hubs. It needs Home Assistant 2025.6 or newer,
and no new hub: hub 0.7.4 (API 1.16; [zigbee-rs-hub 0.7.4](https://github.com/faronov/zigbee-rs-hub/releases/tag/hub-v0.7.4))
is enough for all but the last point. With one hub, your devices and entities
stay as they are.

**With hub 0.7.4 already**

- **A device that moves to another hub keeps its entities**: entity IDs,
  names, areas, labels, disabled state, history and automations, without a
  restart. Pair it with the new hub, that is all. Until now it showed up
  there without its sensors. (Hub 0.4.2 or newer.)
- **A repair issue asks when Home Assistant cannot know** which hub has a
  device, for example because you paired it while Home Assistant was not
  running, or with hub 0.4.1. Its **Fix** lets you pick the hub. Nothing
  moves before that, and nothing is deleted on either hub.
- **A device that 0.14.0 or older gave to both hubs** is put together at the
  first start when one hub says that it left. If you set up both of its
  device entries, or automations, scripts or scenes refer to both, the
  repair issue asks first and says what changes. Dashboards are not checked.
- **Delete device**, actions, device triggers, diagnostics, repairs and the
  firmware and picture entities follow the hub the device is on. Removing it
  from the other hub leaves its entities alone.
- **Groups with the same number on two hubs** both work. Until now only one
  of them had entities, and after a restart those could control the other
  hub's lights. **If you had this**, check which lights your existing group
  entity switches, and the automations that use it: it stays with the hub it
  has in Home Assistant's registry, and the other hub's group gets its own.
- **Repairs work on Home Assistant 2025.6 to 2026.5.** Their **Fix** button
  closed the issue there and did nothing.
- **Home Assistant 2025.6 or newer is required** (was 2025.1). The
  integration never loaded on 2025.1 to 2025.5.

**With the hub's next release**

- **A device that leaves its hub by itself goes from Home Assistant at
  once**, or at the next connection if Home Assistant was not connected
  (faronov/zigbee-rs-hub#443; ZRHP and ZNP radios, EmberZNet ones cannot
  tell). With hub 0.7.4 it stays on the old hub, unavailable, until it joins
  the other hub or you delete it.

## 0.14.0 (2026-12-22)

For hub 0.7.3 (API 1.16; [zigbee-rs-hub 0.7.3](https://github.com/faronov/zigbee-rs-hub/releases/tag/hub-v0.7.3)).
This version shows the hub's alarm panel, which Zigbee keypads arm and
disarm, as an alarm control panel in Home Assistant. You set it up in the
integration's options: turn it on, set its code and its exit and entry
delays. Disarming needs the code, and arming does too if you choose. The
code is sent to the hub and never kept in Home Assistant. Arming during an
alarm or its entry delay is refused: disarm first. The integration refuses
it with hub 0.7.3 already; the hub itself refuses such a request from its
next release on (faronov/zigbee-rs-hub#411). Older hubs and the ZB-GW03
image, which has no panel, work as before, without the entity.

- **The hub's alarm panel** (IAS ACE, hub API 1.16): the panel Zigbee
  keypads arm and disarm is an `alarm_control_panel` entity on the hub
  device while it is enabled: disarmed, armed home / night / away, arming
  (exit delay), pending (entry delay), triggered, with the attributes
  `alarm` (why it is in alarm: burglar, fire, emergency, police / fire /
  emergency panic), `exit_delay`, `entry_delay` and `delay_ends`. It is
  read with `alarm/get` on every connection and follows the hub's
  `alarm_panel` events (no polling). A read that fails (a timeout, the
  connection up) leaves the panel unknown: the entity is unavailable, not
  removed and not shown as it was before the hub was away, and the read is
  repeated (5 s, doubling up to 5 min) while the connection lasts. An
  answer is dropped when an `alarm_panel` event came after its request
  (the event is as new or newer). The hub checks the code as for a
  keypad: disarming needs it, arming too with the panel's
  `arm_requires_code` (`code_arm_required`); the code is text (1 to 16
  characters, `code_format: text`), a wrong one changes nothing. Arming
  in alarm or its entry delay is refused before any request, as a
  keypad's Arm is (hub 0.7.3's `alarm/set` would cancel them without the
  code; faronov/zigbee-rs-hub#411 refuses it on the hub too). Trigger
  goes through the hub's entry delay (`pending`), as HA's manual panel
  does. The panel is set up in the entry's options (*Configure* → *Alarm
  panel*, `alarm/config`): enabled, its code, whether arming needs it, the
  exit and entry delays; the code is write-only, like the MQTT password,
  and Home Assistant never stores, shows or logs it. Disabling the panel
  (or removing its code) removes the entity. Bypassing zones is not
  offered: the hub's panel answers every zone Not Allowed. A hub before
  API 1.16 is not asked; a build without the panel (zrh-gw03) answers
  `unsupported`: no entity, no option, no error. Translations en/ru.
- Tests: the vendored hub API schemas and sessions are those of hub 0.7.3
  (`tests/fixtures/hub_api/release`, the tag's commit) and of the hub's
  main with faronov/zigbee-rs-hub#411 (`main`), both API 1.16; the fake
  hub has the panel. The hub's recorded session has no `alarm/get`: the replay answers
  it `unsupported`, as a build without the panel does. End to end, the
  panel is set up from the options, armed, disarmed, triggered and removed
  on `hubctl --sim serve` (hubs of API 1.16; older ones: no option).

## 0.13.0 (2026-12-19)

For hub 0.7.2 (API 1.15; [zigbee-rs-hub 0.7.2](https://github.com/faronov/zigbee-rs-hub/releases/tag/hub-v0.7.2)).
This version discovers the ESP hubs on the LAN (zeroconf) and adds them
with the hub's link button. It updates the Linux hub's own binary and
uploads an H2 radio's whole image set. Errors show the hub's hint, and the
repair issue lists only the devices generic support does not cover. A hub
after 0.7.1 installs its updater itself, and the repairs say so. Older
hubs work as before; what is new needs the API version named in each
entry.

- **The Linux hub's own update** (faronov/zigbee-rs-hub#369, hub
  `self_update`): a hub whose `firmware/status` says `method: linux` is
  offered the release's binary for its architecture
  (`zigbee-rs-hub-<version>-linux-<arch>`), not a board of the manifest,
  so no repair issue. With its own download (`online`) the hub is asked to
  install the tag (`firmware/update`) and followed until it is back; a
  build without HTTPS (MIPS) gets the binary uploaded with its signed
  statement. The vendored hub API schema (`tests/fixtures/hub_api/main`)
  has the hub's `firmware/update`, `updates/*` and `insufficient_space`.
- **Hubs on the network are discovered** (zeroconf): a hub that advertises
  its API as `_zigbee-rs-hub._tcp` (the ESP hubs with
  faronov/zigbee-rs-hub#352; not the ZB-GW03) is listed under *Settings →
  Devices & services* as discovered. Adding it asks for the token with the
  hub's link button (`hub/link/start`, hub API 1.12: hold the hub's button
  while Home Assistant waits) or takes it typed in; a hub without the
  button (older firmware) gets the token form. The TXT `id` (the
  coordinator's IEEE address) is the entry's unique ID, so a hub added by
  address is not offered again, and a discovered hub that moved to another
  address updates its entry. Hubs that do not advertise are added by
  address as before.
- **An H2 radio update uploads the release's whole image set**: the app,
  then its bootloader, partition table and otadata, each when the release
  has it (`ncp/update/begin` `part`). The hub writes a bootloader or table only when it differs from
  the radio's, so a normal update is unchanged; a layout change (a 2 MB H2
  that ran the 4 MB build, moving to the 2 MB image) is no longer refused
  by the hub (API 1.15 refuses an app alone then: it would run under the
  old partition table).
- **A hub error says what to do** (hub API 1.15): the error of a request
  carries the hub's `hint` (and `reason`), shown after its message. *Permit
  join* on a hub without a Zigbee network now reads "network/permit_join
  failed: network_not_up: there is no Zigbee network yet (create one: …)"
  instead of "busy: ZRHP status 0x05"; a radio whose firmware does not fit
  its flash says which image to install (`ncp_layout_mismatch`). Older hubs
  answer as before.
- **The repair issue of devices without a definition lists only those
  that lack something** (hub API 1.13, the device record's `support`):
  a device the hub's generic Zigbee support covers completely (a standard
  ZCL sensor such as the zigbee-rs ESP32-C6 sensor) is no longer listed,
  and each listed device says what generic support does not expose
  (a manufacturer cluster or attribute, Tuya datapoints, a cluster
  without entities, refused reporting, an unfinished interview), in
  English and Russian. Hubs before API 1.13 keep the old list.
- Repair issues name the hub by its name: the hub device's name as you
  renamed it, else the config entry's title, and `zigbee-rs hub` instead
  of the default title made from its IP address (also one of an earlier
  address); a default title follows a new address set by reconfiguring or
  by discovery.
- **The hub's updater install (hub API 1.14)**: while a hub after 0.7.1
  rewrites its updater (`firmware/status` `updater.state` `installing`, its
  keys `unknown`) no "updater cannot check release signatures" repair is
  raised; an install cut short (`broken`) raises **its updater is broken**,
  pointing at the hub's Settings › Firmware, and goes once the updater is
  whole again. The keyless repair now names that online install for hubs
  after 0.7.1. The hub's state is read before the release lookup, so
  these repairs follow the hub while GitHub cannot be reached. Older hubs:
  unchanged.
- Tests: the integration is checked against the hub's WebSocket API
  schema and a recorded hub session, for hub 0.7.2 and the hub's main
  (`tests/test_api_compat.py`; README, *API compatibility*). The fake hub
  also checks every request of every test against the schema. No change
  to the integration.

## 0.12.1 (2026-12-15)

For hub 0.7.1 (API 1.12, unchanged) and any signed hub release from 0.7.0
on: the **Hub firmware** entity offers the update again, and it reads
hub 0.7.1's small signed manifest (`release-manifest.json`, which names
`release-manifest-full.json`; the integration needs only the fields it
keeps). No new hub requests.

- **The hub firmware update is offered again (hub 0.7.0).** GitHub's list
  of releases carries every release's assets; with hub 0.7.0 the list of
  zigbee-rs-hub's last 30 releases passed 1 MiB, the integration's limit
  for it, so every update check of the **Hub firmware** entity failed and
  the entity showed the installed version as the newest: no hub saw
  0.7.0 in *Settings › Updates* (the radio's release list, at 1.0 MB, was
  next). The list now has its own 4 MiB limit (the fix; the last 10
  releases, 1.22 MB today, parsed outside the event loop), and when
  pre-releases fill that page the check takes GitHub's latest release.
  A release older than the installed firmware raises no repair issue,
  and a failed check or no signed release clears it. Every board of hub
  0.6.0 and 0.7.0 finds its image (tests with the published manifests
  and with the slimmer signed manifest planned for 0.7.1).
- **Why nothing is offered, visible.** The firmware entities have the
  attribute `update_check` (`ok`, or why the last check offered nothing:
  it failed, an unsigned or older release, no image for the hub), and the
  hub's adds `board`, `image`, `release_board` and `install_method`. A
  failed check is logged as a warning (once per distinct failure). A
  release with no image for the board the hub reports raises a repair
  issue naming the board and the release's boards. The README says where
  an entity without an update is (the hub's device page, not *Settings ›
  Updates*).
- **The board decides for every hub that names one**: `firmware/status`
  `board` picks the release entry also on the Dongle Max's A/B slots
  (before, only on the safeboot layout).
- **Hub 0.6.0 gets its Hub firmware entity before its NCP is up.** It
  lists no `maintenance` in `hub/info` until the NCP session is up, but
  answers `firmware/status`: the entity is created from that answer, and
  a `hub_updated` event's `maintenance` (API 1.4) adds the entities it
  lists. The update check no longer fails on a hub that cannot answer
  `hub/system` (`firmware/status` instead).
- The keyless-updater repair names the eWeLink ZB-GW03's updater file
  (`zrh-safeboot-VERSION-gw03.bin`).
- **A connection lost while connecting is connected again.** When the hub
  closed the connection after the snapshot, while the integration still
  read the automations, the settings, the network map or the network
  health (requests whose failure it tolerates), the integration took
  the closed connection for an established one: the entities came back with
  the snapshot's states and no reconnect followed, until a restart. The
  reconnect now tries again. (The cause of the occasionally failing test
  `test_an_oversized_message_reconnects`.)

## 0.12.0 (2026-12-13)

For hub 0.7.0 (API 1.12) and zigbee-rs NCP 0.1.9, the first releases
signed with the release key; older hubs keep working without what they
lack. With the keys, releases up to hub 0.6.0 and NCP 0.1.8 (unsigned)
are no longer offered as updates.

- **Signed releases** (zigbee-rs-hub docs/release-signing.md): the hub
  and radio firmware entities check the release's
  `release-manifest.json.sig` with the Ed25519 keys shipped in the
  integration (`release_keys.py`: the current key and the next one, kept
  offline for a rotation). An
  unsigned release (hub 0.6.0 and earlier, NCP 0.1.8 and earlier), a
  signature that does not verify or one by an unknown key is not offered;
  a release signed with the next key (a rotation) is. A signed manifest
  must name the release it is attached to (tag and repository: an old
  signed manifest under a newer tag is refused), and a release older than
  the installed firmware is never offered. The image's SHA-256 comes from
  the signed manifest alone. The file's signed statement goes with
  the upload, so the hub checks it too; a local `ncp_update` upload stays
  possible. A repair issue tells when the hub's updater cannot check
  signatures (the keyless `zrh-safeboot` 0.1.x of hub 0.5.0 and 0.6.0) and
  how one USB reflash fixes it.
- **SONOFF ZBBridge-PR2's radio:** the radio firmware entity takes the H2
  image of the board the hub names (`ncp/update/status` `release_board`,
  hub 0.7.0: `sonoff-zbbridge-pr2-h2-ncp`, the PR2's 2 MB H2) and its
  signed statement. Before, it offered the Thread BR board's H2 image,
  whose statement a PR2 hub refuses. Hubs that name no board keep the
  Thread BR board's image.
- **Hub 0.7.0 lists its maintenance features before the radio is up**
  (only those that need no radio). The NCP's settings and network
  entities (channel change, TX power, NCP log level, network map, health)
  now follow once the hub lists the NCP's features; before, a connection
  made while the radio was starting left them out until a reload.

## 0.11.0 (2026-12-05)

For hub 0.6.0 (API 1.11); older hubs keep working without what they lack.

- **Hub API majors negotiated, not compared:** the integration speaks hub
  API 1.x and refuses a hub that answers another major (a future 2.0) with
  a clear error in the config flow and a repair issue, instead of taking it
  for a later 1.x; it keeps trying and connects once the hub speaks 1.x.
  Version checks within 1.x are numeric per minor (1.10 is after 1.9) and
  live in one place (`api.py`); what a hub offers is still asked of the hub.
  CI also runs the end-to-end tests against the hub's current candidate on
  the ZNP backend, and against `hub-v0.6.0`.
- **WebSocket messages up to 32 MiB** (before: no limit). The hub's
  largest message, a subscription snapshot, is about 2 MB for 200
  catalog devices. A larger one closes the connection with a warning and
  the integration connects again; a close by the hub other than a normal
  one (1013: the client fell behind or its requests found no room) is
  logged with its code.
- **Storage that cannot compact** (hub API 1.11): when the hub's store
  state is `error` (its compactions are stuck at a flash error) a
  `store_error` repair issue (error) says why and that devices it refuses
  are not saved; it goes when a compaction succeeds.
- **Device firmware on 4 MB hubs:** the 4 MB Thread BR images from hub
  0.6.0 have the Zigbee OTA server without an image store, so their
  devices get **update** entities: Home Assistant streams the image while
  the device downloads, as for the lite edition. No code change was
  needed.
- **Device pictures:** the **Picture** entity is no longer a diagnostic
  one, so the device page shows it near the top with the device's other
  entities instead of at the bottom under *Diagnostic*. Home Assistant's
  device information card has no place for a picture.
- **Lite edition hubs** (HamGeek HMG-01 Plus, `zrh-lite`, `zrh-lite-znp`;
  hub firmware 0.6.0, on the lite safeboot table): the **Hub
  firmware** entity updates them through their updater as it does the
  Thread BR S3: the release's `hmg01-plus` or `hmg01-plus-znp` image, as
  `firmware/status` names it. Tests with a lite hub (the ZNP image chosen,
  not `zrh-lite`'s); no code change was needed.
- **Catalog modes and hubs that download the catalog themselves** (hub
  API 1.11; older hubs keep working as before). A hub with TLS (the 8 MB
  S3, the Dongle Max, the Linux hub) downloads and updates its definitions
  catalog itself: the integration no longer fetches for it (no
  `definition_needed` downloads, no daily check), and the
  `update_catalog` action asks the hub (`catalog/update`). If the hub's own
  download keeps failing for more than 36 hours after its last good check
  (the hub's own age of it, right also before its clock is set), or three
  times in a row without one (no route out), the integration fetches for it
  as before.
- For hubs without TLS (the 4 MB S3, the lite edition, the SLZB-06) the
  integration keeps fetching in the background what the hub asks for, now
  also the **stale** shards (a newer catalog changed the definitions the
  hub's devices use), and uploads the bank at once when the hub is switched
  to the full catalog. A hub on demand gets no bank.
- **Option** Configure › Definitions catalog › *Fetch catalog files for the
  hub in the background* (on by default): off, only the `update_catalog`
  action fetches.
- The **Catalog version** sensor's attributes and the entry's diagnostics
  show the mode, who downloads, the space used, stale shards and the hub's
  own last check and error.
- **Network health** (hub API 1.11, `network/health`): the hub device's
  **Network health score** (100 down; its grade, reasons and the weak
  links as attributes) and per Zigbee device a **Weak link** binary
  sensor (diagnostic, disabled by default; the reasons, LQI, RSSI, route
  changes a day, rejoins and failed requests as attributes). Read on
  connect, every ten minutes while either is enabled and after a device
  joins or goes; the hub's `health` events update them at once. The
  entry's diagnostics include the network's health.
- With hub API 1.11 the storage repairs follow the hub's own state:
  `hub/system` reports the state its `store` events announced, so the
  integration no longer keeps **almost full** itself between 75 and 80 %
  (a hub that went below 75 % while HA was away is not shown as almost
  full any more).

## 0.10.0 (2026-12-03)

For hub 0.5.0 (API 1.10); older hubs keep working without what they lack.


- **The hub's storage** (hub API 1.10): repair issues when the hub's
  storage is **almost full** (from 80 %, a warning, with how much of it the
  records take), **full** (an error: new devices are not saved, they are
  gone after the hub restarts) or **could not be opened** at boot (an error
  with the hub's reason: the hub runs from RAM, devices paired now are lost
  at its restart). They come from `hub/system` `store` at every connection
  and every 5 minutes, and from the hub's `store` event (newer than a
  `hub/system` answer it crosses), with the event's hysteresis (back to
  `ok` below 75 %), and go when the storage is `ok` again. While
  the storage is not opened the hub refuses to open joining: the Permit
  join button and the `permit_join` action fail with an error that says
  so, and the action's new **Pair without storage** (`confirm_unsaved`)
  opens joining anyway. The entry's diagnostics include the storage
  (`store`).
- **Install codes** (hub API 1.10): the service `zigbee_rs_hub.add_install_code`
  gives the hub a device's install code, or the text of its QR code
  (`Z:<ieee>$I:<code>…`, Aqara, Hue, Bosch, `<ieee>,<code>`), and opens
  the network for joining (optionally to devices with an install code
  only), so that devices that join only with their install code (Bosch,
  Schneider/Wiser, Danfoss, Legrand …) pair. The hub checks the code (its
  CRC) and says what is wrong; hubs on an EmberZNet or Z-Stack radio take
  codes, the zigbee-rs NCP not yet.
- **Thread BR S3 updates** (hub 0.5.0, the safeboot layout): the **Hub
  firmware** entity installs through the hub's updater: the image of the
  board `firmware/status` names, downloaded and checked in Home Assistant,
  then `firmware/safeboot {for: upload}`, the updater's `GET /status` on
  the hub's address and `POST /upload` with the API token and SHA-256
  (progress); the install waits out the hub's 30–90 s away and reports the
  version it came back with (the updater puts the last good release back
  if the new one never confirms itself). The **Radio firmware** entity
  offers the release's `thread-br-h2-ncp` app image for the S3's H2
  (`ncp/update/status` `chip: ESP32-H2`), flashed by the hub through the
  H2's ROM loader as the Dongle Max's MG24 GBL is.
- **Crash reports** (hub API 1.7): every crash the hub kept and nobody has
  seen yet is a repair issue, **zigbee-rs hub … crashed (version, time)**,
  with its report, written from the hub's record as the hub's web UI
  writes it: the firmware that crashed (version, commit, ELF SHA-256),
  when, the reason, the task and a backtrace, and how to decode them (with
  the release's ELF archive for a release build). Its fix flow:
  - **Save the report and the core dump**: the report with the log before
    the crash (read per record) to
    `/config/zigbee_rs_hub/crash/<hub>-crash-<n>.md` and, on the Thread BR
    board's S3, `…-coredump.elf`, with a download link for the core dump
    (administrators, valid for an hour; the dump is read whole first, so
    a hub that fails mid-read gives an error, not a truncated file);
  - **Report on GitHub**: a link to a new issue in faronov/zigbee-rs-hub
    with the report and its log filled in, which you open and send
    yourself (Home Assistant uploads nothing);
  - **Mark as seen**: the hub keeps the report (its web UI shows it), the
    issue goes. A report seen or cleared in the hub's web UI ends its issue
    too.

  The service `save_crash_report` (administrators) saves a report, the
  newest by default. `hub_crashed` events carry the firmware version and
  the record. Hubs before API 1.7 keep the reset-reason crash issue.
- The integration depends on Home Assistant's `http` (the core dump download).
  A report of the Linux hub (a Rust panic: no registers, backtrace or core
  dump) has no decoding steps.
- **The zigbee-rs hub add-on is discovered**: the add-on
  ([faronov/ha-addons](https://github.com/faronov/ha-addons), the hub for
  Linux) announces its hub through the Supervisor (service
  `zigbee_rs_hub`); the integration offers it under Discovered and adds it
  with a confirmation, taking the address, port and token from the add-on.
  A hub already set up takes the add-on's address and token. A hub whose
  radio is coming up (no coordinator IEEE yet) is asked again for up to
  25 s (the add-on announces it once its radio is up); still without one it
  adds no entry: an entry for its address is that hub and takes the
  add-on's port, path and token, otherwise the discovery comes again at
  Home Assistant's next start (no duplicate entry keyed by the address).

## 0.9.0 (2026-11-29)

- **Device removal as in Zigbee2MQTT** (hub 0.4.4, API 1.6): the hub asks
  the device to leave and keeps it until it confirms. HA's **Delete
  device** follows it, where until now hub 0.4.4 made it fail for a device
  that does not answer:
  - a device that confirms (a mains device within 15 s) is deleted at once,
    as before;
  - a sleeping device, whose leave request waits until it wakes up
    (`removing`), stays in HA for now: Delete device says "Removal pending:
    … will be removed when it wakes up (until …)" and the repair issue
    **Removal of … is pending** shows it (fix: remove it now with force, or
    keep it). When the hub removed it (`device_removal`, `device_removed`)
    it goes from HA and the issue goes, also when it confirmed while the
    answer was on its way, and at the reconnect when it was removed while
    HA was disconnected from the hub;
  - a device that does not leave (`remove_failed`: an offline mains device,
    a sleeping one that did not wake up in time, a refusal) stays: Delete
    device shows the hub's reason, and the repair issue **… could not be
    removed** offers **Force remove** (the hub forgets it at once, HA
    deletes it) or **Keep the device** (the removal is cancelled).

  The issues also follow removals started in the hub's web UI or over MQTT
  (a pending one only for a sleeping device), from the device record's
  `removal` fields, also after a reconnect. Hubs before API 1.6 (0.4.3 and
  older) remove the device at once, as before.
- `zigbee_rs_hub.remove_device` (administrators): `devices/remove` from
  automations and scripts, with `force` (forget it at once) or `cancel`
  (end a removal that waits or failed; hub 0.4.4); returns the `status`:
  `removed`, `removing` (with `deadline`) or `cancelled`.
- English and Russian texts for the removal's messages, issues and fix
  flows, and the service.
- CI: the end-to-end tests also run against the hub's main with API 1.6
  (`72de9388`, zigbee-rs-hub #121, until hub 0.4.4 is released): Delete
  device of a mains device on both backends, of the sleeping remote
  (pending until its next press, then removed), `remove_device` with
  `force`.

- The error of a first Dongle Max hub update that would replace SONOFF's
  firmware now names where the option is: Settings › Devices & services ›
  zigbee-rs hub › Configure › Hub firmware.

## 0.8.0 (2026-11-29)

- **Device pictures** (new option, off by default: *Configure* → *Device
  pictures*): a **Picture** `image` entity (diagnostic) per Zigbee and
  Green Power device with Zigbee2MQTT's picture of its model, as the hub's
  web UI shows it: `https://www.zigbee2mqtt.io/images/devices/<model>.png`
  for a device with a resolved definition, the white label's `model`
  first, then `definition_model` (the web UI's rule: `/`, `:`, `'` and
  space become `-`, then URI-encoded). Home Assistant downloads them (the
  hub never does), at most 4 at a time, and keeps them in
  `.cache/zigbee_rs_hub/pictures` (not in backups): 30 days, a missing one
  7. No picture (no definition, or none for the model): the entity is
  unavailable. Without internet access the entities are unavailable with
  one info line in the log (and one when the site answers again), retried
  after 1 minute doubling to an hour. Turning the option off removes the
  entities; nothing is asked of zigbee2mqtt.io while it is off. Needs
  `definition_model` in the device record (hub 0.1.8).
- **Brand images**: the integration's own icon and logo (light and dark)
  in `custom_components/zigbee_rs_hub/brand/`, shown by Home Assistant
  2026.3 and newer instead of "logo not available" (device pages, "Connected
  via", the integrations list). Sources: `assets/brand/` (SVG, rendered by
  `assets/brand/build.py`). The HACS validation's brands check is no longer
  skipped: it finds `brand/icon.png`.

## 0.7.0 (2026-11-29)

- **Device triggers** for buttons and remotes: each event type of a
  device's event entities (from the hub's `event_types`, no per-device code)
  is a device trigger ("Action: Single press"), subtype = the entity's key.
  They fire on the new bus event `zigbee_rs_hub_action`, sent for every
  `entity_event` (also with the event entity disabled). Common event types
  are translated (English, Russian).
- **Hub events and logbook**: `zigbee_rs_hub_event` with `type`
  `device_joined`, `device_added`, `device_left`, `device_rejoined`,
  `device_removed`, `interview_started`, `interview_complete`,
  `interview_partial`, `definition_resolved`, `definition_removed`,
  `definition_missing` and `hub_crashed`, each with a logbook entry on the
  device. Derived from the hub's device records, `interview_progress`, the
  catalog status and `hub/system` (the hub has no join, leave or announce
  events); a flapping device's leaves and rejoins at most two a minute, the
  state at the minute's end fired if it changed since.
- **Repairs**: the hub restarted after a crash (`hub/system`
  `reset_reason`); the devices without a definition in the catalog (one
  issue listing them); a device whose definition this firmware cannot run
  (one each, with the reason); an interview partial for more than 2 hours, with
  a fix flow that re-interviews the device; a device offline for more than
  24 hours or gone from the network; a failed catalog update, with a fix
  flow that runs it again. Issues go when the condition does.
- **Network health.** The hub's **Link quality** and **Last seen** sensors
  are enabled by default for new devices (RSSI stays disabled; entities
  already in Home Assistant keep their setting). New diagnostic sensors per
  Zigbee device, disabled by default: **Network address**, **Interview**
  (`imported` for migrated devices not heard yet), **Parent** (from the
  last network map, with link quality, depth and the coordinator's route)
  and **Interview resumes** (`devices/diagnostics`). On the hub device:
  **Devices**, **Offline devices** (with their names), **Routers** and
  **End devices**.
- `zigbee_rs_hub.scan_topology` runs the hub's network map
  (`network/topology` job) and returns it as the action's response; the
  last map (also one the web UI ran) is in the entry diagnostics and feeds
  the Parent sensors.
- Bindings and groups from Home Assistant: `zigbee_rs_hub.bind`, `unbind`,
  `read_bindings`, `group_create`, `group_remove`, `group_add_member`,
  `group_remove_member`. They wait a few seconds for the device and report
  each request's state; a sleepy device's request is reported `queued`
  (sent when it wakes).
- Hub settings, where the hub has the API, for administrators: the MQTT
  bridge's broker, port, user name, write-only password and base topic in
  the entry's options (*Configure* → *MQTT bridge*; never on the event bus
  or in the entry; the stored password is removed when the broker or user
  name changes without a new one), an **MQTT bridge** switch and status
  sensor; Zigbee TX power, NCP log level (hubs with `network/ncp_log`), and
  a staged **Channel change** select applied by the admin action
  `zigbee_rs_hub.change_channel` with `confirm: true`. The setting entities
  refuse changes by users who are not administrators. Entities of features
  a hub reports only once its NCP session is up are added then.
- Migration from Zigbee2MQTT (admin): `zigbee_rs_hub.import_from_z2m` reads
  Zigbee2MQTT's data directory (`path`, else the add-on's `data_path`, else
  the one default place with data — both `/config/zigbee2mqtt` and
  `/share/zigbee2mqtt` with data is refused) as `hubctl import z2m` does,
  previews or applies the import (refused while the Zigbee2MQTT add-on or
  its MQTT bridge runs, and on a Supervisor installation whose add-on
  states cannot be read), then gives the hub's devices the areas and the
  names set in HA of Zigbee2MQTT's MQTT devices.
- The manifest names `hassio` as an after-dependency (the Zigbee2MQTT
  add-on's state).
- **Backups of the hub's network in Home Assistant.** The network with its
  keys (`network/backup`: the Open ZigBee Coordinator Backup the hub
  writes) and a snapshot of the hub's other data are kept in
  `.storage/zigbee_rs_hub_backups/<entry id>/` (mode 0600), so Home
  Assistant's own backups carry them: daily, two minutes after a device
  joined or was removed or the network changed, before a restore or a
  radio firmware update, and by the new admin action
  `zigbee_rs_hub.backup_now`; the newest 10 are kept (*Configure* →
  *Backups*: the interval, on-change backups and how many to keep),
  scheduled and on-change backups deleted before the others (those before
  a restore or an update, the replaced networks', manual ones), never the
  file a restore reads. A **Last backup** sensor on the hub device shows
  the newest. Keys are never logged, shown in states or in diagnostics.
- **Backups outlive the hub's entry** (a replacement dongle or a re-added
  hub gets another entry ID): removing the entry keeps its backups;
  `restore_backup` takes `<entry id>/<file>` of any hub's backups (a plain
  name only a removed hub's backups have is found there; paths are checked
  against traversal and symbolic links), the Last backup sensor lists the
  removed hubs' backups (`orphaned_backups`), and the admin actions
  `zigbee_rs_hub.list_backups` (every hub's backups, no keys) and
  `zigbee_rs_hub.delete_backups` (a hub's backups or one file, with
  `confirm`) manage them.
- **`zigbee_rs_hub.restore_backup`** (admin) puts a backup's network back
  onto the hub's radio (`network/restore`, with the hub's `force`,
  `confirm`, `confirm_ieee_write_once`, `allow_ieee_change` and
  `skip_backup`), after a backup of the running network; the hub's backup
  of the network it replaced is kept too, also when the restore fails:
  answered with the restore by hub 0.4.1, fetched with
  `network/backup/replaced` (or `network/backup/last`) after hub 0.4.2's
  `previous_backup` summary. Without `force`, a radio that runs or stores a
  network is refused before any backup is taken. A backup of another
  current hub, or of the network another hub runs (same extended PAN ID or
  coordinator IEEE), is refused unless `allow_running_network`: two
  coordinators of one network break it.
- **Hub firmware update** (SONOFF Dongle Max, `zrh-donglem` 0.3.0 or newer):
  an `update` entity on the hub device offers the newest `hub-v*` release
  of zigbee-rs-hub, picks this hub's image from the release manifest,
  checks its SHA-256 (manifest and `SHA256SUMS`), uploads it with progress
  (`firmware/*`) and reboots the hub; release notes from GitHub. A failed
  or cancelled install aborts its upload, and an upload left on the hub by
  a dropped connection (`written` no longer moving) no longer blocks the
  next install. The first
  update of a Dongle Max, which writes over SONOFF's firmware, needs
  *Configure* → *Hub firmware* → *Allow the first hub update to replace
  SONOFF's firmware*. Hubs
  without the self-update API (ESP32-S3 hub, 4 MB layout) get no entity.
- **Radio firmware** (SONOFF Dongle Max's MG24, hub firmware 0.4.2):
  an `update` entity shows the radio's firmware (EmberZNet or the zigbee-rs
  NCP, whose pre-release versions such as `0.1.4-rc.1` are kept, so the
  final release is offered) and offers a newer zigbee-rs NCP release with
  the Dongle-M's application image from its manifest's `gecko_images`
  (`efr32mg24-ncp-sonoff-dongle-m.gbl` since `ncp-v0.1.3`; never the NV
  clear); the admin action `zigbee_rs_hub.ncp_update` flashes any GBL
  by URL or file through the hub's NCP updater (`ncp/update/*`): the hub
  checks the image (`upload_only` stops there), a fresh backup is taken
  first, `foreign` is needed for images that are not a zigbee-rs NCP
  (SONOFF's EmberZNet, an NV clear), and the hub carries the network over.
- *Configure* is always a menu now: *Time zone*, *MQTT bridge* (hubs with
  it), *Backups* and *Hub firmware* (hubs with the self-update API).
- CI runs the end-to-end tests against hub 0.4.1 and 0.4.2.

## 0.6.1 (2026-11-27)

- **Own repository, installed and updated through HACS.** The integration
  moved from the hub repository to
  [faronov/ha-zigbee-rs-hub](https://github.com/faronov/ha-zigbee-rs-hub), a
  HACS custom repository (category Integration); the manifest's
  documentation and issue tracker point here, and it names its category
  (Hubs & protocols › Wireless protocols) and connectivity (Zigbee). No
  functional change from 0.6.0; the config flow writes the hub's address as
  `ws://HOST:PORT/api` (hassfest takes `<host>` for HTML).
- **Upgrading from a manual install:** the domain is still `zigbee_rs_hub`,
  so the config entry, devices and entities are kept. Add the repository to
  HACS and download; HACS replaces the copied directory (README, *Moving
  from a manual install to HACS*). Then restart Home Assistant.

## 0.6.0 (hub 0.4.0, 2026-11-26)

- Migration from ZHA without pairing again (admin services):
  `zigbee_rs_hub.import_from_zha` reads ZHA's `zigbee.db` (zigpy schemas
  v12–v17), its newest network backup or a backup file, and the names and
  areas of ZHA's devices; it previews the import on the hub and, with
  `apply`, imports (refused while ZHA is loaded), then gives the hub's new
  devices ZHA's areas. `zigbee_rs_hub.copy_names_areas` copies names and
  areas from ZHA's or Zigbee2MQTT's devices onto the hub's.
- The hub's firmware version is read from its name also past a board
  suffix (the SONOFF Dongle Max showed its board as the version).
- Hub 0.4.1 shipped this version unchanged.

## 0.5.0 (hub 0.3.0, 2026-11-25)

- Firmware `update` entities for devices with a Zigbee OTA client, on hubs
  with the OTA server (the 8 MB images): images stored on the hub or a newer
  one from the OTA index, uploaded to the hub's store or streamed from Home
  Assistant to hubs without one; the download survives a restart.
- Option *Sync the hub time zone from Home Assistant* (on for new entries).

## 0.4.0 (hub 0.2.0, 2026-11-23)

- Hub automations (API 1.3): a switch (enabled) and a **Run** button per
  rule on the hub device, following the hub's `automations` topic.
- Zigbee groups as devices with a group light or switch, their scenes as
  HA scenes; deleting a group device deletes the group on the hub.
- States the hub kept over its restart carry the `restored` attribute until
  the device reports again.

## 0.3.0 (hub 0.1.3, 2026-11-22)

- Definitions catalog client: the integration fetches the signed release
  files from the hub's mirror and uploads them over the API (service
  `zigbee_rs_hub.update_catalog`, daily and on `definition_needed`), with a
  **Catalog version** sensor.
- Entity names follow the hub's records; a snapshot removes entities the
  hub dropped while Home Assistant was disconnected (hub 0.1.5).

## 0.2.1 (hub 0.1.1, 2026-11-21)

- Permit join shows the window at once after a whole-network permit join,
  then follows the hub's own count, also without the hub's `permit_join`
  event.

## 0.2.0 (2026-11-21)

- API 1.1 hubs: **Permit join**, **Permit join ends**, **Network state** and
  **Channel** on the hub device; timestamps of a hub whose clock is not
  synchronised yet are converted to Home Assistant's clock.

## 0.1.0 (hub 0.1.0, 2026-11-21)

- First version: config flow with reauthentication and reconfiguration, one
  pushed WebSocket connection with reconnect and keepalive, a device per
  Zigbee/GP device, entities on every platform the hub serves, Permit join
  button and services, device removal, diagnostics, English and Russian
  translations.
