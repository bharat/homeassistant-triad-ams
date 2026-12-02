"""MediaPlayer platform for Triad AMS outputs."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.components.media_player import (
    ATTR_MEDIA_VOLUME_LEVEL,
    ATTR_MEDIA_VOLUME_MUTED,
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_registry import RegistryEntryDisabler
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import State
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import TriadCoordinator
from .models import TriadAmsOutput

_LOGGER = logging.getLogger(__name__)


@dataclass
class InputLinkConfig:
    """Configuration for input link subscriptions."""

    input_links_opt: dict[str, str]
    active_inputs: list[int]
    input_names: dict[int, str]
    entities: list[TriadAmsMediaPlayer]


class InputEntityNotLinkedError(HomeAssistantError):
    """Error raised when input entity is not linked in integration options."""

    translation_key = "input_entity_not_linked"


class InputNotActiveError(HomeAssistantError):
    """Error raised when input is not active."""

    translation_key = "input_not_active"


def _build_input_names(
    hass: HomeAssistant,
    active_inputs: list[int],
    input_links_opt: dict[str, str],
    *,
    state_getter: Callable[[HomeAssistant, str], State | None] | None = None,
) -> dict[int, str]:
    """Build input names dict from linked entities or defaults."""
    if state_getter is None:

        def state_getter(h: HomeAssistant, eid: str) -> State | None:
            return h.states.get(eid)

    input_names: dict[int, str] = {}
    for i in active_inputs:
        ent_id = input_links_opt.get(str(i))
        if ent_id:
            st = state_getter(hass, ent_id)
            if st:
                input_names[i] = st.name
                continue
        input_names[i] = f"Input {i}"
    return input_names


@callback
def _update_input_name_from_state(
    hass: HomeAssistant,
    input_num: int,
    entity_id: str,
    config: InputLinkConfig,
    *,
    state_getter: Callable[[HomeAssistant, str], State | None] | None = None,
) -> None:
    """Update input name from entity state and notify entities."""
    if state_getter is None:

        def state_getter(h: HomeAssistant, eid: str) -> State | None:
            return h.states.get(eid)

    new_state = state_getter(hass, entity_id)
    if new_state and new_state.name:
        old_name = config.input_names.get(input_num, f"Input {input_num}")
        new_name = new_state.name
        if old_name != new_name:
            _LOGGER.debug(
                "Updating input %d name from '%s' to '%s' (entity: %s)",
                input_num,
                old_name,
                new_name,
                entity_id,
            )
            config.input_names[input_num] = new_name
            for entity in config.entities:
                entity.async_write_ha_state()


@callback
def _create_input_link_handler(
    hass: HomeAssistant,
    config: InputLinkConfig,
    *,
    state_getter: Callable[[HomeAssistant, str], State | None] | None = None,
) -> Any:
    """Create callback handler for input link state changes."""

    @callback
    def _handle_input_link_state_change(event: Any) -> None:
        """Handle state changes from linked input entities."""
        entity_id = event.data.get("entity_id")
        if not entity_id:
            return

        # Find which input number this entity is linked to
        input_num = None
        for input_str, linked_ent_id in config.input_links_opt.items():
            if linked_ent_id == entity_id:
                try:
                    input_num = int(input_str)
                    break
                except ValueError:
                    continue

        if input_num is None or input_num not in config.active_inputs:
            return

        _update_input_name_from_state(
            hass,
            input_num,
            entity_id,
            config,
            state_getter=state_getter,
        )

    return _handle_input_link_state_change


def _setup_input_link_subscriptions(
    hass: HomeAssistant,
    coordinator: Any,
    config: InputLinkConfig,
    *,
    state_getter: Callable[[HomeAssistant, str], State | None] | None = None,
) -> None:
    """Set up subscriptions to linked entity state changes."""
    linked_entity_ids = [ent_id for ent_id in config.input_links_opt.values() if ent_id]
    if not linked_entity_ids:
        return

    handler = _create_input_link_handler(hass, config, state_getter=state_getter)
    unsub = async_track_state_change_event(hass, linked_entity_ids, handler)

    # Store unsubscribe function to clean up on unload
    # Check if it's a real TriadCoordinator instance (not a mock)
    if isinstance(coordinator, TriadCoordinator):
        coordinator.add_input_link_unsub(unsub)
    else:
        # Mock fallback - try to use input_link_unsubs property first
        # Use getattr to get the actual value, not MagicMock's auto-created attribute
        unsubs = getattr(coordinator, "input_link_unsubs", None)
        if isinstance(unsubs, list):
            unsubs.append(unsub)
        elif hasattr(coordinator, "add_input_link_unsub"):
            # Try the public API method if available
            try:
                coordinator.add_input_link_unsub(unsub)
            except (AttributeError, TypeError):
                # Method doesn't work, fall back to setting the list
                coordinator.input_link_unsubs = [unsub]
        else:
            # No public API available, set it directly
            coordinator.input_link_unsubs = [unsub]

    # Check immediately for any entities that might have become available
    for i in config.active_inputs:
        ent_id = config.input_links_opt.get(str(i))
        if ent_id and (
            i not in config.input_names
            or config.input_names.get(i, "").startswith("Input ")
        ):
            _update_input_name_from_state(
                hass, i, ent_id, config, state_getter=state_getter
            )


def _cleanup_stale_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    outputs: list[TriadAmsOutput],
    *,
    entity_registry_getter: Any = None,
) -> None:
    """Remove stale media_player entities for outputs that are no longer active."""
    if entity_registry_getter is None:
        entity_registry_getter = er.async_get
    allowed = {f"{entry.entry_id}_output_{o.number}" for o in outputs}
    registry = entity_registry_getter(hass)
    for ent in list(registry.entities.values()):
        # Scope to this platform's own media_player entities only. A future
        # platform whose setup runs before media_player's (see PLATFORMS)
        # would otherwise have its entities swept here too, since their
        # unique_ids never match the output-only "allowed" pattern below.
        if (
            ent.platform == DOMAIN
            and ent.domain == "media_player"
            and ent.config_entry_id == entry.entry_id
            and ent.unique_id not in allowed
        ):
            registry.async_remove(ent.entity_id)


def _remove_orphaned_devices(  # noqa: PLR0913 - keyword-only registry getters exist for test injection
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    entity_registry_getter: Any = None,
    device_registry_getter: Any = None,
    entries_for_device_getter: Any = None,
    entries_for_config_entry_getter: Any = None,
) -> None:
    """Remove orphaned devices (those without any entities for this entry)."""
    if entity_registry_getter is None:
        entity_registry_getter = er.async_get
    if device_registry_getter is None:
        device_registry_getter = dr.async_get
    if entries_for_device_getter is None:
        entries_for_device_getter = er.async_entries_for_device
    if entries_for_config_entry_getter is None:
        entries_for_config_entry_getter = dr.async_entries_for_config_entry
    registry = entity_registry_getter(hass)
    dev_reg = device_registry_getter(hass)
    # async_entries_for_config_entry replaces iterating dev_reg.devices and
    # checking DeviceEntry.config_entries, both deprecated for removal in
    # core 2027.9/2027.10.
    for device in entries_for_config_entry_getter(dev_reg, entry.entry_id):
        if not entries_for_device_getter(
            registry, device.id, include_disabled_entities=True
        ):
            dev_reg.async_remove_device(device.id)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Triad AMS media player entities from a config entry."""
    _LOGGER.debug(
        "async_setup_entry called for Triad AMS: entry_id=%s, data=%s, options=%s",
        entry.entry_id,
        entry.data,
        entry.options,
    )
    # Use the coordinator attached by __init__.py in entry.runtime_data
    coordinator = entry.runtime_data

    # Use only the minimal active channel lists from options
    active_inputs: list[int] = entry.options.get("active_inputs", [])
    active_outputs: list[int] = entry.options.get("active_outputs", [])

    input_links_opt: dict[str, str] = entry.options.get("input_links", {})
    input_names = _build_input_names(hass, active_inputs, input_links_opt)
    input_links: dict[int, str | None] = {
        i: input_links_opt.get(str(i)) for i in active_inputs
    }

    output_max_volumes: dict[str, float] = entry.options.get("output_max_volumes", {})

    outputs: list[TriadAmsOutput] = []
    for ch in sorted(active_outputs):
        name = f"Output {ch}"
        output = TriadAmsOutput(ch, name, coordinator, outputs, input_names)
        output.max_volume = float(output_max_volumes.get(str(ch), 1.0))
        outputs.append(output)

    # Ensure coordinator worker is running before any refresh enqueues commands
    try:
        await coordinator.start()
    except Exception:
        _LOGGER.exception("Failed to start TriadCoordinator")

    # Register outputs for lightweight rolling polling
    for output in outputs:
        coordinator.register_output(output)

    entities = [TriadAmsMediaPlayer(output, entry, input_links) for output in outputs]
    async_add_entities(entities)
    _LOGGER.debug(
        "Entities added to Home Assistant: %s", [e.unique_id for e in entities]
    )

    link_config = InputLinkConfig(
        input_links_opt=input_links_opt,
        active_inputs=active_inputs,
        input_names=input_names,
        entities=entities,
    )
    _setup_input_link_subscriptions(hass, coordinator, link_config)
    _cleanup_stale_entities(hass, entry, outputs)
    _remove_orphaned_devices(hass, entry)


class TriadAmsMediaPlayer(MediaPlayerEntity, RestoreEntity):
    """Media player entity representing a Triad AMS output."""

    PARALLEL_UPDATES = 1  # Silver requirement: limit concurrent updates

    _attr_supported_features = (
        MediaPlayerEntityFeature.TURN_OFF
        | MediaPlayerEntityFeature.TURN_ON
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_MUTE
        | MediaPlayerEntityFeature.VOLUME_STEP
        | MediaPlayerEntityFeature.SELECT_SOURCE
        | MediaPlayerEntityFeature.SEEK
    )
    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(
        self,
        output: TriadAmsOutput,
        entry: ConfigEntry,
        input_links: dict[int, str | None],
        *,
        state_getter: Callable[[HomeAssistant, str], State | None] | None = None,
    ) -> None:
        """Initialize a Triad AMS output media player entity."""
        self.output = output
        self._input_links = input_links
        self._linked_entity_id: str | None = None
        self._linked_unsub: callable | None = None
        self._output_unsub: callable | None = None
        self._availability_unsub: callable | None = None
        self._options = entry.options
        # Initialize availability from coordinator (Silver requirement)
        self._attr_available: bool = True
        if state_getter is not None:
            self._state_getter = state_getter
        else:

            def default_state_getter(h: HomeAssistant, eid: str) -> State | None:
                return h.states.get(eid)

            self._state_getter = default_state_getter
        # Keep per-entry unique entity IDs stable
        self._attr_unique_id = f"{entry.entry_id}_output_{output.number}"
        # Entity name part; with has_entity_name this becomes the suffix
        self._attr_name = f"Output {output.number}"
        self._attr_has_entity_name = True
        self._attr_device_class = MediaPlayerDeviceClass.SPEAKER
        # Gold requirement: entity category
        self._attr_entity_category = EntityCategory.CONFIG
        # Gold requirement: entity disabled by default
        self._attr_entity_registry_enabled_default = RegistryEntryDisabler.USER
        # Group all outputs under one device per config entry
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": entry.title,
            "manufacturer": "Triad",
            "model": "Audio Matrix",
        }
        # Model identifier as configured (e.g. "AMS8")
        entry_data = getattr(entry, "data", None)
        model_id = entry_data.get("model") if isinstance(entry_data, Mapping) else None
        if isinstance(model_id, str) and model_id:
            self._attr_device_info["model_id"] = model_id
        # Firmware version, when the coordinator has already read it. Later
        # answers are written to the device registry by the entry setup.
        firmware = getattr(
            getattr(output, "coordinator", None), "firmware_version", None
        )
        if isinstance(firmware, str) and firmware:
            self._attr_device_info["sw_version"] = firmware

    # ---- Optional linked upstream media attribute proxying ----
    def _current_linked_entity_id(self) -> str | None:
        src = self.output.source
        if src is None:
            return None
        return self._input_links.get(src)

    @callback
    def _update_link_subscription(self) -> None:
        desired = self._current_linked_entity_id()
        if desired == self._linked_entity_id:
            return
        if self._linked_unsub is not None:
            self._linked_unsub()
            self._linked_unsub = None
        self._linked_entity_id = desired
        if desired and self.hass is not None:
            # Register a thread-safe callback on the event loop, not in an executor
            self._linked_unsub = async_track_state_change_event(
                self.hass, [desired], self._handle_linked_state_change
            )

    @callback
    def _handle_linked_state_change(self, _event: object) -> None:
        """Handle state changes from the linked source entity on the event loop."""
        self.async_write_ha_state()

    @callback
    def _handle_output_poll_update(self) -> None:
        """Handle updates from the rolling poll (volume/mute/source changes)."""
        self._update_link_subscription()
        self.async_write_ha_state()

    @callback
    def _update_availability(self, *, is_available: bool) -> None:
        """Handle coordinator availability changes (Silver requirement)."""
        if self._attr_available == is_available:
            return
        self._attr_available = is_available
        _LOGGER.info(
            "Triad AMS output %d %s",
            self.output.number,
            "available" if is_available else "unavailable",
        )
        # Only write state if hass is set (entity is added to hass)
        if self.hass is not None:
            self.async_write_ha_state()

    def _linked_attr(self, key: str) -> Any | None:
        if not self._linked_entity_id or self.hass is None:
            return None
        st = self._state_getter(self.hass, self._linked_entity_id)
        if not st:
            return None
        return st.attributes.get(key)

    # ---- Media info ----
    @property
    def media_title(self) -> str | None:
        """Return the current media title from the linked source, if any."""
        return self._linked_attr("media_title")

    @property
    def media_artist(self) -> str | None:
        """Return the media artist from the linked source, if any."""
        return self._linked_attr("media_artist")

    @property
    def media_album_name(self) -> str | None:
        """Return the media album from the linked source, if any."""
        return self._linked_attr("media_album_name")

    @property
    def media_position(self) -> float | None:
        """Return the current playback position from the linked source, if any."""
        return self._linked_attr("media_position")

    @property
    def media_position_updated_at(self) -> object | None:
        """Return when media_position was last updated as a timezone-aware datetime."""
        val = self._linked_attr("media_position_updated_at")
        if val is None:
            return None
        if isinstance(val, str):
            return dt_util.parse_datetime(val)
        return val

    @property
    def media_duration(self) -> int | None:
        """Return the media duration (seconds) from the linked source, if any."""
        return self._linked_attr("media_duration")

    @property
    def media_content_id(self) -> str | None:
        """Return the media content id from the linked source, if any."""
        return self._linked_attr("media_content_id")

    @property
    def media_content_type(self) -> str | None:
        """Return the media content type from the linked source, if any."""
        return self._linked_attr("media_content_type")

    @property
    def entity_picture(self) -> str | None:
        """Return the artwork URL from the linked source, if any."""
        return self._linked_attr("entity_picture")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose Triad channel metadata for easier identification."""
        attrs: dict[str, Any] = {
            "output_channel": self.output.number,
            "input_channel": self.output.source,
        }
        max_volume = getattr(self.output, "max_volume", 1.0)
        if max_volume < 1.0:
            attrs["max_volume"] = max_volume
        return attrs

    # ---- Core media player properties and commands ----
    @property
    def available(self) -> bool:
        """Return True if the entity is available."""
        # Check coordinator availability directly (Silver requirement)
        coordinator = getattr(self.output, "coordinator", None)
        if coordinator is not None and hasattr(coordinator, "is_available"):
            # is_available is a property, access it and ensure boolean
            avail = coordinator.is_available
            # Handle both property access and MagicMock return_value
            if callable(avail):
                return bool(avail())
            return bool(avail)
        return self._attr_available

    @property
    def state(self) -> str:
        """Return UNAVAILABLE, OFF, or ON/PLAYING/PAUSED mirrored from source."""
        if not self.available:
            # Return None for unavailable state (Home Assistant convention)
            return None
        if not self.is_on:
            return MediaPlayerState.OFF
        if self._linked_entity_id and self.hass is not None:
            linked_state = self.hass.states.get(self._linked_entity_id)
            if linked_state is not None:
                if linked_state.state == MediaPlayerState.PLAYING:
                    return MediaPlayerState.PLAYING
                if linked_state.state == MediaPlayerState.PAUSED:
                    return MediaPlayerState.PAUSED
        return MediaPlayerState.ON

    @property
    def source(self) -> str | None:
        """Return the current source name."""
        return self.output.source_name

    @property
    def source_list(self) -> list[str]:
        """Return the list of available source names."""
        return self.output.source_list

    @property
    def is_on(self) -> bool:
        """Return True if the output is on, False if off."""
        return self.output.is_on

    @property
    def volume_level(self) -> float | None:
        """Return the volume level of the output (0..1), or None if unknown."""
        return self.output.volume if self.output.volume is not None else None

    @property
    def is_volume_muted(self) -> bool | None:
        """Return True if the output is muted."""
        return self.output.muted

    async def async_select_source(self, source: str) -> None:
        """Select a source by friendly name."""
        input_id = self.output.source_id_for_name(source)
        if input_id is not None:
            _LOGGER.info(
                "Selecting source '%s' for output %d",
                source,
                self.output.number,
            )
            await self.output.set_source(input_id)
            # Update link subscription first so derived attributes reflect
            # the new linked source on this state write.
            self._update_link_subscription()
            self.async_write_ha_state()
        else:
            _LOGGER.error("Unknown source name: %s", source)

    async def _async_restore_last_state(self) -> None:
        """
        Seed provisional Triad-native state from the last saved HA state.

        Display-only: nothing is ever written to the device based on the
        restored snapshot, and the first successful device poll overwrites
        it with device truth unconditionally. Linked-source media metadata
        (title/artist/artwork/position) is intentionally not restored; it
        re-derives live from the linked entity.
        """
        last_state = await self.async_get_last_state()
        if last_state is None or last_state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return
        attrs = last_state.attributes
        volume = attrs.get(ATTR_MEDIA_VOLUME_LEVEL)
        muted = attrs.get(ATTR_MEDIA_VOLUME_MUTED)
        # input_channel is the Triad-native routed input from
        # extra_state_attributes; restoring by number (not source name)
        # survives linked entities being renamed or not yet loaded.
        source = attrs.get("input_channel")
        self.output.restore_state(
            volume=volume if isinstance(volume, int | float) else None,
            muted=muted if isinstance(muted, bool) else None,
            source=source if isinstance(source, int) else None,
            is_on=last_state.state != MediaPlayerState.OFF,
        )

    async def async_added_to_hass(self) -> None:
        """Entity added to Home Assistant: seed and write initial state."""
        await super().async_added_to_hass()
        # Only seed from the saved snapshot while device state is still
        # unknown (volume is None until the first successful poll).
        if self.output.volume is None:
            await self._async_restore_last_state()
        self._update_link_subscription()
        # Subscribe to coordinator availability changes (Silver requirement)
        coordinator = self.output.coordinator
        if hasattr(coordinator, "add_availability_listener"):
            self._availability_unsub = coordinator.add_availability_listener(
                self._update_availability
            )
            # Set initial availability from coordinator
            if hasattr(coordinator, "is_available"):
                self._attr_available = coordinator.is_available
        # Subscribe first so any async refresh updates the state when done
        self._output_unsub = self.output.add_listener(self._handle_output_poll_update)
        # Queue an initial refresh without blocking entity setup
        if self.hass is not None:
            self.hass.async_create_task(self.output.refresh_and_notify())
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Entity will be removed from Home Assistant: clean up."""
        if self._linked_unsub is not None:
            self._linked_unsub()
            self._linked_unsub = None
        if self._output_unsub is not None:
            self._output_unsub()
            self._output_unsub = None
        if self._availability_unsub is not None:
            self._availability_unsub()
            self._availability_unsub = None

    async def async_set_volume_level(self, volume: float) -> None:
        """Set the volume level of the output (0..1)."""
        _LOGGER.info("Setting volume for output %d to %.2f", self.output.number, volume)
        await self.output.set_volume(volume)
        self.async_write_ha_state()

    async def async_mute_volume(self, *, mute: bool) -> None:
        """Mute or unmute the output."""
        _LOGGER.info("Setting mute for output %d to %s", self.output.number, mute)
        await self.output.set_muted(muted=mute)
        self.async_write_ha_state()

    async def async_volume_up(self) -> None:
        """Step the volume up one unit."""
        _LOGGER.info("Volume UP (step) on output %d", self.output.number)
        await self.output.volume_up_step(large=False)
        await self.output.refresh()
        self.async_write_ha_state()

    async def async_volume_down(self) -> None:
        """Step the volume down one unit."""
        _LOGGER.info("Volume DOWN (step) on output %d", self.output.number)
        await self.output.volume_down_step(large=False)
        await self.output.refresh()
        self.async_write_ha_state()

    async def async_media_seek(self, position: float) -> None:
        """Forward seek to the linked source entity."""
        if not self._linked_entity_id or self.hass is None:
            return
        _LOGGER.debug(
            "Forwarding seek on output %d to %s: position=%.2f",
            self.output.number,
            self._linked_entity_id,
            position,
        )
        await self.hass.services.async_call(
            "media_player",
            "media_seek",
            {"entity_id": self._linked_entity_id, "seek_position": position},
            blocking=False,
        )

    async def async_turn_off(self) -> None:
        """Turn off the output (disconnect from any input)."""
        _LOGGER.info("Turning OFF output %d", self.output.number)
        await self.output.turn_off()
        # Unsubscribe before writing state so we don't expose linked metadata
        # while the output is off.
        self._update_link_subscription()
        self.async_write_ha_state()

    async def async_turn_on(self) -> None:
        """Turn on the player in UI without routing a source."""
        _LOGGER.info("Turning ON output %d", self.output.number)
        await self.output.turn_on()
        self._update_link_subscription()
        self.async_write_ha_state()

    async def async_turn_on_with_source(self, input_entity_id: str) -> None:
        """Turn on this output and route the given source."""
        # Map input entity ID to input number
        input_links = self._input_links
        source = None
        for input_str, linked_entity_id in input_links.items():
            if linked_entity_id == input_entity_id:
                try:
                    source = int(input_str)
                    break
                except ValueError:
                    pass

        if source is None:
            raise InputEntityNotLinkedError(
                translation_domain=DOMAIN,
                translation_key="input_entity_not_linked",
                translation_placeholders={"input_entity_id": input_entity_id},
            )

        if source not in self._options.get("active_inputs", []):
            raise InputNotActiveError(
                translation_domain=DOMAIN,
                translation_key="input_not_active",
                translation_placeholders={"input": str(source)},
            )

        await self.output.set_source(source)
        await self.output.turn_on()
        self._update_link_subscription()
        self.async_write_ha_state()
