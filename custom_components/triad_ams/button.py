"""Button platform for Triad AMS per-output Reset EQ action."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.button import ButtonEntity
from homeassistant.core import callback
from homeassistant.helpers.entity import EntityCategory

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
    """Set up Triad AMS per-output Reset EQ buttons."""
    coordinator: TriadCoordinator = entry.runtime_data
    active_outputs: list[int] = sorted(entry.options.get("active_outputs", []))

    entities: list[TriadResetEqButton] = []
    allowed: set[str] = set()
    for ch in active_outputs:
        target = ChannelTarget(ch, output_label_for(hass, entry, ch))
        ent = TriadResetEqButton(coordinator, entry, target)
        entities.append(ent)
        if ent.unique_id is not None:
            allowed.add(ent.unique_id)

    async_add_entities(entities, update_before_add=False)
    cleanup_platform_entities(hass, entry, "button", allowed)


class TriadResetEqButton(ButtonEntity):
    """Per-output Reset EQ button (flattens 5-band EQ, Bass, Treble, and Balance)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "reset_eq"

    def __init__(
        self,
        coordinator: TriadCoordinator,
        entry: ConfigEntry,
        target: ChannelTarget,
    ) -> None:
        """Initialize a per-output Reset EQ button entity."""
        self._coordinator = coordinator
        self._output = target.number
        self._attr_device_info = device_info_for(entry)
        self._attr_translation_placeholders = {"output": target.label}
        self._attr_unique_id = f"{entry.entry_id}_output_{target.number}_reset_eq"
        self._attr_extra_state_attributes = {"output_channel": target.number}
        self._attr_available = coordinator.is_available
        self._unsub_avail: Callable[[], None] | None = None
        self._avail_cb: Callable[..., None] | None = None

    async def async_added_to_hass(self) -> None:
        """Subscribe to coordinator availability updates."""
        await super().async_added_to_hass()
        self._avail_cb = self._handle_avail_update
        self._unsub_avail = self._coordinator.add_availability_listener(self._avail_cb)

    async def async_will_remove_from_hass(self) -> None:
        """Unsubscribe coordinator availability listener."""
        if self._unsub_avail:
            self._unsub_avail()
            self._unsub_avail = None

    @callback
    def _handle_avail_update(self, *, is_available: bool) -> None:
        """Update availability when coordinator connection state changes."""
        self._attr_available = is_available
        self.async_write_ha_state()

    async def async_press(self) -> None:
        """Reset all 5 EQ bands, Bass, Treble, and Balance to 0 dB."""
        await self._coordinator.reset_output_eq(self._output)
