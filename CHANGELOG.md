# Changelog

## 4.4.0
- Michi X5 support (and other models with extra inputs):
  - Added `Aux 1`, `Aux 2`, `Coax 3`, and `Optical 3` inputs (keeping `Aux` for existing models); `Coax 3` and `Optical 3` are included in digital signal detection (`freq?`).
  - Documented TCP port `9596` for Michi amplifiers (X3/X5/P5) in the setup/reconfigure UI and README.
- Home Assistant 2026.10–2027.9 compatibility fixes:
  - Fixed `RuntimeError` when checking missing linked players after Home Assistant startup (listener on `EVENT_HOMEASSISTANT_STARTED` now runs as a `@callback` on the event loop, with clean unload).
  - Migrated device lookup to `device_registry.async_get_device_by_identifier` (with fallback for older HA versions) and `new_connections` instead of deprecated `merge_connections`.
  - Fixed reconfigure flow to use the entry update listener instead of `async_update_reload_and_abort` (deprecated in HA 2026.12).
- Bug fixes:
  - Custom simple entity services (`toggle_speaker_a/b`, `toggle_dimmer`, `bass_up/down`, `treble_up/down`, `balance_left/right`) now use async handlers instead of lambdas returning coroutines; `services.yaml` targets only `rotel_amp` entities.
  - Options flow no longer mutates `config_entry.options` in place before Save, checks default names for duplicates, and preserves `ref_volume` / `keep_on` when revealing player options.
  - Diagnostic sensors `last_message`, `last_error`, and `latency` (on timeout) now update reliably.
  - Announcements restore volume accurately after `source_ref_volume` scaling and never raise volume before switching back to the previous input; grace period on `unavailable` now also covers `buffering`.

## 4.3.0
- Auto power off is robust against unreliable players and connections:
  - The countdown is based on the moment playback stopped and is no longer restarted when the linked player flaps between `paused` / `idle` / `unavailable`, or when the connection to the amplifier drops. If the deadline passes while disconnected, the amplifier is turned off right after reconnecting.
  - On an input with a linked player only the player decides whether something plays. An unavailable player is no longer replaced by the digital signal, which streamers often keep sending while paused and which kept the amplifier on forever.
  - A player that becomes unavailable while playing counts as playing for 60 s (network glitch), then as not playing.
- A player returning from `unavailable` to `playing` no longer re-triggers "switch to this input".
- New `auto_off_at` attribute: when the amplifier will turn off.

## 4.2.0
- Setup wizard ends with an overview page that lists all inputs, with navigation: *Finish setup*, *Change an input*, *Announcements*, *Back to inputs and general settings*. Home Assistant has no built-in back button in config flows, so this replaces it. Going back keeps what was already entered and does not ask again for inputs that are already configured.

## 4.1.0
- Fixed: input options were shown with raw names (`fixvol_coax2`, `refvol_coax2`…). The form was one long page with dynamic field names; translations could not match all of them reliably.
- Config flow reorganised: one page per input with fixed field names, grouped into sections (*Linked player*, *Volume matching and power*), and a separate announcements page. General settings are split into *Volume*, *Auto power off* and *Advanced* sections.
- "Switch to this input" and "Keep volume at 100 %" are shown only when a linked player is chosen.
- Options flow is a menu: general settings, configure one input (with a summary of each input), announcements, save.
- Every field has a detailed description (English and Russian).
- Tests check that every form field, section and menu item is translated.

## 4.0.0
**Breaking:** the volume scale changed. 0…100 % in Home Assistant now maps to 0…`max_volume` on the amplifier (it used to be 0…100). Automations that set `volume_level` give a louder result when the maximum is below 100. The raw amplifier value is in the new `amp_volume` attribute.

- Volume matching between inputs: a per-input relative volume; on a switch the volume is scaled by the ratio (lowered before the switch, raised after it, capped by the maximum).
- Signal detection on digital inputs (`freq?`): an input with signal counts as playing for auto power off. New per-input option "never auto power off on this input". New `signal` attribute.
- Volume set above the limit on the front panel or remote is pulled back to the limit.
- Tone, balance, speakers A/B, tone bypass, dimmer and PC-USB class as number / switch / select entities.
- Reconfigure flow: change host/port while keeping inputs, links and entity IDs.
- Announcements (TTS): an announcement input and volume; the previous input, volume and power state are restored afterwards.
- Follow playback cooldown (5 s) against ping-pong between players; logbook entries and a `rotel_amp_source_switched` event for automatic switches.
- Repair issue for linked players that no longer exist; renamed linked players are updated automatically.

## 3.4.0
- Per linked player "keep volume at 100 %": volume is restored and the player unmuted whenever it changes.
- Faster follow playback: input is switched as soon as the amp reports power on (0.3 s settle instead of 1 s + up to 20 s), unconfirmed input commands are retried every second; other players are paused immediately and in parallel.
- Only the current input's linked player may play: others are paused when the input changes, the amp turns on, or another player starts.
- Diagnostic sensors: model, firmware, PC-USB firmware, IP, MAC, connection, connected since, reconnects, last error, last message, response time. Model/firmware/MAC are added to the device.
- "Test connection" button; config flow checks that the device answers Rotel commands.

## 3.3.0
- Per linked player "switch to this input when the player starts playing": turns the amp on, selects the input and pauses the other playing linked players.
- Auto power off after N minutes on with nothing playing.

## 3.2.0
- Linked media player per input: while the input is selected, the amp entity shows the linked player's state, metadata and artwork and forwards transport, seek, play media and browse to it. Volume, power and input stay on the amp.
- Opaque brand images (readable on dark theme), new icon.

## 3.1.0
- Periodic status polling (power/volume/mute/source, full refresh every 10th poll), configurable interval.
- Full state refresh when the amp wakes from standby.
- Brand images, HACS/hassfest validation, automatic tag & release.

## 3.0.0
- Rewrite for modern Home Assistant: config flow + options flow, domain `rotel_amp`.
- Select used inputs and rename them.
- Single persistent connection with automatic reconnect, heartbeat and TCP keepalive.
- Entity becomes unavailable while disconnected; state is push-based.

## 2.0.0 and earlier
See [k4Mr3/Rotel-RA-1572](https://github.com/k4Mr3/Rotel-RA-1572).
