[![HACS](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/integration) [![Validate](https://github.com/bharat/homeassistant-triad-ams/actions/workflows/validate.yml/badge.svg?branch=main)](https://github.com/bharat/homeassistant-triad-ams/actions/workflows/validate.yml?query=branch%3Amain) [![Lint](https://github.com/bharat/homeassistant-triad-ams/actions/workflows/lint.yml/badge.svg?branch=main)](https://github.com/bharat/homeassistant-triad-ams/actions/workflows/lint.yml?query=branch%3Amain) [![Release](https://img.shields.io/github/v/release/bharat/homeassistant-triad-ams?sort=semver)](https://github.com/bharat/homeassistant-triad-ams/releases)

Triad AMS for Home Assistant
============================

A custom Home Assistant integration for controlling a Triad AMS 8x8 audio matrix switch over TCP. The integration exposes one media player entity per active output zone and lets you select a routed input, adjust volume, and optionally mirror metadata from an upstream media player entity.

Attribution: The device protocol and command bytes used by this integration were derived from the excellent work by Tim Weiler — https://github.com/tim-weiler/triad-audio-matrix. Thank you Tim!

Status
------
- Supported hardware:
  - Triad AMS 8x8 (Audio Matrix Switch)
  - Triad AMS 16x16 (Audio Matrix Switch)
  - Triad AMS 24x24 (Audio Matrix Switch)
- Transport: TCP (default port 52000)
- Discovery: Not implemented (manual host/port entry)

Features
--------
- One media player entity per active output (zone)
- Turn on/off a zone (routes/disconnects the source)
- Select source (routed input)
- Set volume per zone
- Optional input→entity linking
  - Link a Triad input to a Home Assistant `media_player` entity (e.g., Sonos)
  - Triad output entity proxies metadata (title/artist/album/artwork) from the linked player when that input is selected
- Simple config flow
  - Select device model (TS-AMS8, TS-AMS16, or TS-AMS24)
  - Choose which outputs and inputs are active
  - Optionally set a link for each input
- Service-based routing
  - `triad_ams.turn_on_with_source` for "route the input feeding entity X to zone Y" automations
  - `triad_ams.set_route` for direct `(output, input)` routing without involving HA entities (use `input: 0` to disconnect)
- Firmware version on the device page
  - Reads the amplifier firmware version (for example `V1.05.74`) once per Home Assistant start and shows it under Settings > Devices; it is also included in the diagnostics download
  - Read-only and optional: if a firmware revision does not answer the query, the field is simply left empty. A late answer is still picked up, and never disturbs other commands
  - Some amplifiers take about 5 seconds to answer (measured on an AMS-8 with firmware `V1.05.74`). The integration waits up to 8 seconds, and other commands queue behind the query for that time, so the first command or two after a start can be slow to take effect
- Safe device handling
  - Serialized command writes
  - Trigger zone on every time an output is routed (so an amplifier whose trigger was switched off elsewhere comes back on); off when the last output disconnects
  - Remembers and restores the last input when a zone is turned back on

Screenshots
-----------
The device page for an AMS8: each zone is a media player showing what its linked input is playing (here, a Sonos), with its tone and loudness controls underneath.

<img src="https://raw.githubusercontent.com/bharat/homeassistant-triad-ams/main/assets/device-page.webp" alt="Triad AMS device page with zone media players and DSP controls" width="700" />

Installation (HACS)
-------------------
This integration is available directly in HACS under the Integration category.

1. In Home Assistant, go to HACS → Integrations.
2. Search for "Triad AMS" and install.
3. Restart Home Assistant when prompted

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=bharat&repository=homeassistant-triad-ams)

Manual install (without HACS)
-----------------------------
- Copy the `custom_components/triad_ams` folder from this repository into your Home Assistant `config/custom_components/` directory
- Restart Home Assistant

Configuration
-------------
1. Settings → Devices & Services → “Add Integration” → search for “Triad AMS”
2. Enter the Triad AMS host/IP and port (default 52000), and select your device model (TS-AMS8, TS-AMS16, or TS-AMS24)
3. In the next step:
   - Active Outputs: select which zones you want entities for
   - Active Inputs: select which inputs are usable as sources
   - Optional “link_input_<n>”: choose a `media_player` entity to mirror metadata when that input is routed
4. Save. The entry reloads and entities are created for active outputs only

Notes
-----
- You can rename outputs (zones) and set areas from each entity’s settings page
- If you later change the active lists or links in Options, the integration reloads and updates entities automatically
- In Options, each output has an optional maximum volume (percentage, default 100% = no limit). It caps volume commands sent from Home Assistant; if the volume is raised above the cap from a keypad, the entity reports the actual volume and exposes the cap as a `max_volume` attribute
- The device model selected during initial setup determines the number of available inputs and outputs

DSP & EQ Controls
-----------------
For active outputs and inputs, the integration also exposes DSP controls under each device's **Configuration** section (`EntityCategory.CONFIG`, so they do not clutter auto-generated dashboards):

- **Enabled by default (Configuration):** per-output **Bass**, **Treble**, **Balance** (`±12 dB`, `0.5 dB` steps), and **Loudness** toggle.
- **Disabled by default (enable individually in the entity registry):**
  - Per-output **5-band EQ** gain sliders (`±12 dB`, `0.5 dB` steps), labeled with each band's center frequency read from the amplifier.
  - Per-input **Gain** trims (`±12 dB`, `0.5 dB` steps).
  - Per-output **Output Mode** (`Stereo` / `Mono`). Note: selecting `Stereo` or `Mono` sends the legacy `FF 55` `0x10`/`0x11` opcodes, which can override a newer DSP output mode (such as 2.1) configured directly on the amplifier.
  - Per-output **Hardware Max Volume** (`1–100%`, opcode `0x1F`).
  - Per-output **Reset EQ** button.

### Reset EQ warning
**Reset EQ** is disabled by default because a single press immediately overwrites the amplifier's stored 5-band EQ gains, Bass, Treble, and Balance for that output to `0.0 dB`. If an installer calibrated the room directly on the Triad AMS, Home Assistant cannot restore the previous calibration once overwritten. Keep **Reset EQ** disabled unless you explicitly want one-press flattening.

### Hardware Max Volume vs. Options maximum volume (`output_max_volumes`)
The integration provides two distinct volume caps:

- **Options per-output maximum volume (`output_max_volumes`, software cap):** Enforced only inside Home Assistant. Volume commands sent from HA are capped at this percentage, while physical keypads or other controllers can still raise the zone higher (HA reports the actual volume and exposes the software cap as `max_volume`).
- **Hardware Max Volume entity (`number`, disabled by default):** Writes directly to the Triad amplifier's hardware ceiling (`0x1F`). The amplifier enforces this ceiling across *all* control sources (Home Assistant, keypads, Control4, etc.).
- **Which wins:** The **lower of the two limits** caps volume commands sent from Home Assistant. Hardware Max Volume always acts as the absolute upper bound on the amplifier itself (including for keypads).

Note: Firmware variants that return Max Volume in raw hex rather than dB report the Hardware Max Volume entity as `unknown` on initial read rather than guessing a percentage; once you set a value from Home Assistant, Home Assistant's state restore will continue showing that last stored value across restarts.

Services
--------
- `triad_ams.turn_on_with_source` — entity service on a Triad AMS `media_player`. Takes an `input_entity_id` of another HA `media_player`; the integration looks up which Triad input is linked to that entity and routes it to the target zone. Best when both ends of the action are HA entities (the upstream source has a media_player and you want the zone to mirror it).
- `triad_ams.set_route` — global service. Takes two integers, `output` (1..N) and `input` (0..M); routes the input to the output directly. Use `input: 0` to disconnect the output. Best for headless or calibration automations that think in terms of physical port numbers rather than HA entities. Raises if more than one Triad AMS config entry is configured (no implicit broadcast).
- `triad_ams.set_protocol_debug` — toggles protocol-level logging across all configured entries. Field: `enabled: true|false`.

Limitations
-----------
- Only the Triad AMS 8x8 model has been confirmed with real hardware; the 16x16 and 24x24 are supported in code but untested.
- No automatic discovery — enter host/port manually.
- The device emits no state push; the integration reads state on demand and around actions.

Troubleshooting
---------------
- Need protocol-level logging?
  - Enable the integration logger in `configuration.yaml`:
    - `logger.logs.custom_components.triad_ams: debug`
  - Toggle at runtime via the `triad_ams.set_protocol_debug` service (`enabled: true/false`).
- No inputs in the source list?
  - Make sure the inputs are marked active in Options
- Metadata not shown?
  - Set a `link_input_<n>` to the upstream player for that input; the Triad entity will proxy media fields only when linked and routed to that input
- Old output devices linger in the UI?
  - The integration prunes stale entities/devices on reload when outputs are deactivated. If you still see devices, check for disabled entities tied to them

Credits
-------
- Protocol reference and driver data: Tim Weiler — https://github.com/tim-weiler/triad-audio-matrix
- The `set_route(output, input)` service shape was adopted from [Richt198/hass-control4-avm](https://github.com/Richt198/hass-control4-avm), a community Home Assistant integration for the Control4 AVM-16S1-B audio matrix. Thanks to Richt198 for the clean, orthogonal service surface.
- [OtisPresley/control4-mediaplayer](https://github.com/OtisPresley/control4-mediaplayer) is a related community integration for the Control4 Matrix Amp. We track it for ideas worth borrowing as both projects evolve.
- Integration author: @bharat (and contributors)

License
-------
This project inherits the license of this repository. See LICENSE for details.
