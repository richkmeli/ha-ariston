# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.1.4] - 2026-12-28

### Fixed

- **Persistent Ariston 429 rate limits now back off instead of probing forever (upstream #615).** When the cloud keeps answering HTTP 429 with a short or unparsable block duration, the library cooldown (60-600 s, reset by any successful request) and the normal poll interval could combine into a request and a warning every few minutes indefinitely. The integration now remembers one escalating back-off per Ariston account and API URL, shared by all coordinators, config entries, setup and the config flow for the lifetime of the Home Assistant process: consecutive 429s without a successful main poll wait 300, 600, 1200, 2400, then 3600 s (one probe per hour at most, plus up to 30 s upward jitter), a longer server-provided duration is always honoured, and only a successful main poll resets the streak (a bus-errors/energy success or a write no longer does). While a block is remembered, polls, manual refreshes, reloads and device commands are refused locally with an honest error instead of contacting the cloud or logging a warning each time; entities stay `unavailable` rather than showing stale values as current. The config flow reports a dedicated `rate_limited` error (English and Italian) without contacting Ariston during a remembered block, and diagnostics include the back-off streak and remaining block. The state is deliberately not persisted across a Home Assistant restart: one probe is made, and if the block persists the escalation restarts from 300 s.

## [2.1.3] - 2026-12-23

Ports the relevant upstream changes of 2026-12-12 (`fustom/ariston-remotethermo-home-assistant-v3` #488, #597), adapted to the fork instead of cherry-picked. The Simplified Chinese translations (#585) and the Nuos Split model 6 energy-bucket fix (#598) were deliberately not ported: neither affects the maintainer's device or language.

### Changed

- Updated the `ariston` library to 0.19.27 (upstream #597), in `manifest.json` and `requirements.txt`.

### Fixed

- **Water-heater write verification hardening (upstream #488).** The fork already verified temperature, operation mode and power writes on the next poll (max three retries); that mechanism now also: only verifies against a poll that started after the write, waits instead of retrying on missing/`UNKNOWN`/non-finite readbacks, accepts half a device step of temperature rounding, reads the requested temperature on Lux devices (the displayed target is the maximum in BOOST), serializes initial writes, retries and the Nuos Split reduced-temperature write so commands land in send order, and paces the next poll when a retry hits an Ariston 429. `set_item_by_id` accepts zone 0 again for device-level properties such as `DhwTemp`/`DhwMode` (reversing the 2.1.0 restriction, which made those properties unreachable and contradicted `services.yaml`), ordered against pending DHW verifications.

- **Diagnostics redaction widened**: user-chosen device/entry names, custom API URL/user agent are now redacted, and the last exception is reported by type only instead of a `repr` that could embed identifiers.

## [2.1.2] - 2026-12-08

### Changed

- Updated the `ariston` library to 0.19.25. The library now sleeps out a 429 block window and retries once, carries the remaining block delay on `ConnectionException.retry_after`, and records the block deadline in `AristonAPI._blocked_until`. It also fixes the permanent Boost mode (0.19.19). No integration code uses the library's new Nuos Split web-app (R2) or hybrid menu-discovery APIs, and no symbols used by the fork were renamed or removed.

### Fixed

- **Ariston 429 rate limits are now paced instead of retried in a loop (upstream #558, #582).** A 429 during polling raises `UpdateFailed` with `retry_after`, so Home Assistant schedules the next poll after the block instead of logging a traceback on every poll; a short block never polls sooner than the scan interval, while the first refresh passes the delay through so setup does not retry after a few seconds. A 429 during setup raises `ConfigEntryNotReady` with `retry_after` and no traceback, and the block is remembered per account and API URL in `hass.data`, so repeated setup attempts back off (60 s fallback, doubling up to 900 s) without contacting Ariston again. The fork's internal 429 retry loop (60–300 s sleeps, up to 3 retries) is removed — it would have stacked on top of the library's own wait-and-retry. The fork's retries for HTTP 5xx and timeouts, pending-write verification, settings refresh and estimated VELIS power sensor are unchanged.

## [2.1.1] - 2026-11-15

### Fixed

- **Removed the remaining Home Assistant deprecation warnings.** Water heater and climate entities now expose the `native_temperature_unit`, `native_current_temperature` and `native_target_temperature` properties introduced in Home Assistant 2026.11, while retaining the legacy names only on older releases.
- **Device registry lookups are scoped to the config entry.** The legacy device identifier migration now uses `async_get_device_by_identifier`, so identifiers shared across config entries can no longer resolve to the wrong device.

## [2.1.0] - 2026-11-15

### Added

- GALEVO diagnostics: a zoned `CH heat request` binary sensor and an opt-in estimated `DHW flame` binary sensor.
- Integration categories metadata, so the integration is classified under thermostats and water heaters in the Home Assistant Marketplace.

### Changed

- Updated the `ariston` library to 0.19.12. This brings a 30-second async timeout, Lux BOOST handling, NuosSplit optimistic caching, GALEVO menu resilience on HTTP 500/550, and GREEN_PLUS/Nuos holiday support.
- The DHW current and target temperature sensors now use the unit reported by the device instead of always reporting Celsius.
- Entity unique IDs now derive from stable entity-description keys instead of display names. Existing entity registry entries are migrated automatically, so entity IDs, history and customisations are preserved.
- Multi-zone climate entities now include the zone in their name (for example `Boiler Zone 1`) instead of all zones sharing the device name.
- `requirements.txt` now declares the actual minimum Home Assistant version (2026.8.0), matching `hacs.json` and CI.
- Scan interval options enforce a minimum value in the options flow and are clamped again at startup, so old or manually edited entries cannot poll too aggressively.

### Fixed

- **Setup no longer fails on devices without metering.** Sensor, number, select, climate, switch, binary sensor and water heater platforms now skip entities that belong to an optional coordinator that is not present, instead of raising `KeyError: 'energy_coordinator'`.
- **Device registry identifiers are stable.** The gateway is now always used as a device identifier, so devices without a serial number no longer share the `(ariston, "")` identifier and merge into one registry entry. Existing devices are migrated in place.
- **Authentication failures now start reauthentication.** HTTP 401/403 responses and "invalid token"/"login failed" messages raise `ConfigEntryAuthFailed` instead of being retried as generic update failures.
- **Reauthentication updates the correct config entry.** The reauth flow now uses the entry that requested it and requires the same gateway, instead of updating whichever discovered entry matched.
- **Device discovery errors are handled by the config flow.** A connection error while listing devices now shows `cannot_connect` instead of escaping the flow.
- **GALEVO services have a stable lifecycle.** `create_vacation` and `set_item_by_id` are registered once, moved out of the binary sensor platform, removed when the last GALEVO entry unloads, and refresh the target device after a write.
- **Setup error handling is more accurate.** A missing device or a connection/timeout error raises `ConfigEntryNotReady`, while unexpected errors are re-raised unchanged instead of being reported as retryable.
- **Energy cost number entities accept sub-cent tariffs** thanks to a `0.0001` step, matching the precision used by the Ariston portal.
- **The `set_item_by_id` service rejects zone 0**, which is not a valid heating zone.

## [2.0.0] - 2026-11-14

### Changed

- **Breaking:** the minimum supported Home Assistant version is now 2026.8.0. Users on older releases stay on integration 1.0.0.
- The integration is named **Ariston NET Heating & Water Heater** in HACS and in the Home Assistant integration list. The domain, entity IDs, unique IDs and config entries are unchanged.
- Coordinators are stored in `entry.runtime_data` instead of `hass.data`, and the coordinator now receives the config entry. This removes the Home Assistant warning about coordinators created without a config entry and lets Home Assistant shut them down when the entry unloads.
- Device and entity imports use the current Home Assistant locations (`DeviceInfo` from the device registry, `EntityCategory` from `homeassistant.const`).
- Services resolve devices through the device registry API and raise a validation error when the target device or entry is missing.

### Fixed

- The config flow now reports a missing device with the translated `no_device_found` key instead of the internal string `no device found`.

### Internal

- CI runs on Python 3.14, with a dedicated job against the minimum Home Assistant 2026.8.0.

## [1.0.0] - 2026-11-14

### Added

- First stable release under [Semantic Versioning](https://semver.org/).

### Changed

- `main` is the only maintained branch. Releases are cut from `main`.
- Commit messages now follow [Conventional Commits](https://www.conventionalcommits.org/); the policy is documented in `CONTRIBUTING.md`.
- Documentation: the README was rewritten in a text-only format aligned with Home Assistant conventions. Screenshots and badges were removed, and installation, options, entities, services, troubleshooting and removal are now easier to find.
- The HACS release asset remains `ha-ariston.zip`; existing installations update normally from v0.20.13.

Existing entity IDs, unique IDs and configuration entries are unchanged.

## [0.20.13] - 2026-11-14

### Changed
- **Repository renamed** from `ariston-remotethermo-home-assistant-v3` to [`ha-ariston`](https://github.com/richkmeli/ha-ariston). Documentation, manifest links, issue templates and HACS metadata now use the new name.
- **HACS release asset renamed** to `ha-ariston.zip`; existing installations update normally from v0.20.13 onwards.

## [0.20.12] - 2026-10-26

### Changed
- **Water heater icon**: the `water_heater` entity now uses `mdi:water-boiler` instead of `mdi:water-pump`, so it is visually consistent with a boiler and with the power switch used in floor plans.
- **Documentation**: added a picture-elements example showing how to drive the floor-plan icon from `switch.ariston_power` (on/off colour) while keeping `water_heater.ariston` for modes and temperatures.

## [0.20.11] - 2026-10-26

### Added
- **Diagnostics download**: *Settings → Devices & services → Ariston → Download diagnostics* now includes device type, features, plant settings, raw state and consumption sequences. Credentials, gateway IDs and geolocation are redacted automatically.
- **Power and heating attributes** on the `water_heater` entity, so dashboards and templates can read the on/off state and the heating state without cross-referencing other entities.
- **Operation mode `select`** is now created for all VELIS models, not only Evo One. It exposes the same modes as the water heater card and is convenient for `select.select_option` automations.
- **Documentation**: Energy Dashboard setup, BOOST/anti-legionella automation examples, diagnostics instructions and the water heater state limitation.

### Fixed
- **Energy consumption sensors now report today's total.** The cloud returns one value per hour for the current day, but the upstream library only returns the last sample (usually zero). The integration now sums the hourly series and resets the counter at local midnight, so the Energy Dashboard receives a correct daily total. This also stops the `Detected new cycle ... last_reset 1970` log spam (upstream issues #439, #484, #486).

## [0.20.10] - 2026-10-26

### Added
- **Anti-legionella cycle binary sensor** is now created for Lux and Lux2 water heaters too (previously only Evo2, Lydos, Lydos Hybrid and Andris2). It shows when the boiler is running the high-temperature anti-legionella cycle.
- **Remaining time sensor** is now also created for Andris2 devices, which expose the same `rmTm` value.

### Fixed
- **Power writes are verified**: switching the water heater on/off (both `water_heater.turn_on`/`turn_off` and the `power` switch) is now checked against the next poll and retried up to three times if the cloud silently ignored it.
- **Immediate power state update**: `water_heater.turn_on`/`turn_off` now refresh the `power` switch immediately instead of waiting for the next poll.
- **Setup no longer fails when the plant-settings endpoint is down**: VELIS devices load their settings inside `async_get_features()`. A temporary HTTP error on that endpoint is now logged and retried by the coordinator, instead of blocking the whole integration setup (upstream issue #455).

## [0.20.9] - 2026-10-26

### Added
- **Estimated instantaneous power sensor** for VELIS water heaters (Evo, Evo2, Lydos, Lydos Hybrid, Lux, Lux2, Andris2). The Ariston API does not report electrical power directly, so the sensor uses the heating state (`is_heating`) and a configurable rated power. Set it in the integration options (e.g. `1500` W for a Velis Tech 100); leave it empty to keep the sensor disabled. Useful for the Home Assistant Energy Dashboard.
- **Current and target water temperature sensors** for all VELIS water heaters, exposing the same values as the water heater entity to history, statistics and automations.
- **Options translations**: the new rated power option is translated in all bundled languages.

### Fixed
- **Writes are now verified**: after setting the target temperature or the operation mode, the value is checked against the next poll and re-sent up to three times if the cloud silently ignored it. Temperature writes issued while in `BOOST` are skipped on purpose, because the device enforces its own setpoint in that mode.
- **Stale configuration entities**: plant settings (max setpoint, anti-legionella and similar number/switch entities) are now refreshed periodically (every 10 minutes) instead of only at setup, fixing entities that kept the startup values forever (upstream issue #487).

### Internal
- Coordinator gained `pending_writes`, `rated_power_w` and a non-fatal `async_update_settings()` refresh.

## [0.20.8] - 2026-10-25

### Fixed
- **Home Assistant < 2025.1 startup**: `const.py` imported `WaterHeaterEntityDescription` from `homeassistant.components.water_heater`, but that class only exists since Home Assistant 2025.1. On older versions (including 2024.x) the integration failed to import, so Home Assistant reported `No setup or config entry setup function defined` and the integration disappeared. `AristonWaterHeaterEntityDescription` now only inherits from `AristonBaseEntityDescription`, which works on every supported release.
- **Code formatting**: formatted the integration with `ruff format`.

### Internal
- CI lint now uses valid ruff selectors and the codebase passes `ruff format --check`.

## [0.20.7] - 2026-10-25

### Fixed
- **HACS install layout**: release assets now contain the integration files at the ZIP root instead of an extra `ariston/` folder. HACS extracts the asset into `custom_components/ariston`, so the old layout produced `custom_components/ariston/ariston/…` and Home Assistant could not find `__init__.py`/`manifest.json` ("No setup or config entry setup function defined").
- **Release workflow**: replaced the unmaintained upload action with `softprops/action-gh-release` and build the asset with `git archive` so the layout is deterministic.
- **CI artifact**: same flat ZIP layout as the release asset.

### Removed
- **Import-time `pip install`**: `__init__.py` no longer runs `pip` while Home Assistant imports the integration. This blocked startup for up to 60 s on every load (`ariston` does not expose `__version__`, so the check always ran) and could not fix a misplaced/missing module. Dependencies are installed by Home Assistant from `manifest.json`.

## [0.20.0] - 2025-10-25

### Fixed
- **strings.json**: Resolved placeholder references (`[%key:common::...%]`) with actual translatable strings for config flow UI
- **Device manufacturer**: Fixed `device_info` to report "Ariston" instead of domain string for proper device registry
- **Exception handling**: Replaced broad `except Exception` with specific `ConnectionException` handling in config flow and setup entry
- **Rate limiting**: Enhanced coordinator with retry logic for server errors (5xx), timeouts, and rate limits (429) with exponential backoff
- **Logging**: Improved error logging with context across all components

### Changed
- **Minimum Home Assistant version**: Raised from 2023.1.0 to 2024.1.0
- **Removed deprecated compatibility layer**: Dropped `WaterHeaterEntityEntityDescription` fallback (removed in HA 2025.1)
- **Coordinator resilience**: Added configurable retry attempts (3) with exponential backoff for transient failures

### Added
- **Type hints**: Added comprehensive type annotations across coordinator, config flow, and entity descriptions
- **CHANGELOG.md**: This file for version tracking

### Internal
- Code quality improvements: stricter typing, better error messages, consistent logging patterns

## [0.19.12] - Previous Release
- Initial fork release by @richkmeli
- Multi-coordinator architecture (main, bus errors, energy)
- Config flow with device discovery
- Support for GALEVO, BSB, VELIS system types
- Climate, Water Heater, Sensor, Binary Sensor, Switch, Number, Select platforms
- Custom services: `create_vacation`, `set_item_by_id`
- 9 language translations