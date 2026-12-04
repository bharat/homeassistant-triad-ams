"""Switch platform for Triad AMS per-output Loudness toggle."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.restore_state import RestoreEntity

from .dsp_common import (
    ChannelTarget,
    cleanup_platform_entities,
    device_info_for,
    output_label_for,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .coordinator import TriadCoordinator

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Triad AMS per-output Loudness switches."""
    coordinator: TriadCoordinator = entry.runtime_data
    active_outputs: list[int] = sorted(entry.options.get("active_outputs", []))

    entities: list[TriadLoudnessSwitch] = []
    allowed: set[str] = set()
    for ch in active_outputs:
        target = ChannelTarget(ch, output_label_for(hass, entry, ch))
        ent = TriadLoudnessSwitch(coordinator, entry, target)
        entities.append(ent)
        if ent.unique_id is not None:
            allowed.add(ent.unique_id)

    async_add_entities(entities, update_before_add=False)
    cleanup_platform_entities(hass, entry, "switch", allowed)


class TriadLoudnessSwitch(SwitchEntity, RestoreEntity):
    """Per-output Loudness toggle (opcodes 0x1A / 0x1B)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "loudness"

    def __init__(
        self,
        coordinator: TriadCoordinator,
        entry: ConfigEntry,
        target: ChannelTarget,
    ) -> None:
        """Initialize a per-output Loudness switch entity."""
        self._coordinator = coordinator
        self._output = target.number
        self._dsp_key = ("out", target.number, "loudness")
        self._attr_device_info = device_info_for(entry)
        self._attr_translation_placeholders = {"output": target.label}
        self._attr_unique_id = f"{entry.entry_id}_output_{target.number}_loudness"
        self._attr_extra_state_attributes = {"output_channel": target.number}
        self._attr_is_on = None
        self._attr_available = coordinator.is_available
        self._unsub_dsp: Callable[[], None] | None = None
        self._unsub_avail: Callable[[], None] | None = None
        self._avail_cb: Callable[..., None] | None = None

    async def async_added_to_hass(self) -> None:
        """Restore last state and subscribe to coordinator DSP updates."""
        await super().async_added_to_hass()
        live = self._coordinator.get_dsp_value(self._dsp_key)
        if live is not None:
            self._attr_is_on = bool(live)
        else:
            last = await self.async_get_last_state()
            if last is not None and last.state in {STATE_ON, STATE_OFF}:
                self._attr_is_on = last.state == STATE_ON
        self._unsub_dsp = self._coordinator.add_dsp_listener(
            self._dsp_key, self._handle_dsp_update
        )
        self._coordinator.request_dsp_read((self._dsp_key,))
        self._avail_cb = self._handle_avail_update
        self._unsub_avail = self._coordinator.add_availability_listener(self._avail_cb)

    async def async_will_remove_from_hass(self) -> None:
        """Unsubscribe coordinator listeners."""
        if self._unsub_dsp:
            self._unsub_dsp()
            self._unsub_dsp = None
        if self._unsub_avail:
            self._unsub_avail()
            self._unsub_avail = None

    @callback
    def _handle_dsp_update(self) -> None:
        """Refresh loudness state from the coordinator DSP cache."""
        live = self._coordinator.get_dsp_value(self._dsp_key)
        if live is not None:
            self._attr_is_on = bool(live)
        self.async_write_ha_state()

    @callback
    def _handle_avail_update(self, *, is_available: bool) -> None:
        """Update availability when coordinator connection state changes."""
        self._attr_available = is_available
        self.async_write_ha_state()

    async def async_turn_on(self, **_kwargs: Any) -> None:
        """Enable loudness on this output."""
        await self._coordinator.set_output_loudness(self._output, on=True)
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Disable loudness on this output."""
        await self._coordinator.set_output_loudness(self._output, on=False)
        self._attr_is_on = False
        self.async_write_ha_state()
