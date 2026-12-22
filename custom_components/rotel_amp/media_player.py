"""Media player for Rotel amplifiers."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
import contextlib
from datetime import datetime, timedelta
import logging
import time
from typing import Any

from homeassistant.components.media_player import (
    ATTR_APP_ID,
    ATTR_APP_NAME,
    ATTR_MEDIA_ALBUM_ARTIST,
    ATTR_MEDIA_ALBUM_NAME,
    ATTR_MEDIA_ANNOUNCE,
    ATTR_MEDIA_ARTIST,
    ATTR_MEDIA_CHANNEL,
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_CONTENT_TYPE,
    ATTR_MEDIA_DURATION,
    ATTR_MEDIA_ENQUEUE,
    ATTR_MEDIA_EPISODE,
    ATTR_MEDIA_EXTRA,
    ATTR_MEDIA_PLAYLIST,
    ATTR_MEDIA_POSITION,
    ATTR_MEDIA_POSITION_UPDATED_AT,
    ATTR_MEDIA_REPEAT,
    ATTR_MEDIA_SEASON,
    ATTR_MEDIA_SEEK_POSITION,
    ATTR_MEDIA_SERIES_TITLE,
    ATTR_MEDIA_SHUFFLE,
    ATTR_MEDIA_TITLE,
    ATTR_MEDIA_TRACK,
    ATTR_MEDIA_VOLUME_LEVEL,
    ATTR_MEDIA_VOLUME_MUTED,
    DATA_COMPONENT as MP_DATA_COMPONENT,
    DOMAIN as MP_DOMAIN,
    SERVICE_CLEAR_PLAYLIST,
    SERVICE_PLAY_MEDIA,
    SERVICE_SHUFFLE_SET,
    BrowseMedia,
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    RepeatMode,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_ENTITY_PICTURE,
    ATTR_SUPPORTED_FEATURES,
    CONF_HOST,
    CONF_PORT,
    SERVICE_MEDIA_NEXT_TRACK,
    SERVICE_MEDIA_PAUSE,
    SERVICE_MEDIA_PLAY,
    SERVICE_MEDIA_PLAY_PAUSE,
    SERVICE_MEDIA_PREVIOUS_TRACK,
    SERVICE_MEDIA_SEEK,
    SERVICE_MEDIA_STOP,
    SERVICE_REPEAT_SET,
    SERVICE_VOLUME_MUTE,
    SERVICE_VOLUME_SET,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    ServiceCall,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, entity_platform
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
)
from homeassistant.util import dt as dt_util
import voluptuous as vol

from . import RotelConfigEntry
from .client import RotelClient
from .const import (
    ANNOUNCE_MAX_DURATION,
    ANNOUNCE_RESTORE_DELAY,
    ANNOUNCE_START_TIMEOUT,
    CONF_ANNOUNCE_SOURCE,
    CONF_ANNOUNCE_VOLUME,
    CONF_AUTO_OFF,
    CONF_MAX_VOLUME,
    CONF_SOURCE_FIXED_VOLUME,
    CONF_SOURCE_FOLLOW,
    CONF_SOURCE_KEEP_ON,
    CONF_SOURCE_NAMES,
    CONF_SOURCE_PLAYERS,
    CONF_SOURCE_REF_VOLUME,
    CONF_SOURCES,
    DEFAULT_AUTO_OFF,
    DEFAULT_MAX_VOLUME,
    DIGITAL_SOURCES,
    EVENT_SOURCE_SWITCHED,
    FOLLOW_COOLDOWN,
    NO_SIGNAL_VALUES,
    PLAYER_UNAVAILABLE_GRACE,
    POWER_ON_SETTLE,
    POWER_ON_TIMEOUT,
    REPORTED_TO_SOURCE,
    SIGNAL_CHECK_DELAY,
    SOURCE_ATTEMPTS,
    SOURCE_CONFIRM_TIMEOUT,
    SOURCES,
)
from .entity import device_info
from .number import balance_command, parse_signed, tone_command

_LOGGER = logging.getLogger(__name__)

# Always handled by the amplifier itself (power, volume, input).
OWN_FEATURES = (
    MediaPlayerEntityFeature.TURN_ON
    | MediaPlayerEntityFeature.TURN_OFF
    | MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_MUTE
    | MediaPlayerEntityFeature.VOLUME_STEP
    | MediaPlayerEntityFeature.SELECT_SOURCE
)

# Without a linked player the amp's own transport commands are used.
SUPPORTED_FEATURES = (
    OWN_FEATURES
    | MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.STOP
    | MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
)

# Features taken from the linked player of the current input.
PROXY_FEATURES = (
    MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.STOP
    | MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
    | MediaPlayerEntityFeature.SEEK
    | MediaPlayerEntityFeature.PLAY_MEDIA
    | MediaPlayerEntityFeature.BROWSE_MEDIA
    | MediaPlayerEntityFeature.SHUFFLE_SET
    | MediaPlayerEntityFeature.REPEAT_SET
    | MediaPlayerEntityFeature.CLEAR_PLAYLIST
    | MediaPlayerEntityFeature.MEDIA_ENQUEUE
    | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
)

# Linked player states shown instead of plain "on".
PROXY_STATES = {
    MediaPlayerState.PLAYING,
    MediaPlayerState.PAUSED,
    MediaPlayerState.IDLE,
    MediaPlayerState.BUFFERING,
}

# property name -> linked player attribute
PROXY_ATTRS = {
    "media_content_id": ATTR_MEDIA_CONTENT_ID,
    "media_content_type": ATTR_MEDIA_CONTENT_TYPE,
    "media_duration": ATTR_MEDIA_DURATION,
    "media_position": ATTR_MEDIA_POSITION,
    "media_position_updated_at": ATTR_MEDIA_POSITION_UPDATED_AT,
    "media_title": ATTR_MEDIA_TITLE,
    "media_artist": ATTR_MEDIA_ARTIST,
    "media_album_name": ATTR_MEDIA_ALBUM_NAME,
    "media_album_artist": ATTR_MEDIA_ALBUM_ARTIST,
    "media_track": ATTR_MEDIA_TRACK,
    "media_series_title": ATTR_MEDIA_SERIES_TITLE,
    "media_season": ATTR_MEDIA_SEASON,
    "media_episode": ATTR_MEDIA_EPISODE,
    "media_channel": ATTR_MEDIA_CHANNEL,
    "media_playlist": ATTR_MEDIA_PLAYLIST,
    "app_id": ATTR_APP_ID,
    "app_name": ATTR_APP_NAME,
    "shuffle": ATTR_MEDIA_SHUFFLE,
    "repeat": ATTR_MEDIA_REPEAT,
}


def _level_schema(lo: int, hi: int) -> dict[Any, Any]:
    return {
        vol.Required("level"): vol.All(vol.Coerce(int), vol.Range(min=lo, max=hi))
    }


def _make_simple_handler(
    cmd: str,
) -> Callable[[RotelMediaPlayer, ServiceCall], Coroutine[Any, Any, None]]:
    async def _handler(ent: RotelMediaPlayer, _call: ServiceCall) -> None:
        await ent.async_send(cmd)

    return _handler


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RotelConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Rotel media player."""
    async_add_entities([RotelMediaPlayer(entry, entry.runtime_data)])

    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        "set_bass", _level_schema(-10, 10), "set_bass"
    )
    platform.async_register_entity_service(
        "set_treble", _level_schema(-10, 10), "set_treble"
    )
    platform.async_register_entity_service(
        "set_balance", _level_schema(-15, 15), "set_balance"
    )
    platform.async_register_entity_service(
        "set_dimmer", _level_schema(0, 6), "set_dimmer"
    )
    platform.async_register_entity_service(
        "set_bypass", {vol.Required("bypass"): cv.boolean}, "set_bypass"
    )
    platform.async_register_entity_service(
        "set_speaker_a", {vol.Required("enabled"): cv.boolean}, "set_speaker_a"
    )
    platform.async_register_entity_service(
        "set_speaker_b", {vol.Required("enabled"): cv.boolean}, "set_speaker_b"
    )
    platform.async_register_entity_service(
        "set_pcusb_class",
        {vol.Required("usb_class"): vol.In(["1", "2"])},
        "set_pcusb_class",
    )
    simple = {
        "toggle_speaker_a": "speaker_a!",
        "toggle_speaker_b": "speaker_b!",
        "toggle_dimmer": "dimmer!",
        "bass_up": "bass_up!",
        "bass_down": "bass_down!",
        "treble_up": "treble_up!",
        "treble_down": "treble_down!",
        "balance_left": "balance_l!",
        "balance_right": "balance_r!",
    }
    for service, command in simple.items():
        platform.async_register_entity_service(
            service, {}, _make_simple_handler(command)
        )
    platform.async_register_entity_service(
        "get_current_status", {}, "async_refresh_state"
    )


class RotelMediaPlayer(MediaPlayerEntity):
    """Rotel amplifier entity."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_should_poll = False
    _attr_device_class = MediaPlayerDeviceClass.RECEIVER
    _attr_supported_features = SUPPORTED_FEATURES

    def __init__(self, entry: RotelConfigEntry, client: RotelClient) -> None:
        self._client = client
        options = entry.options
        self._max_volume = max(1, int(options.get(CONF_MAX_VOLUME, DEFAULT_MAX_VOLUME)))
        self._sources: list[str] = [
            k for k in options.get(CONF_SOURCES, list(SOURCES)) if k in SOURCES
        ]
        names: dict[str, str] = options.get(CONF_SOURCE_NAMES, {})
        self._names = {k: names.get(k) or SOURCES[k][2] for k in self._sources}
        self._by_name = {v: k for k, v in self._names.items()}
        players: dict[str, str] = options.get(CONF_SOURCE_PLAYERS, {})
        self._players = {k: v for k, v in players.items() if k in self._sources and v}
        self._follow = {
            k for k in options.get(CONF_SOURCE_FOLLOW, []) if k in self._players
        }
        self._auto_off = float(options.get(CONF_AUTO_OFF, DEFAULT_AUTO_OFF)) * 60
        self._auto_off_unsub: CALLBACK_TYPE | None = None
        # monotonic time since which nothing has been playing (None = playing,
        # amp off or timer not applicable). Survives state flapping and amp
        # reconnects, so short glitches do not restart the countdown.
        self._idle_since: float | None = None
        self._auto_off_deadline: float | None = None
        self._grace_unsub: CALLBACK_TYPE | None = None
        # per linked player: last time it was seen playing / last real state
        self._last_playing_at: dict[str, float] = {}
        self._last_real_state: dict[str, str] = {}
        self._power_on_event = asyncio.Event()
        self._source_event = asyncio.Event()
        self._follow_task: asyncio.Task | None = None
        self._fixvol = {
            k
            for k in options.get(CONF_SOURCE_FIXED_VOLUME, [])
            if k in self._players
        }
        self._fixvol_players = {self._players[k] for k in self._fixvol}
        self._exclusive_task: asyncio.Task | None = None
        # relative level per input for volume matching (only inputs with a value)
        self._ref_volume: dict[str, float] = {
            k: float(v)
            for k, v in options.get(CONF_SOURCE_REF_VOLUME, {}).items()
            if k in self._sources and v
        }
        self._keep_on = set(options.get(CONF_SOURCE_KEEP_ON, [])) & set(self._sources)
        announce = options.get(CONF_ANNOUNCE_SOURCE)
        self._announce_key = announce if announce in self._players else None
        self._announce_volume = int(options.get(CONF_ANNOUNCE_VOLUME, 0) or 0)
        self._announcing = False
        self._freq: str | None = None
        self._signal_task: asyncio.Task | None = None
        self._last_follow_at = 0.0
        self._last_follow_key: str | None = None
        self._entry_title = entry.title
        # one HA volume step = one amp step
        self._attr_volume_step = 1 / self._max_volume

        self._attr_unique_id = entry.unique_id or entry.entry_id
        self._attr_device_info = device_info(entry, client)
        self._host_info = f"{entry.data[CONF_HOST]}:{entry.data[CONF_PORT]}"
        self._attr_available = False
        self._attr_state = None
        self._attr_source_list = [self._names[k] for k in self._sources]
        self._raw_source: str | None = None
        self._rotel_volume: int | None = None
        self._extra: dict[str, Any] = {
            "bass": None,
            "treble": None,
            "balance": None,
            "bypass": None,
            "speaker_a": None,
            "speaker_b": None,
            "dimmer": None,
            "pcusb_class": None,
            "frequency": None,
            "max_volume": self._max_volume,
            "amp_volume": None,
            "signal": None,
        }

    async def async_added_to_hass(self) -> None:
        """Subscribe to client callbacks."""
        self.async_on_remove(self._client.add_update_callback(self._handle_update))
        self.async_on_remove(
            self._client.add_connection_callback(self._handle_connection)
        )
        self._attr_available = self._client.connected
        if self._players:
            self.async_on_remove(
                async_track_state_change_event(
                    self.hass, sorted(set(self._players.values())), self._handle_linked
                )
            )

        for entity_id in set(self._players.values()):
            if (state := self.hass.states.get(entity_id)) is not None:
                self._remember_player_state(entity_id, state)
        self.async_on_remove(self._cancel_auto_off)
        self.async_on_remove(self._cancel_grace)
        self.async_on_remove(self._cancel_follow)
        self.async_on_remove(self._cancel_exclusive)
        self.async_on_remove(self._cancel_signal_check)
        if self._fixvol_players:
            self._enforce_all_fixed_volume()

    @callback
    def _handle_linked(self, event: Event[EventStateChangedData]) -> None:
        """React to linked player changes."""
        entity_id = event.data["entity_id"]
        new = event.data["new_state"]
        # Compare with the last *available* state: playing -> unavailable ->
        # playing is a network blip, not a new start of playback.
        previous = self._last_real_state.get(entity_id)
        if new is not None:
            self._remember_player_state(entity_id, new)
        if entity_id in self._fixvol_players:
            self._enforce_fixed_volume(new)
        if self._announcing:
            # TTS in progress: don't switch inputs or pause anything
            if entity_id == self._linked_entity_id:
                self._write_state()
            return
        if (
            new is not None
            and new.state == MediaPlayerState.PLAYING
            and previous != MediaPlayerState.PLAYING
        ):
            key = next(
                (k for k in self._follow if self._players[k] == entity_id), None
            )
            if key is not None:
                self._start_follow(key)
            elif self._follow and self._attr_state == MediaPlayerState.ON:
                # a non-follow player started while another input is active
                self._schedule_exclusive()
        if entity_id == self._linked_entity_id:
            self._write_state()

    # ---- fixed 100 % volume on linked players -----------------------------
    @callback
    def _enforce_fixed_volume(self, state: State | None) -> None:
        """Keep the linked player at 100 % (volume is controlled on the amp)."""
        if state is None or state.state in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
            MediaPlayerState.OFF,
        ):
            return
        features = int(state.attributes.get(ATTR_SUPPORTED_FEATURES, 0))
        level = state.attributes.get(ATTR_MEDIA_VOLUME_LEVEL)
        muted = state.attributes.get(ATTR_MEDIA_VOLUME_MUTED)
        calls: list[tuple[str, dict[str, Any]]] = []
        if (
            features & MediaPlayerEntityFeature.VOLUME_SET
            and level is not None
            and float(level) < 0.999
        ):
            calls.append((SERVICE_VOLUME_SET, {ATTR_MEDIA_VOLUME_LEVEL: 1.0}))
        if features & MediaPlayerEntityFeature.VOLUME_MUTE and muted:
            calls.append((SERVICE_VOLUME_MUTE, {ATTR_MEDIA_VOLUME_MUTED: False}))
        for service, data in calls:
            _LOGGER.debug("Restoring %s on %s", data, state.entity_id)
            self.hass.async_create_task(
                self._async_call_quiet(state.entity_id, service, data)
            )

    async def _async_call_quiet(
        self, entity_id: str, service: str, data: dict[str, Any] | None = None
    ) -> None:
        try:
            await self.hass.services.async_call(
                MP_DOMAIN, service, {**(data or {}), ATTR_ENTITY_ID: entity_id},
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("%s on %s failed: %s", service, entity_id, err)

    @callback
    def _enforce_all_fixed_volume(self) -> None:
        for entity_id in self._fixvol_players:
            self._enforce_fixed_volume(self.hass.states.get(entity_id))

    @callback
    def _handle_connection(self, connected: bool) -> None:
        self._attr_available = connected
        if connected and self._auto_off_deadline is not None:
            # a countdown that expired while disconnected: re-arm (fires now)
            self._cancel_auto_off()
        self._write_state()

    @callback
    def _handle_update(self, key: str, value: str) -> None:
        try:
            self._apply(key, value)
        except (ValueError, IndexError):
            _LOGGER.debug("Cannot parse %s=%s", key, value)
            return
        self._write_state()

    @callback
    def _write_state(self) -> None:
        self.async_write_ha_state()
        self._update_auto_off()
        self._check_exclusive()

    @callback
    def _check_exclusive(self) -> None:
        """With follow enabled, only the current input's player may play.

        Runs whenever the amp state changes (input switched by hand or by the
        remote, amp turned on): if several linked players are playing, all
        but the one of the current input are paused.
        """
        if (
            not self._follow
            or self._announcing
            or self._attr_state != MediaPlayerState.ON
        ):
            return
        current = self._linked_entity_id
        if current is None:
            return
        for other in set(self._players.values()) - {current}:
            state = self.hass.states.get(other)
            if state is not None and state.state == MediaPlayerState.PLAYING:
                self._schedule_exclusive()
                return

    # ---- follow playback -------------------------------------------------
    @callback
    def _start_follow(self, key: str) -> None:
        """A follow-enabled player started playing: switch the amp to it."""
        now = time.monotonic()
        if (
            self._last_follow_key is not None
            and self._last_follow_key != key
            and now - self._last_follow_at < FOLLOW_COOLDOWN
        ):
            # two players fighting for the amp: keep the first, stop the newcomer
            _LOGGER.info(
                "Ignoring %s: switched to %s %.1f s ago",
                self._players[key],
                self._names[self._last_follow_key],
                now - self._last_follow_at,
            )
            self.hass.async_create_task(
                self._async_stop_others(self._players[self._last_follow_key])
            )
            return
        self._last_follow_at = now
        self._last_follow_key = key
        self._cancel_follow()
        self._follow_task = self.hass.async_create_background_task(
            self._async_follow(key), f"rotel_amp_follow_{key}"
        )

    @callback
    def _cancel_follow(self) -> None:
        if self._follow_task and not self._follow_task.done():
            self._follow_task.cancel()
        self._follow_task = None

    @property
    def _current_key(self) -> str | None:
        return REPORTED_TO_SOURCE.get(self._raw_source or "")

    async def _async_follow(self, key: str) -> None:
        player = self._players[key]
        _LOGGER.debug("%s started playing, switching to input %s", player, key)
        # Stop the others right away: the amp switch must not delay this.
        stop_task = self.hass.async_create_task(self._async_stop_others(player))
        previous = self._current_key if self._attr_state == MediaPlayerState.ON else None
        try:
            await self._async_power_on_and_select(key)
        except (ConnectionError, TimeoutError) as err:
            _LOGGER.warning("Cannot switch Rotel to %s: %s", self._names[key], err)
        else:
            self._log_switch(key, previous, f"{player} started playing")
        await stop_task

    async def _async_power_on_and_select(self, key: str) -> None:
        """Turn the amp on if needed and select the input (with volume matching)."""
        if self._attr_state != MediaPlayerState.ON:
            self._power_on_event.clear()
            await self._client.send("power_on!")
            async with asyncio.timeout(POWER_ON_TIMEOUT):
                await self._power_on_event.wait()
            await asyncio.sleep(POWER_ON_SETTLE)
        await self._async_select_with_volume(key)

    @callback
    def _log_switch(self, key: str, previous: str | None, reason: str) -> None:
        """Logbook + event for automatic input switches."""
        if previous == key:
            return
        self.hass.bus.async_fire(
            EVENT_SOURCE_SWITCHED,
            {
                ATTR_ENTITY_ID: self.entity_id,
                "source": self._names[key],
                "previous_source": self._names.get(previous) if previous else None,
                "reason": reason,
            },
        )
        if "logbook" in self.hass.config.components:
            self.hass.async_create_task(
                self.hass.services.async_call(
                    "logbook",
                    "log",
                    {
                        "name": self._entry_title,
                        "message": f"switched to {self._names[key]} ({reason})",
                        ATTR_ENTITY_ID: self.entity_id,
                        "domain": MP_DOMAIN,
                    },
                )
            )

    # ---- volume matching between inputs ------------------------------------
    async def _async_select_with_volume(self, key: str) -> None:
        """Switch input; keep the perceived loudness if both inputs have a level.

        Each input has a "reference volume": the amp volume at which it sounds
        as loud as the others. On a switch the volume is scaled by
        new_ref / old_ref, e.g. Player 40 / Alice 20: Player at 30 -> Alice 15.
        """
        old_key = self._current_key
        old_volume = self._rotel_volume
        target: int | None = None
        if (
            old_key != key
            and old_volume is not None
            and old_key in self._ref_volume
            and key in self._ref_volume
            and not self._attr_is_volume_muted
        ):
            ratio = self._ref_volume[key] / self._ref_volume[old_key]
            target = max(0, min(self._max_volume, round(old_volume * ratio)))
        if target is not None and target < (old_volume or 0):
            # getting quieter: lower first so the new input doesn't blast
            await self._client.send(f"vol_{target:02d}!")
        await self._async_switch_source(key)
        if target is not None and target > (old_volume or 0):
            await self._client.send(f"vol_{target:02d}!")
        if target is not None:
            _LOGGER.debug("Volume matched %s -> %s: %s -> %s", old_key, key, old_volume, target)

    async def _async_switch_source(self, key: str) -> None:
        """Send the input command until the amp confirms it (fast retries).

        Right after power on the amp may silently ignore the command, so
        instead of a long fixed delay the command is repeated.
        """
        for _ in range(SOURCE_ATTEMPTS):
            if self._current_key == key:
                return
            self._source_event.clear()
            await self._client.send(SOURCES[key][0])
            try:
                async with asyncio.timeout(SOURCE_CONFIRM_TIMEOUT):
                    while self._current_key != key:
                        await self._source_event.wait()
                        self._source_event.clear()
            except TimeoutError:
                continue
            return
        raise TimeoutError(f"input {key} not confirmed")

    async def _async_stop_others(self, keep: str | None) -> None:
        """Pause (or stop) every linked player except `keep` that is playing."""
        others = [
            other
            for other in sorted(set(self._players.values()) - {keep})
            if (state := self.hass.states.get(other)) is not None
            and state.state in (MediaPlayerState.PLAYING, MediaPlayerState.BUFFERING)
        ]
        tasks = []
        for other in others:
            state = self.hass.states.get(other)
            features = int(state.attributes.get(ATTR_SUPPORTED_FEATURES, 0))
            service = (
                SERVICE_MEDIA_PAUSE
                if features & MediaPlayerEntityFeature.PAUSE
                else SERVICE_MEDIA_STOP
            )
            _LOGGER.debug("Stopping %s (%s)", other, service)
            tasks.append(self._async_call_quiet(other, service))
        if tasks:
            await asyncio.gather(*tasks)

    @callback
    def _schedule_exclusive(self) -> None:
        """Only the player of the current input may play; stop the rest."""
        if self._exclusive_task and not self._exclusive_task.done():
            return
        if self._follow_task and not self._follow_task.done():
            return  # follow will stop the others itself
        self._exclusive_task = self.hass.async_create_task(
            self._async_stop_others(self._linked_entity_id)
        )

    @callback
    def _cancel_exclusive(self) -> None:
        if self._exclusive_task and not self._exclusive_task.done():
            self._exclusive_task.cancel()
        self._exclusive_task = None

    # ---- incoming signal on digital inputs ----------------------------------
    @property
    def _has_signal(self) -> bool | None:
        """True/False on digital inputs (from freq?), None if unknown."""
        if self._current_key not in DIGITAL_SOURCES or self._freq is None:
            return None
        return self._freq.strip().lower() not in NO_SIGNAL_VALUES

    @callback
    def _schedule_signal_check(self) -> None:
        """Ask for the sample rate shortly after an input change."""
        if self.hass is None or self._current_key not in DIGITAL_SOURCES:
            return
        self._cancel_signal_check()

        async def _check() -> None:
            await asyncio.sleep(SIGNAL_CHECK_DELAY)
            await self._async_send_quiet("freq?")

        self._signal_task = self.hass.async_create_background_task(
            _check(), "rotel_amp_signal_check"
        )

    @callback
    def _cancel_signal_check(self) -> None:
        if self._signal_task and not self._signal_task.done():
            self._signal_task.cancel()
        self._signal_task = None

    async def _async_send_quiet(self, command: str) -> None:
        with contextlib.suppress(ConnectionError):
            await self._client.send(command)

    @callback
    def _remember_player_state(self, entity_id: str, state: State) -> None:
        if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        self._last_real_state[entity_id] = state.state
        if state.state in (MediaPlayerState.PLAYING, MediaPlayerState.BUFFERING):
            self._last_playing_at[entity_id] = time.monotonic()

    def _player_playing(self, entity_id: str) -> tuple[bool, float | None]:
        """Is the linked player playing? Also returns when the grace ends.

        playing / buffering            -> playing
        paused / idle / off / standby  -> not playing
        unavailable / unknown / gone   -> playing only within the grace period
                                          after it was last seen playing
        """
        state = self.hass.states.get(entity_id) if self.hass else None
        if state is not None and state.state in (
            MediaPlayerState.PLAYING,
            MediaPlayerState.BUFFERING,
        ):
            self._last_playing_at[entity_id] = time.monotonic()
            return True, None
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            seen = self._last_playing_at.get(entity_id)
            if (
                seen is not None
                and self._last_real_state.get(entity_id)
                in (MediaPlayerState.PLAYING, MediaPlayerState.BUFFERING)
            ):
                grace_end = seen + PLAYER_UNAVAILABLE_GRACE
                if time.monotonic() < grace_end:
                    return True, grace_end
        return False, None

    @property
    def _is_playing(self) -> bool:
        """Something is audibly playing on the current input."""
        return self._playback()[0]

    def _playback(self) -> tuple[bool, float | None]:
        """(playing, recheck_at) for the current input."""
        if self._attr_state != MediaPlayerState.ON:
            return False, None
        entity_id = self._linked_entity_id
        if entity_id is not None:
            # A linked player decides alone: many streamers keep sending a
            # digital clock while paused, so the signal would lie here.
            return self._player_playing(entity_id)
        # no linked player: use the incoming signal on digital inputs
        return self._has_signal is True, None

    # ---- auto power off --------------------------------------------------
    @callback
    def _update_auto_off(self) -> None:
        """Keep a countdown that starts when playback stops.

        The countdown is based on the moment playback stopped, not on the
        last state change, so flapping between paused / unavailable and amp
        reconnects do not restart it. Only real playback, turning the amp
        off, an announcement or a "never auto off" input reset it.
        """
        if not self._auto_off or self.hass is None:
            return
        self._cancel_grace()
        applicable = (
            self._attr_state == MediaPlayerState.ON
            and self._current_key not in self._keep_on
            and not self._announcing
        )
        playing, recheck_at = self._playback() if applicable else (False, None)
        if not applicable or playing:
            if self._idle_since is not None:
                _LOGGER.debug("Auto power off countdown stopped")
            self._idle_since = None
            self._auto_off_deadline = None
            self._cancel_auto_off()
            if recheck_at is not None:
                # player unavailable within the grace period: look again later
                self._grace_unsub = async_call_later(
                    self.hass,
                    max(0.0, recheck_at - time.monotonic()) + 0.05,
                    self._async_grace_over,
                )
            return
        now = time.monotonic()
        if self._idle_since is None:
            self._idle_since = now
            _LOGGER.debug("Nothing playing, auto power off in %s s", self._auto_off)
        deadline = self._idle_since + self._auto_off
        if self._auto_off_unsub is None or self._auto_off_deadline != deadline:
            self._cancel_auto_off()
            self._auto_off_deadline = deadline
            self._auto_off_unsub = async_call_later(
                self.hass, max(0.0, deadline - now), self._async_auto_off
            )

    @callback
    def _cancel_auto_off(self) -> None:
        if self._auto_off_unsub is not None:
            self._auto_off_unsub()
            self._auto_off_unsub = None

    @callback
    def _cancel_grace(self) -> None:
        if self._grace_unsub is not None:
            self._grace_unsub()
            self._grace_unsub = None

    @callback
    def _async_grace_over(self, _now: datetime) -> None:
        self._grace_unsub = None
        self._write_state()

    async def _async_auto_off(self, _now: datetime) -> None:
        self._auto_off_unsub = None
        if self._idle_since is None or self._is_playing:
            return
        if not self._client.connected:
            # retried as soon as the connection is back (deadline is kept)
            _LOGGER.debug("Auto power off due, waiting for the connection")
            return
        if (
            self._attr_state == MediaPlayerState.ON
            and self._current_key not in self._keep_on
            and not self._announcing
        ):
            _LOGGER.info(
                "Nothing played for %s min, turning Rotel off", self._auto_off / 60
            )
            try:
                await self._client.send("power_off!")
            except ConnectionError as err:
                _LOGGER.warning("Auto power off failed: %s", err)

    @property
    def _auto_off_at(self) -> datetime | None:
        if self._auto_off_deadline is None:
            return None
        return dt_util.utcnow() + timedelta(
            seconds=max(0.0, self._auto_off_deadline - time.monotonic())
        )

    def _apply(self, key: str, value: str) -> None:
        if key == "power":
            self._attr_state = (
                MediaPlayerState.ON if value == "on" else MediaPlayerState.OFF
            )
            if value == "on":
                self._power_on_event.set()
        elif key == "source":
            changed = value != self._raw_source
            self._raw_source = value
            self._source_event.set()
            if changed:
                # the old input's sample rate is meaningless now
                self._freq = None
                self._extra["signal"] = None
                self._schedule_signal_check()
        elif key == "volume":
            vol_int = int(value)
            if 0 <= vol_int <= 96:
                self._rotel_volume = vol_int
                self._extra["amp_volume"] = vol_int
                if (
                    vol_int > self._max_volume
                    and not self._announcing
                    and self.hass is not None
                ):
                    # set on the front panel / remote above the limit
                    _LOGGER.info("Volume %s above limit, lowering to %s",
                                 vol_int, self._max_volume)
                    self.hass.async_create_task(
                        self._async_send_quiet(f"vol_{self._max_volume:02d}!")
                    )
        elif key == "mute":
            self._attr_is_volume_muted = value.lower() == "on"
        elif key in ("bass", "treble", "balance"):
            self._extra[key] = parse_signed(value)
        elif key == "bypass":
            self._extra["bypass"] = value.lower() == "on"
        elif key == "speaker":
            cleaned = value.lower().replace("off", "")
            self._extra["speaker_a"] = "a" in cleaned
            self._extra["speaker_b"] = "b" in cleaned
        elif key == "dimmer":
            self._extra["dimmer"] = int(value) if value.isdigit() else 0
        elif key in ("pcusb_class", "pcusb"):
            self._extra["pcusb_class"] = value
        elif key == "freq":
            self._freq = value
            self._extra["frequency"] = value
            self._extra["signal"] = self._has_signal

    @property
    def volume_level(self) -> float | None:
        """Volume 0..1 where 1 = configured max_volume on the amp."""
        if self._rotel_volume is None:
            return None
        return min(1.0, self._rotel_volume / self._max_volume)

    @property
    def source(self) -> str | None:
        """Current source with the user-defined name."""
        if self._raw_source is None:
            return None
        key = REPORTED_TO_SOURCE.get(self._raw_source)
        if key is None:
            return self._raw_source
        # a disabled input selected on the front panel shows its default name
        return self._names.get(key, SOURCES[key][2])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Extra attributes."""
        return {
            **self._extra,
            "address": self._host_info,
            "linked_player": self._linked_entity_id,
            "auto_off_at": self._auto_off_at.isoformat() if self._auto_off_at else None,
        }

    # ---- linked (proxied) media player ------------------------------------
    @property
    def _linked_entity_id(self) -> str | None:
        """Linked media_player of the currently selected input."""
        if self._raw_source is None:
            return None
        key = REPORTED_TO_SOURCE.get(self._raw_source)
        return self._players.get(key) if key else None

    @property
    def _linked(self) -> State | None:
        """State of the linked player if it is usable."""
        if self._attr_state != MediaPlayerState.ON:
            return None
        entity_id = self._linked_entity_id
        if entity_id is None or self.hass is None:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        return state

    def _linked_attr(self, name: str) -> Any:
        state = self._linked
        return state.attributes.get(name) if state else None

    @property
    def state(self) -> MediaPlayerState | None:
        """Amp power; while on, playback state of the linked player."""
        if self._attr_state != MediaPlayerState.ON:
            return self._attr_state
        linked = self._linked
        if linked is not None and linked.state in PROXY_STATES:
            return MediaPlayerState(linked.state)
        return MediaPlayerState.ON

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        """Own features + playback features of the linked player."""
        announce = (
            MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
            if self._announce_key is not None
            else MediaPlayerEntityFeature(0)
        )
        linked = self._linked
        if linked is None:
            return SUPPORTED_FEATURES | announce
        child = MediaPlayerEntityFeature(
            int(linked.attributes.get(ATTR_SUPPORTED_FEATURES, 0))
        )
        return OWN_FEATURES | (child & PROXY_FEATURES) | announce

    @property
    def entity_picture(self) -> str | None:
        """Artwork of the linked player (already proxied by HA)."""
        return self._linked_attr(ATTR_ENTITY_PICTURE)

    @property
    def media_image_url(self) -> str | None:
        """Artwork of the linked player."""
        return self._linked_attr(ATTR_ENTITY_PICTURE)

    async def _async_call_linked(
        self, service: str, data: dict[str, Any] | None = None
    ) -> bool:
        """Call a media_player service on the linked player. False if none."""
        linked = self._linked
        if linked is None:
            return False
        await self.hass.services.async_call(
            MP_DOMAIN,
            service,
            {**(data or {}), ATTR_ENTITY_ID: linked.entity_id},
            blocking=True,
            context=self._context,
        )
        return True

    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs: Any
    ) -> None:
        """Play media on the linked player."""
        data: dict[str, Any] = {
            ATTR_MEDIA_CONTENT_TYPE: media_type,
            ATTR_MEDIA_CONTENT_ID: media_id,
        }
        for key in (ATTR_MEDIA_ENQUEUE, ATTR_MEDIA_ANNOUNCE, ATTR_MEDIA_EXTRA):
            if (value := kwargs.get(key)) is not None:
                data[key] = value.value if hasattr(value, "value") else value
        if kwargs.get(ATTR_MEDIA_ANNOUNCE) and self._announce_key is not None:
            await self._async_announce(data)
            return
        if not await self._async_call_linked(SERVICE_PLAY_MEDIA, data):
            raise ServiceValidationError("No linked media player for current input")

    # ---- announcements (TTS) ------------------------------------------------
    async def _async_announce(self, data: dict[str, Any]) -> None:
        """Play an announcement through the announce input, then restore.

        The amp is switched to the announce input (turned on if needed),
        optionally set to the announce volume, the player speaks, and then
        the previous input, volume and power state are restored.
        """
        if self._announcing:
            raise HomeAssistantError("Another announcement is in progress")
        key = self._announce_key
        assert key is not None
        player = self._players[key]
        was_on = self._attr_state == MediaPlayerState.ON
        prev_key = self._current_key if was_on else None
        prev_volume = self._rotel_volume
        self._announcing = True
        self._cancel_follow()
        self._cancel_auto_off()
        try:
            if not (was_on and prev_key == key):
                await self._async_power_on_and_select(key)
            if self._announce_volume:
                await self._client.send(
                    f"vol_{self._to_amp(self._announce_volume / 100):02d}!"
                )
            await self.hass.services.async_call(
                MP_DOMAIN,
                SERVICE_PLAY_MEDIA,
                {**data, ATTR_ENTITY_ID: player},
                blocking=True,
                context=self._context,
            )
            await self._async_wait_announce_done(player)
        except (ConnectionError, TimeoutError) as err:
            raise HomeAssistantError(f"Announcement failed: {err}") from err
        finally:
            await self._async_restore_after_announce(was_on, prev_key, prev_volume)
            self._announcing = False
            self._write_state()

    async def _async_wait_announce_done(self, player: str) -> None:
        """Wait until the player started and then stopped speaking."""
        started = asyncio.Event()
        finished = asyncio.Event()

        @callback
        def _changed(event: Event[EventStateChangedData]) -> None:
            new = event.data["new_state"]
            state = new.state if new else None
            if state in (MediaPlayerState.PLAYING, MediaPlayerState.BUFFERING):
                started.set()
            elif started.is_set():
                finished.set()

        unsub = async_track_state_change_event(self.hass, [player], _changed)
        try:
            current = self.hass.states.get(player)
            if current and current.state == MediaPlayerState.PLAYING:
                started.set()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(ANNOUNCE_START_TIMEOUT):
                    await started.wait()
            if started.is_set():
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(ANNOUNCE_MAX_DURATION):
                        await finished.wait()
        finally:
            unsub()
        await asyncio.sleep(ANNOUNCE_RESTORE_DELAY)

    async def _async_restore_after_announce(
        self, was_on: bool, prev_key: str | None, prev_volume: int | None
    ) -> None:
        try:
            if not was_on:
                await self._client.send("power_off!")
                return
            announce_vol = (
                self._to_amp(self._announce_volume / 100)
                if self._announce_volume
                else None
            )
            current_vol = (
                self._rotel_volume
                if self._rotel_volume is not None
                else announce_vol
            )
            if (
                announce_vol is not None
                and current_vol == prev_volume
                and announce_vol != prev_volume
            ):
                current_vol = announce_vol
            need_vol = prev_volume is not None and (
                announce_vol is not None or current_vol != prev_volume
            )
            if need_vol and prev_volume is not None and prev_volume < (current_vol or 0):
                await self._client.send(f"vol_{prev_volume:02d}!")
                need_vol = False
            if prev_key is not None and prev_key != self._current_key:
                await self._async_switch_source(prev_key)
            if need_vol and prev_volume is not None:
                await self._client.send(f"vol_{prev_volume:02d}!")
        except (ConnectionError, TimeoutError) as err:
            _LOGGER.warning("Cannot restore Rotel after announcement: %s", err)

    async def async_browse_media(
        self,
        media_content_type: MediaType | str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        """Browse media of the linked player."""
        linked = self._linked
        if linked is not None and (
            entity := self.hass.data[MP_DATA_COMPONENT].get_entity(linked.entity_id)
        ):
            return await entity.async_browse_media(media_content_type, media_content_id)
        raise HomeAssistantError("No linked media player for current input")

    async def async_media_seek(self, position: float) -> None:
        """Seek on the linked player."""
        await self._async_call_linked(
            SERVICE_MEDIA_SEEK, {ATTR_MEDIA_SEEK_POSITION: position}
        )

    async def async_set_shuffle(self, shuffle: bool) -> None:
        """Shuffle on the linked player."""
        await self._async_call_linked(SERVICE_SHUFFLE_SET, {ATTR_MEDIA_SHUFFLE: shuffle})

    async def async_set_repeat(self, repeat: RepeatMode) -> None:
        """Repeat on the linked player."""
        await self._async_call_linked(SERVICE_REPEAT_SET, {ATTR_MEDIA_REPEAT: repeat})

    async def async_clear_playlist(self) -> None:
        """Clear playlist on the linked player."""
        await self._async_call_linked(SERVICE_CLEAR_PLAYLIST)


    # ---- commands --------------------------------------------------------
    async def async_send(self, command: str) -> None:
        """Send command, converting errors for HA."""
        try:
            await self._client.send(command)
        except ConnectionError as err:
            raise HomeAssistantError(str(err)) from err

    async def async_refresh_state(self) -> None:
        """Re-query all values."""
        try:
            await self._client.query_state()
        except ConnectionError as err:
            raise HomeAssistantError(str(err)) from err

    async def async_turn_on(self) -> None:
        """Power on."""
        await self.async_send("power_on!")

    async def async_turn_off(self) -> None:
        """Power off."""
        await self.async_send("power_off!")

    async def async_set_volume_level(self, volume: float) -> None:
        """Set volume: 0..1 in HA maps to 0..max_volume on the amp."""
        await self.async_send(f"vol_{self._to_amp(volume):02d}!")

    def _to_amp(self, volume: float) -> int:
        """HA 0..1 -> amp 0..max_volume."""
        volume = max(0.0, min(1.0, float(volume)))
        return round(volume * self._max_volume)

    async def async_volume_up(self) -> None:
        """Volume up (respects max_volume)."""
        if self._rotel_volume is not None and self._rotel_volume >= self._max_volume:
            return
        await self.async_send("vol_up!")

    async def async_volume_down(self) -> None:
        """Volume down."""
        await self.async_send("vol_down!")

    async def async_mute_volume(self, mute: bool) -> None:
        """Mute."""
        await self.async_send("mute_on!" if mute else "mute_off!")

    async def async_select_source(self, source: str) -> None:
        """Select source by user-defined name (with volume matching)."""
        key = self._by_name.get(source)
        if key is None:
            raise ServiceValidationError(f"Unknown source: {source}")
        try:
            if self._ref_volume:
                await self._async_select_with_volume(key)
            else:
                await self._client.send(SOURCES[key][0])
        except ConnectionError as err:
            raise HomeAssistantError(str(err)) from err
        except TimeoutError:
            _LOGGER.debug("Input %s not confirmed by the amp", key)

    # Transport: linked player of the current input if any, else the amp
    # itself (controls USB/Bluetooth/PC-USB playback).
    async def async_media_play(self) -> None:
        """Play."""
        if not await self._async_call_linked(SERVICE_MEDIA_PLAY):
            await self.async_send("play!")

    async def async_media_pause(self) -> None:
        """Pause."""
        if not await self._async_call_linked(SERVICE_MEDIA_PAUSE):
            await self.async_send("pause!")

    async def async_media_play_pause(self) -> None:
        """Toggle play/pause."""
        if not await self._async_call_linked(SERVICE_MEDIA_PLAY_PAUSE):
            await super().async_media_play_pause()

    async def async_media_stop(self) -> None:
        """Stop."""
        if not await self._async_call_linked(SERVICE_MEDIA_STOP):
            await self.async_send("stop!")

    async def async_media_next_track(self) -> None:
        """Next track."""
        if not await self._async_call_linked(SERVICE_MEDIA_NEXT_TRACK):
            await self.async_send("trkf!")

    async def async_media_previous_track(self) -> None:
        """Previous track."""
        if not await self._async_call_linked(SERVICE_MEDIA_PREVIOUS_TRACK):
            await self.async_send("trkb!")

    # ---- custom services -------------------------------------------------
    async def set_bass(self, level: int) -> None:
        """Bass -10..10."""
        await self.async_send(tone_command("bass", level))

    async def set_treble(self, level: int) -> None:
        """Treble -10..10."""
        await self.async_send(tone_command("treble", level))

    async def set_balance(self, level: int) -> None:
        """Balance -15..15."""
        await self.async_send(balance_command(level))

    async def set_dimmer(self, level: int) -> None:
        """Dimmer 0..6."""
        await self.async_send(f"dimmer_{level}!")

    async def set_bypass(self, bypass: bool) -> None:
        """Tone bypass."""
        await self.async_send("bypass_on!" if bypass else "bypass_off!")

    async def set_speaker_a(self, enabled: bool) -> None:
        """Speaker A."""
        await self.async_send("speaker_a_on!" if enabled else "speaker_a_off!")

    async def set_speaker_b(self, enabled: bool) -> None:
        """Speaker B."""
        await self.async_send("speaker_b_on!" if enabled else "speaker_b_off!")

    async def set_pcusb_class(self, usb_class: str) -> None:
        """PC-USB audio class."""
        await self.async_send(f"pcusb_class_{usb_class}!")



def _proxy_property(attr: str) -> property:
    """Property that returns an attribute of the linked player."""
    return property(lambda self: self._linked_attr(attr))


# media metadata (title, artist, position, ...) comes from the linked player
for _name, _attr in PROXY_ATTRS.items():
    setattr(RotelMediaPlayer, _name, _proxy_property(_attr))
